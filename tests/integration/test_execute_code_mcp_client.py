"""In-memory MCP client tests for execute_code registration and wiring."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
import pytest

from src.catalog.codegen import wrapper_key
from src.catalog.vector_store import build_index
from src.proxy import server as server_module
from src.proxy.server import build_mcp_server, main
from src.sandbox import runner_process
from src.sandbox.runner_process import RunOutcome, SandboxConfig, resolve_isolation
from src.tools import execute_code as execute_code_module
from tests.catalog_helpers import write_catalog

if TYPE_CHECKING:
    from pathlib import Path

    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolResult

    from src.catalog.schema import Catalog

WARNING_LINE = "WARNING: executed without sandbox isolation"
EXISTING_TOOLS = {
    "search_tools",
    "get_tool_schema",
    "call_tool",
    "list_servers",
    "get_tools_by_server",
}
QUERY_SCHEMA = {
    "type": "object",
    "required": ["query"],
    "properties": {"query": {"type": "string"}},
}


def _unisolated(denied: frozenset[str] = frozenset()) -> SandboxConfig:
    return SandboxConfig(mode="none", denied=denied, generated_dir=None, isolated=False)


def _catalog(path: Path) -> Catalog:
    return write_catalog(
        path,
        {
            server: [
                {
                    "name": "search_records",
                    "description": f"Search records on {server}",
                    "input_schema": QUERY_SCHEMA,
                }
            ]
            for server in ("server_a", "server_b")
        },
    )


@pytest.fixture
def catalog_path(tmp_path: Path) -> Path:
    """Write a catalog with search_records on server_a and server_b.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        Path: Path to catalog.json.
    """
    path = tmp_path / "catalog.json"
    _catalog(path)
    return path


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the backend connection manager with a mock.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        MagicMock: The mocked manager with two configured servers.
    """
    mock = MagicMock()
    mock.server_ids.return_value = ["server_a", "server_b"]
    mock.call_tool = AsyncMock(
        return_value={"content": [{"type": "text", "text": "ok"}]}
    )
    monkeypatch.setattr("src.proxy.server._load_manager", lambda _path: mock)
    return mock


def _build(
    tmp_path: Path,
    catalog_path: Path,
    transport: str = "stdio",
    sandbox: SandboxConfig | None = None,
) -> FastMCP:
    mcp, _ = build_mcp_server(
        tmp_path / "backends.json",
        catalog_path,
        transport=transport,
        sandbox=sandbox,
        cache_root=tmp_path / "cache",
    )
    return mcp


async def _instructions(mcp: FastMCP) -> str:
    async with create_connected_server_and_client_session(mcp) as client:
        return (await client.initialize()).instructions or ""


async def _tool_names(mcp: FastMCP) -> set[str]:
    async with create_connected_server_and_client_session(mcp) as client:
        return {tool.name for tool in (await client.list_tools()).tools}


async def _execute(mcp: FastMCP, arguments: dict[str, Any]) -> CallToolResult:
    async with create_connected_server_and_client_session(mcp) as client:
        return await client.call_tool("execute_code", arguments)


def _text(result: CallToolResult) -> str:
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


async def test_exec_03_only_printed_output_returned(tmp_path, catalog_path, manager):
    large = "SECRET-" + "y" * 50_000
    manager.call_tool.return_value = {"content": [{"type": "text", "text": large}]}
    mcp = _build(tmp_path, catalog_path, sandbox=_unisolated())
    code = (
        "from mcp_bridge import call_mcp_tool\n"
        "print(len(call_mcp_tool('server_a', 'search_records', {'query': 'x'})))\n"
    )

    result = await _execute(mcp, {"code": code})

    assert result.isError is False
    assert _text(result) == f"{WARNING_LINE}\n{len(large)}\n"
    manager.call_tool.assert_awaited_once_with(
        "server_a", "search_records", {"query": "x"}
    )


async def test_exec_09_not_registered_for_sse(tmp_path, catalog_path, manager):
    names = await _tool_names(
        _build(tmp_path, catalog_path, transport="sse", sandbox=_unisolated())
    )

    assert names == EXISTING_TOOLS


async def test_exec_10_registered_for_stdio(tmp_path, catalog_path, manager):
    names = await _tool_names(_build(tmp_path, catalog_path, sandbox=_unisolated()))

    assert names == EXISTING_TOOLS | {"execute_code"}


async def test_exec_22_no_config_no_execute_code(tmp_path, catalog_path, manager):
    names = await _tool_names(_build(tmp_path, catalog_path))

    assert names == EXISTING_TOOLS
    assert not (tmp_path / "cache").exists()


async def test_exec_16_default_timeout_via_client(
    tmp_path, catalog_path, manager, monkeypatch
):
    runner = AsyncMock(return_value=RunOutcome("", "", 0, 0, False))
    monkeypatch.setattr(execute_code_module, "run_code", runner)
    mcp = _build(tmp_path, catalog_path, sandbox=_unisolated())

    await _execute(mcp, {"code": "print(1)"})

    assert runner.await_args.args[:2] == ("print(1)", 60)


async def test_exec_07_client_timeout_clamped(
    tmp_path, catalog_path, manager, monkeypatch
):
    runner = AsyncMock(return_value=RunOutcome("", "", 0, 0, False))
    monkeypatch.setattr(execute_code_module, "run_code", runner)
    mcp = _build(tmp_path, catalog_path, sandbox=_unisolated())

    await _execute(mcp, {"code": "print(1)", "timeout_s": 900})

    assert runner.await_args.args[:2] == ("print(1)", 300)


async def test_cfg_01_all_servers_callable_by_default(tmp_path, catalog_path, manager):
    mcp = _build(tmp_path, catalog_path, sandbox=_unisolated())
    code = (
        "from mcp_bridge import call_mcp_tool\n"
        "for server in ('server_a', 'server_b'):\n"
        "    print(call_mcp_tool(server, 'search_records', {'query': 'x'}))\n"
    )

    result = await _execute(mcp, {"code": code})

    assert _text(result) == f"{WARNING_LINE}\nok\nok\n"
    assert manager.call_tool.await_count == 2


async def test_denied_server_raises_in_code(tmp_path, catalog_path, manager):
    mcp = _build(tmp_path, catalog_path, sandbox=_unisolated(frozenset({"server_b"})))
    code = (
        "from mcp_bridge import McpToolError, call_mcp_tool\n"
        "print(call_mcp_tool('server_a', 'search_records', {'query': 'x'}))\n"
        "try:\n"
        "    call_mcp_tool('server_b', 'search_records', {'query': 'x'})\n"
        "except McpToolError as exc:\n"
        "    print(exc)\n"
    )

    result = await _execute(mcp, {"code": code})

    assert _text(result) == (
        f"{WARNING_LINE}\nok\nServer 'server_b' is disabled for execute_code\n"
    )
    manager.call_tool.assert_awaited_once_with(
        "server_a", "search_records", {"query": "x"}
    )


def test_cfg_04_unknown_deny_id_warns(tmp_path, catalog_path, manager, caplog):
    with caplog.at_level(logging.INFO):
        _build(tmp_path, catalog_path, sandbox=_unisolated(frozenset({"ghost"})))

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "ghost" in warnings[0]


def test_cfg_05_callable_servers_logged(tmp_path, catalog_path, manager, caplog):
    with caplog.at_level(logging.INFO):
        _build(tmp_path, catalog_path, sandbox=_unisolated(frozenset({"server_b"})))

    infos = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "execute_code" in r.getMessage()
    ]
    assert len(infos) == 1
    assert "server_a" in infos[0]
    assert "server_b" not in infos[0]


async def test_exec_18_existing_tools_unchanged(tmp_path, manager):
    catalog_path = tmp_path / "catalog.json"
    build_index(_catalog(catalog_path), catalog_path.with_suffix(".db"))
    manager.is_alive.return_value = False
    calls = {
        "search_tools": {"query": "search records"},
        "get_tool_schema": {"server": "server_a", "tool_name": "search_records"},
        "call_tool": {
            "server": "server_a",
            "tool_name": "search_records",
            "arguments": {"query": "x"},
        },
        "list_servers": {},
        "get_tools_by_server": {"server": "server_a"},
    }

    async def snapshot(sandbox: SandboxConfig | None) -> dict[str, Any]:
        mcp = _build(tmp_path, catalog_path, sandbox=sandbox)
        async with create_connected_server_and_client_session(mcp) as client:
            tools = {
                t.name: (t.description, t.inputSchema, t.outputSchema)
                for t in (await client.list_tools()).tools
                if t.name in EXISTING_TOOLS
            }
            results = {
                name: (await client.call_tool(name, args)).model_dump()
                for name, args in calls.items()
            }
        return {"tools": tools, "results": results}

    before = await snapshot(None)
    after = await snapshot(
        SandboxConfig(
            mode="bwrap", denied=frozenset(), generated_dir=None, isolated=False
        )
    )

    assert after == before
    assert set(before["tools"]) == EXISTING_TOOLS
    assert (
        json.loads(before["results"]["get_tool_schema"]["content"][0]["text"])[
            "input_schema"
        ]
        == QUERY_SCHEMA
    )


class _StartedError(Exception):
    """Raised by the fake build_mcp_server to stop main() before serving."""


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
    env: dict[str, str],
) -> dict[str, Any]:
    config = tmp_path / "backends.json"
    config.write_text('{"servers": {}}', encoding="utf-8")
    captured: dict[str, Any] = {}

    def fake_build(*_args: object, **kwargs: object) -> None:
        captured.update(kwargs)
        raise _StartedError

    monkeypatch.setattr(server_module, "build_mcp_server", fake_build)
    monkeypatch.setattr(sys, "argv", ["mcp-manager", "--config", str(config), *argv])
    monkeypatch.delenv("MCP_PROXY_SANDBOX", raising=False)
    monkeypatch.delenv("MCP_PROXY_EXEC_DENY", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(_StartedError):
        main()
    return captured


def test_cfg_06_cli_overrides_env(monkeypatch, tmp_path):
    from_env = _run_main(monkeypatch, tmp_path, [], {"MCP_PROXY_EXEC_DENY": "a"})
    from_cli = _run_main(
        monkeypatch, tmp_path, ["--exec-deny", "b"], {"MCP_PROXY_EXEC_DENY": "a"}
    )

    assert from_env["sandbox"].denied == frozenset({"a"})
    assert from_cli["sandbox"].denied == frozenset({"b"})


def test_cfg_07_denylist_parsing(monkeypatch, tmp_path):
    captured = _run_main(monkeypatch, tmp_path, [], {"MCP_PROXY_EXEC_DENY": " a , ,b "})

    assert captured["sandbox"].denied == frozenset({"a", "b"})


def test_cfg_01_empty_denylist_by_default(monkeypatch, tmp_path):
    captured = _run_main(monkeypatch, tmp_path, [], {})

    assert captured["sandbox"].denied == frozenset()
    assert captured["transport"] == "stdio"


def test_sbx_08_sandbox_arg_and_env(monkeypatch, tmp_path):
    default = _run_main(monkeypatch, tmp_path, [], {})
    from_env = _run_main(monkeypatch, tmp_path, [], {"MCP_PROXY_SANDBOX": "none"})
    from_cli = _run_main(
        monkeypatch, tmp_path, ["--sandbox", "bwrap"], {"MCP_PROXY_SANDBOX": "none"}
    )

    assert default["sandbox"].mode == "bwrap"
    assert from_env["sandbox"].mode == "none"
    assert from_env["sandbox"].isolated is False
    assert from_cli["sandbox"].mode == "bwrap"


def test_sbx_13_invalid_env_sandbox_exits(monkeypatch, tmp_path, caplog):
    config = tmp_path / "backends.json"
    config.write_text('{"servers": {}}', encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["mcp-manager", "--config", str(config)])
    monkeypatch.setenv("MCP_PROXY_SANDBOX", "docker")

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    assert "invalid MCP_PROXY_SANDBOX: docker (expected bwrap or none)" in caplog.text


FALLBACK_WARNING = "bwrap not available: execute_code runs WITHOUT isolation"


async def _fallback_run(
    tmp_path: Path, catalog_path: Path, caplog: pytest.LogCaptureFixture
) -> tuple[list[str], str]:
    with caplog.at_level(logging.INFO):
        isolated, _reason = resolve_isolation("bwrap")
        sandbox = SandboxConfig(
            mode="bwrap", denied=frozenset(), generated_dir=None, isolated=isolated
        )
        mcp = _build(tmp_path, catalog_path, sandbox=sandbox)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    result = await _execute(mcp, {"code": "print(1)"})
    return warnings, _text(result)


async def test_sbx_06_fallback_warnings(
    tmp_path, catalog_path, manager, caplog, monkeypatch
):
    monkeypatch.setattr(runner_process.shutil, "which", lambda _name: None)

    warnings, text = await _fallback_run(tmp_path, catalog_path, caplog)

    assert len(warnings) == 1
    assert FALLBACK_WARNING in warnings[0]
    assert text == f"{WARNING_LINE}\n1\n"


async def test_sbx_06_not_linux_falls_back(
    tmp_path, catalog_path, manager, caplog, monkeypatch
):
    monkeypatch.setattr(runner_process.sys, "platform", "darwin")
    monkeypatch.setattr(runner_process.shutil, "which", lambda _name: "/usr/bin/bwrap")

    warnings, text = await _fallback_run(tmp_path, catalog_path, caplog)

    assert len(warnings) == 1
    assert FALLBACK_WARNING in warnings[0]
    assert text == f"{WARNING_LINE}\n1\n"


async def test_sbx_12_self_test_failure_falls_back(
    tmp_path: Path,
    catalog_path: Path,
    manager: MagicMock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_process.shutil, "which", lambda _name: "/usr/bin/bwrap")
    self_tests: list[list[str]] = []

    def failing_run(
        argv: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self_tests.append(argv)
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="bwrap: setting up uid map: Permission denied"
        )

    monkeypatch.setattr(runner_process.subprocess, "run", failing_run)

    warnings, text = await _fallback_run(tmp_path, catalog_path, caplog)

    assert len(self_tests) == 1
    assert self_tests[0][0] == "/usr/bin/bwrap"
    assert self_tests[0][-1] == "true"
    assert "bwrap: setting up uid map: Permission denied" in caplog.text
    assert len(warnings) == 1
    assert FALLBACK_WARNING in warnings[0]
    assert text == f"{WARNING_LINE}\n1\n"


def test_sbx_07_none_mode_has_no_startup_warning(
    tmp_path, catalog_path, manager, caplog
):
    with caplog.at_level(logging.INFO):
        isolated, reason = resolve_isolation("none")
        _build(tmp_path, catalog_path, sandbox=_unisolated())

    assert (isolated, reason) == (False, None)
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_main_resolves_isolation_for_the_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    modes: list[str] = []

    def fake_resolve(mode: str) -> tuple[bool, None]:
        modes.append(mode)
        return mode == "bwrap", None

    monkeypatch.setattr(server_module, "resolve_isolation", fake_resolve)

    captured = _run_main(monkeypatch, tmp_path, ["--sandbox", "bwrap"], {})

    assert modes == ["bwrap"]
    assert captured["sandbox"].isolated is True


async def test_wrap_07_wrappers_importable(tmp_path, catalog_path, manager):
    mcp = _build(tmp_path, catalog_path, sandbox=_unisolated())
    code = "from servers import server_a\nprint(server_a.search_records(query='x'))\n"

    result = await _execute(mcp, {"code": code})

    assert result.isError is False
    assert _text(result) == f"{WARNING_LINE}\nok\n"
    manager.call_tool.assert_awaited_once_with(
        "server_a", "search_records", {"query": "x"}
    )


async def test_wrap_08_instructions_mention_execute_code(
    tmp_path, catalog_path, manager
):
    generated = (
        tmp_path
        / "cache"
        / "mcp-manager"
        / "generated"
        / wrapper_key(catalog_path.read_bytes(), frozenset())
    )

    instructions = await _instructions(
        _build(tmp_path, catalog_path, sandbox=_unisolated())
    )

    assert "execute_code" in instructions
    assert "several tool calls or large intermediate results" in instructions
    assert str(generated / "servers") in instructions


async def test_wrap_08_sse_instructions_unchanged(tmp_path, catalog_path, manager):
    with_sandbox = await _instructions(
        _build(tmp_path, catalog_path, transport="sse", sandbox=_unisolated())
    )
    without = await _instructions(_build(tmp_path, catalog_path))

    assert with_sandbox == without
    assert "execute_code" not in without
    assert not (tmp_path / "cache").exists()


async def _assert_generation_fallback(
    mcp_factory: Any, caplog: pytest.LogCaptureFixture, hidden: str
) -> None:
    with caplog.at_level(logging.INFO):
        mcp = mcp_factory()
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    instructions = await _instructions(mcp)

    assert len(errors) == 1
    assert "wrapper" in errors[0]
    assert "execute_code" in await _tool_names(mcp)
    assert "execute_code" in instructions
    assert "from servers" not in instructions
    assert hidden not in instructions


async def test_wrap_09_generation_failure_fallback(
    tmp_path, catalog_path, manager, caplog
):
    missing = tmp_path / "missing.json"

    await _assert_generation_fallback(
        lambda: _build(tmp_path, missing, sandbox=_unisolated()),
        caplog,
        str(tmp_path / "cache"),
    )


async def test_wrap_09_read_only_cache_fallback(
    tmp_path, catalog_path, manager, caplog
):
    read_only = tmp_path / "read-only"
    read_only.mkdir(mode=0o500)
    try:
        await _assert_generation_fallback(
            lambda: build_mcp_server(
                tmp_path / "backends.json",
                catalog_path,
                sandbox=_unisolated(),
                cache_root=read_only,
            )[0],
            caplog,
            str(read_only),
        )
        assert not list(read_only.iterdir())
    finally:
        read_only.chmod(0o700)


def _generated_keys(cache: Path) -> list[str]:
    return [p.name for p in (cache / "mcp-manager" / "generated").iterdir()]


def test_wrap_01_cache_defaults_to_xdg_cache_home(
    tmp_path, catalog_path, manager, monkeypatch
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    build_mcp_server(tmp_path / "backends.json", catalog_path, sandbox=_unisolated())

    assert _generated_keys(tmp_path / "xdg") == [
        wrapper_key(catalog_path.read_bytes(), frozenset())
    ]


def test_wrap_01_cache_falls_back_to_home_cache(
    tmp_path, catalog_path, manager, monkeypatch
):
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    build_mcp_server(tmp_path / "backends.json", catalog_path, sandbox=_unisolated())

    assert _generated_keys(tmp_path / "home" / ".cache") == [
        wrapper_key(catalog_path.read_bytes(), frozenset())
    ]


async def _execute_code_description(mcp: FastMCP) -> str:
    async with create_connected_server_and_client_session(mcp) as client:
        tools = (await client.list_tools()).tools
    return next(t.description or "" for t in tools if t.name == "execute_code")


@pytest.mark.parametrize(("isolated", "warned"), [(False, True), (True, False)])
async def test_description_warns_when_runs_are_unisolated(
    tmp_path, catalog_path, manager, isolated, warned
):
    sandbox = SandboxConfig(
        mode="bwrap", denied=frozenset(), generated_dir=None, isolated=isolated
    )

    description = await _execute_code_description(
        _build(tmp_path, catalog_path, sandbox=sandbox)
    )

    assert description.startswith(execute_code_module.UNISOLATED_DESCRIPTION) is warned
    assert "Run Python code that calls backend tools" in description
