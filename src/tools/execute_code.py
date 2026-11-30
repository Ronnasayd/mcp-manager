"""execute_code tool: run agent code and return only what it prints."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mcp.types import CallToolResult, TextContent

from src.sandbox.runner_process import run_code
from src.tools.call_tool import error_result

if TYPE_CHECKING:
    from pathlib import Path

    from src.backends.connection_manager import ConnectionManager
    from src.sandbox.runner_process import RunOutcome, SandboxConfig

DEFAULT_TIMEOUT_S = 60
MIN_TIMEOUT_S = 1
MAX_TIMEOUT_S = 300
UNISOLATED_WARNING = "WARNING: executed without sandbox isolation"
UNISOLATED_DESCRIPTION = (
    "WARNING: runs WITHOUT sandbox isolation; code has the proxy user's full "
    "filesystem and network access."
)
STDERR_SEPARATOR = "--- stderr ---"


def _with_line(text: str, line: str) -> str:
    separator = "\n" if text and not text.endswith("\n") else ""
    return f"{text}{separator}{line}\n"


def _format(outcome: RunOutcome, timeout_s: int, isolated: bool) -> str:
    text = "" if isolated else _with_line("", UNISOLATED_WARNING)
    if outcome.timed_out:
        text = _with_line(text, f"Execution timed out after {timeout_s} s")
    text += outcome.stdout
    if outcome.stderr:
        text = _with_line(text, STDERR_SEPARATOR) + outcome.stderr
    if outcome.omitted:
        text = _with_line(
            text, f"[output truncated: {outcome.omitted} characters omitted]"
        )
    return text


async def execute_code(
    code: str,
    timeout_s: int | None,
    config: SandboxConfig,
    manager: ConnectionManager,
    catalog_path: Path,
) -> CallToolResult:
    """Run code in the sandbox and return its output as one text block.

    Args:
        code: Python source to run.
        timeout_s: Timeout in seconds; None means 60, values above 300 run with 300.
        config: Sandbox settings.
        manager: Connection manager used by the bridge.
        catalog_path: Tool catalog used by the bridge.

    Returns:
        CallToolResult: The formatted output; isError on a non-zero exit, a
        timeout, or a timeout_s below 1.
    """
    if timeout_s is not None and timeout_s < MIN_TIMEOUT_S:
        return error_result(f"timeout_s must be at least {MIN_TIMEOUT_S}")
    effective = min(
        DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s, MAX_TIMEOUT_S
    )
    outcome = await run_code(code, effective, config, manager, catalog_path)
    return CallToolResult(
        content=[
            TextContent(type="text", text=_format(outcome, effective, config.isolated))
        ],
        isError=outcome.timed_out or outcome.exit_code != 0,
    )
