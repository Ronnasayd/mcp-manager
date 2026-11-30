"""Unit tests for the execute_code tool function with a stubbed runner."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from mcp.types import CallToolResult, TextContent
import pytest

from src.sandbox.runner_process import RunOutcome, SandboxConfig
from src.tools import execute_code as module
from src.tools.execute_code import execute_code

ISOLATED = SandboxConfig(
    mode="bwrap", denied=frozenset(), generated_dir=None, isolated=True
)
UNISOLATED = SandboxConfig(
    mode="none", denied=frozenset(), generated_dir=None, isolated=False
)
CATALOG = Path("catalog.json")


def _outcome(
    stdout: str = "",
    stderr: str = "",
    omitted: int = 0,
    exit_code: int | None = 0,
    timed_out: bool = False,
) -> RunOutcome:
    return RunOutcome(stdout, stderr, omitted, exit_code, timed_out)


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace run_code with a mock returning a successful empty run.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        AsyncMock: The installed mock; set return_value per test.
    """
    fake = AsyncMock(return_value=_outcome())
    monkeypatch.setattr(module, "run_code", fake)
    return fake


def _timeouts(runner: AsyncMock) -> list[int]:
    return [call.args[1] for call in runner.await_args_list]


async def _execute(
    code: str = "print(1)",
    timeout_s: int | None = None,
    config: SandboxConfig = ISOLATED,
) -> CallToolResult:
    return await execute_code(code, timeout_s, config, MagicMock(), CATALOG)


def _text(result: CallToolResult) -> str:
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


async def test_exec_02_success_single_text_block(runner):
    runner.return_value = _outcome(stdout="1\n")

    result = await _execute()

    assert result.isError is False
    assert result.content == [TextContent(type="text", text="1\n")]


async def test_exec_04_nonzero_exit_is_error_with_traceback(runner):
    traceback = "Traceback (most recent call last):\nValueError: bad\n"
    runner.return_value = _outcome(stdout="partial\n", stderr=traceback, exit_code=1)

    result = await _execute()

    assert result.isError is True
    assert _text(result) == "partial\n--- stderr ---\n" + traceback


async def test_exec_05_timeout_text_uses_effective_timeout(runner):
    runner.return_value = _outcome(stdout="before\n", exit_code=None, timed_out=True)

    result = await _execute(timeout_s=900)

    assert result.isError is True
    assert _text(result) == "Execution timed out after 300 s\nbefore\n"


async def test_exec_06_truncation_line_appended(runner):
    runner.return_value = _outcome(stdout="x" * 5, omitted=10000)

    result = await _execute()

    assert _text(result) == "xxxxx\n[output truncated: 10000 characters omitted]\n"


async def test_exec_07_timeout_bounds(runner):
    rejected = await _execute(timeout_s=0)
    calls_after_rejection = runner.await_count
    await _execute(timeout_s=900)

    assert rejected.isError is True
    assert _text(rejected) == "timeout_s must be at least 1"
    assert calls_after_rejection == 0
    assert _timeouts(runner) == [300]


async def test_exec_07_negative_timeout_rejected(runner):
    result = await _execute(timeout_s=-5)

    assert result.isError is True
    assert _text(result) == "timeout_s must be at least 1"
    runner.assert_not_awaited()


async def test_exec_07_bounds_are_inclusive(runner):
    await _execute(timeout_s=1)
    await _execute(timeout_s=300)
    await _execute(timeout_s=301)

    assert _timeouts(runner) == [1, 300, 300]


async def test_exec_16_default_timeout_is_60(runner):
    await _execute(timeout_s=None)

    assert runner.await_args.args[:2] == ("print(1)", 60)


async def test_exec_11_empty_code(runner):
    result = await _execute(code="")

    assert result.isError is False
    assert result.content == [TextContent(type="text", text="")]
    assert runner.await_args.args[0] == ""


async def test_exec_17_output_layout(runner):
    runner.return_value = _outcome(stdout="out", stderr="err\n")
    with_stderr = await _execute()
    runner.return_value = _outcome(stdout="out\n")
    without_stderr = await _execute()

    assert _text(with_stderr) == "out\n--- stderr ---\nerr\n"
    assert with_stderr.isError is False
    assert _text(without_stderr) == "out\n"


async def test_sbx_07_none_mode_warning_line(runner):
    runner.return_value = _outcome(stdout="1\n")

    result = await _execute(config=UNISOLATED)

    assert _text(result) == "WARNING: executed without sandbox isolation\n1\n"


async def test_warning_line_precedes_timeout_text(runner):
    runner.return_value = _outcome(exit_code=None, timed_out=True)

    result = await _execute(timeout_s=5, config=UNISOLATED)

    assert _text(result) == (
        "WARNING: executed without sandbox isolation\nExecution timed out after 5 s\n"
    )
