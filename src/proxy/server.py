"""Main FastMCP proxy server entrypoint."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

# invariant: module-level so FastMCP can resolve the string return annotation.
from mcp.types import CallToolResult  # noqa: TC002

from src.backends.connection_manager import ConnectionManager
from src.catalog.builder import build_catalog, resolve_config
from src.catalog.codegen import generate_wrappers
from src.catalog.schema import BackendsConfig
from src.sandbox.runner_process import SandboxConfig, resolve_isolation
from src.tools.call_tool import call_tool as _call
from src.tools.execute_code import UNISOLATED_DESCRIPTION
from src.tools.execute_code import execute_code as _execute
from src.tools.get_tool_schema import get_tool_schema as _get_schema
from src.tools.get_tools_by_server import get_tools_by_server as _get_tools
from src.tools.list_servers import list_servers as _list
from src.tools.search_tools import search_tools as _search

LOG_FORMAT = (
    '{"time": "%(asctime)s", "level": "%(levelname)s", '
    '"logger": "%(name)s", "msg": %(message)s}'
)

SANDBOX_MODES = ("bwrap", "none")
BASE_INSTRUCTIONS = (
    "This is an MCP proxy server. Use search_tools to discover available "
    "tools, get_tool_schema to retrieve their input schemas, and call_tool "
    "to execute them. "
    "Use list_servers to see all available backends."
)
EXECUTE_CODE_INSTRUCTIONS = (
    "Use execute_code for tasks with several tool calls or large intermediate "
    "results: it runs Python code that calls backend tools with "
    "`from mcp_bridge import call_mcp_tool` and returns only what the code prints."
)

logger = logging.getLogger(__name__)


def _setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=LOG_FORMAT,
        datefmt="%Y-%m-%dT%H:%M:%S",
    )


def _load_manager(config_path: Path) -> ConnectionManager:
    raw = json.loads(config_path.read_text())
    config = BackendsConfig.model_validate(raw)
    config = resolve_config(config)

    manager = ConnectionManager()
    for server_id, cfg in config.servers.items():
        manager.register(server_id, cfg)
        logger.info('"Registered backend: %s (type=%s)"', server_id, cfg.type.value)

    return manager


def _default_cache_root() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def _prepare_execute_code(
    manager: ConnectionManager,
    catalog_path: Path,
    sandbox: SandboxConfig,
    cache_root: Path,
) -> tuple[SandboxConfig, str]:
    """Log the execute_code setup and generate the typed wrappers.

    Args:
        manager: Connection manager whose server ids are checked.
        catalog_path: Tool catalog the wrappers are generated from.
        sandbox: Sandbox settings resolved at startup.
        cache_root: Cache base for the generated wrappers.

    Returns:
        tuple[SandboxConfig, str]: The settings with the generated directory,
        and the instructions paragraph for execute_code.
    """
    configured = set(manager.server_ids())
    for unknown in sorted(sandbox.denied - configured):
        logger.warning('"--exec-deny names an unknown server id: %s"', unknown)
    instructions = EXECUTE_CODE_INSTRUCTIONS
    try:
        generated = generate_wrappers(catalog_path, sandbox.denied, cache_root)
    except (OSError, ValueError) as exc:
        logger.error(
            '"typed wrapper generation failed, execute_code offers only '
            'call_mcp_tool: %s"',
            exc,
        )
    else:
        sandbox = replace(sandbox, generated_dir=generated)
        instructions += (
            " Typed wrappers: `from servers import <server>`, then call "
            "`<server>.<tool>(**arguments)` with keyword arguments; the modules "
            f"are in {generated / 'servers'}."
        )
    callable_ids = ", ".join(sorted(configured - sandbox.denied))
    logger.info('"execute_code can call servers: %s"', callable_ids)
    if sandbox.mode == "bwrap" and not sandbox.isolated:
        logger.warning('"bwrap not available: execute_code runs WITHOUT isolation"')
    return sandbox, instructions


def _register_execute_code(
    mcp: FastMCP,
    manager: ConnectionManager,
    catalog_path: Path,
    sandbox: SandboxConfig,
) -> None:
    """Register the execute_code tool.

    Args:
        mcp: Server to register the tool on.
        manager: Connection manager used by the bridge.
        catalog_path: Tool catalog used by the bridge.
        sandbox: Sandbox settings for every run.
    """

    async def execute_code(code: str, timeout_s: int | None = None) -> CallToolResult:
        """Run Python code that calls backend tools; only printed output returns.

        Use it for tasks with several tool calls or large intermediate results.
        In the code, `from mcp_bridge import call_mcp_tool` and call
        `call_mcp_tool(server, tool, arguments)`; it returns structuredContent,
        else parsed JSON text, else the text, and raises `McpToolError` on errors.

        Args:
            code: Python source to run.
            timeout_s: Timeout in seconds (default 60, maximum 300).

        Returns:
            One text block with stdout, then stderr after a `--- stderr ---`
            line; isError=true on an exception, non-zero exit or timeout.
        """
        return await _execute(code, timeout_s, sandbox, manager, catalog_path)

    # why: the model must know before it writes code that runs unisolated.
    description = (
        None
        if sandbox.isolated
        else f"{UNISOLATED_DESCRIPTION}\n\n{execute_code.__doc__}"
    )
    mcp.tool(description=description)(execute_code)


def build_mcp_server(
    config_path: Path,
    catalog_path: Path,
    transport: str = "stdio",
    sandbox: SandboxConfig | None = None,
    cache_root: Path | None = None,
) -> tuple[FastMCP, ConnectionManager]:
    """Build and return a configured FastMCP server instance.

    Args:
        config_path: Path to the backends configuration file.
        catalog_path: Path to the tool catalog.
        transport: "stdio" or "sse"; execute_code is registered only for stdio.
        sandbox: execute_code settings; None registers no execute_code.
        cache_root: Cache base for typed wrappers; defaults to
            `$XDG_CACHE_HOME` or `~/.cache`.

    Returns:
        tuple[FastMCP, ConnectionManager]: The server and its backend manager.
    """
    manager = _load_manager(config_path)

    instructions = BASE_INSTRUCTIONS
    exec_config: SandboxConfig | None = None
    if sandbox is not None and transport == "stdio":
        exec_config, exec_text = _prepare_execute_code(
            manager, catalog_path, sandbox, cache_root or _default_cache_root()
        )
        instructions = f"{instructions} {exec_text}"

    mcp = FastMCP(name="mcp-proxy", instructions=instructions)

    # -----------------------------------------------------------------------
    # Tool 1: search_tools
    # -----------------------------------------------------------------------
    @mcp.tool()
    def search_tools(
        query: str,
        max_results: int = 10,
        detail: Literal["name", "summary", "full"] = "summary",
    ) -> list[dict[str, Any]]:
        """Search the tool catalog using semantic (vector) search.

        Args:
            query: What the tool should do, in natural language or keywords
            max_results: Maximum number of results to return (default: 10)
            detail: "name" (server, name, key, score), "summary" (adds
                description; default) or "full" (adds input_schema and the
                typed wrapper signature, replacing a get_tool_schema call)

        Returns:
            List of matching tools with the fields of the chosen detail level.
        """
        return _search(
            query, max_results=max_results, catalog_path=catalog_path, detail=detail
        )

    # -----------------------------------------------------------------------
    # Tool 2: get_tool_schema
    # -----------------------------------------------------------------------
    @mcp.tool()
    def get_tool_schema(server: str, tool_name: str) -> dict[str, Any]:
        """Retrieve the full JSON Schema for a specific tool.

        Args:
            server: Backend server ID (e.g., "github", "context7")
            tool_name: Name of the tool to retrieve schema for

        Returns:
            Tool metadata including description and inputSchema.
        """
        return _get_schema(server, tool_name, catalog_path=catalog_path)

    # -----------------------------------------------------------------------
    # Tool 3: call_tool
    # -----------------------------------------------------------------------
    @mcp.tool()
    async def call_tool(
        server: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> CallToolResult:
        """Execute a tool on a backend MCP server.

        Args:
            server: Backend server ID (e.g., "github", "context7")
            tool_name: Name of the tool to call
            arguments: Arguments to pass to the tool (must match its inputSchema)

        Returns:
            The backend CallToolResult passed through unchanged: content blocks
            (text, image, ...), isError, structuredContent and _meta. Proxy-side
            failures (unknown tool, invalid arguments, timeout, backend crash)
            return isError=true with a single text block explaining the error.
        """
        return await _call(
            server, tool_name, arguments, manager, catalog_path=catalog_path
        )

    # -----------------------------------------------------------------------
    # Tool 4: list_servers
    # -----------------------------------------------------------------------
    @mcp.tool()
    def list_servers() -> list[dict[str, Any]]:
        """List all configured backend servers and their status.

        Returns:
            List of server info with id, name, type, status, tool_count, and
            last_cataloged_at.
        """
        return _list(manager, catalog_path=catalog_path)

    # -----------------------------------------------------------------------
    # Tool 5: get_tools_by_server
    # -----------------------------------------------------------------------
    @mcp.tool()
    def get_tools_by_server(server: str) -> list[dict[str, Any]]:
        """Get all tools available for a specific server.

        Args:
            server: Backend server ID (e.g., "github", "context7")

        Returns:
            List of tools with name and description for the server.
            Returns empty list if server is not found.
        """
        return _get_tools(server, catalog_path=catalog_path)

    if exec_config is not None:
        _register_execute_code(mcp, manager, catalog_path, exec_config)

    return mcp, manager


def _parse_deny(value: str) -> frozenset[str]:
    return frozenset(item.strip() for item in value.split(",") if item.strip())


def _sandbox_config(mode: str, deny: str) -> SandboxConfig:
    sandbox_mode: Literal["bwrap", "none"] = "bwrap" if mode == "bwrap" else "none"
    return SandboxConfig(
        mode=sandbox_mode,
        denied=_parse_deny(deny),
        generated_dir=None,
        isolated=resolve_isolation(sandbox_mode)[0],
    )


def main() -> None:
    """Run the proxy server from the command line."""
    _setup_logging(os.environ.get("LOG_LEVEL", "INFO"))

    parser = argparse.ArgumentParser(description="MCP Proxy Server")
    parser.add_argument(
        "--config",
        default=os.environ.get("MCP_PROXY_CONFIG", "src/config/backends.json"),
        help="Path to backends.json",
    )
    parser.add_argument(
        "--catalog",
        default=os.environ.get("MCP_PROXY_CATALOG", "catalog.json"),
        help="Path to catalog.json",
    )
    parser.add_argument(
        "--transport",
        default=os.environ.get("MCP_PROXY_TRANSPORT", "stdio"),
        choices=["stdio", "sse"],
        help="Transport mode",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PROXY_PORT", "8000")),
        help="Port for HTTP/SSE mode",
    )
    parser.add_argument(
        "--build-catalog",
        action="store_true",
        help="Build catalog before starting (runs catalog builder)",
    )
    parser.add_argument(
        "--sandbox",
        default=os.environ.get("MCP_PROXY_SANDBOX", "bwrap"),
        choices=SANDBOX_MODES,
        help="Isolation for execute_code: bwrap (default) or none",
    )
    parser.add_argument(
        "--exec-deny",
        default=os.environ.get("MCP_PROXY_EXEC_DENY", ""),
        help="Comma-separated server ids that execute_code may not call",
    )
    args = parser.parse_args()

    # why: argparse does not check choices against env-provided defaults.
    if args.sandbox not in SANDBOX_MODES:
        logger.error(
            '"invalid MCP_PROXY_SANDBOX: %s (expected bwrap or none)"', args.sandbox
        )
        sys.exit(1)

    config_path = Path(args.config)
    catalog_path = Path(args.catalog)

    if not config_path.exists():
        logger.error('"Config file not found: %s"', config_path)
        sys.exit(1)

    if args.build_catalog:
        asyncio.run(build_catalog(config_path, catalog_path))

    mcp, manager = build_mcp_server(
        config_path,
        catalog_path,
        transport=args.transport,
        sandbox=_sandbox_config(args.sandbox, args.exec_deny),
    )

    async def _run() -> None:
        try:
            await manager.start_cleanup_loop()
            if args.transport == "stdio":
                await mcp.run_stdio_async()
            else:
                mcp.settings.port = args.port
                await mcp.run_sse_async()
        finally:
            await manager.close_all()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
