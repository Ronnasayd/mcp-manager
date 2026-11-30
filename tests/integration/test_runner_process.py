"""Integration tests for the unisolated execute_code process runner."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import signal
import textwrap
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.catalog.schema import Catalog, CatalogBackend, CatalogTool
from src.sandbox.runner_process import (
    OUTPUT_BUDGET,
    RunOutcome,
    SandboxConfig,
    _PipeReader,
    _run_process,
    run_code,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

UNISOLATED = SandboxConfig(
    mode="none", denied=frozenset(), generated_dir=None, isolated=False
)


@pytest.fixture
def manager() -> MagicMock:
    """Build a manager whose call_tool returns a JSON text block.

    Returns:
        MagicMock: The mocked manager.
    """
    mock = MagicMock()
    mock.call_tool = AsyncMock(
        return_value={"content": [{"type": "text", "text": '{"n": 3}'}]}
    )
    return mock


@pytest.fixture
def catalog_path(tmp_path: Path) -> Path:
    """Write a catalog with one tool that takes no arguments.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        Path: Path to catalog.json.
    """
    tool = CatalogTool(server_id="srv", name="count", description="d")
    catalog = Catalog(
        backends=[CatalogBackend(id="srv", name="srv", type="http", tools=[tool])]
    )
    path = tmp_path / "catalog.json"
    path.write_text(catalog.model_dump_json(), encoding="utf-8")
    return path


async def _run(
    code: str, manager: MagicMock, catalog_path: Path, timeout_s: int = 30
) -> RunOutcome:
    return await run_code(
        textwrap.dedent(code), timeout_s, UNISOLATED, manager, catalog_path
    )


async def test_code_calls_backend_through_bridge(manager, catalog_path):
    outcome = await _run(
        """
        from mcp_bridge import call_mcp_tool
        print(call_mcp_tool("srv", "count", {})["n"])
        """,
        manager,
        catalog_path,
    )

    assert outcome == RunOutcome(
        stdout="3\n", stderr="", omitted=0, exit_code=0, timed_out=False
    )
    manager.call_tool.assert_awaited_once_with("srv", "count", {})


async def test_exec_05_timeout_kills_and_keeps_output(manager, catalog_path):
    start = time.monotonic()

    outcome = await _run(
        """
        import time
        print("before", flush=True)
        time.sleep(30)
        """,
        manager,
        catalog_path,
        timeout_s=1,
    )

    assert time.monotonic() - start < 4
    assert outcome.timed_out is True
    assert outcome.exit_code is None
    assert outcome.stdout == "before\n"


async def test_exec_06_output_budget_keeps_first_20000(manager, catalog_path):
    outcome = await _run('print("x" * 30000, end="")', manager, catalog_path)

    assert outcome.stdout == "x" * 20000
    assert outcome.stderr == ""
    assert outcome.omitted == 10000


async def test_exec_06_output_budget_keeps_stderr_tail(manager, catalog_path):
    outcome = await _run(
        """
        print("x" * 30000, end="")
        raise ValueError("the end")
        """,
        manager,
        catalog_path,
    )

    assert outcome.exit_code == 1
    assert outcome.stderr.startswith("Traceback")
    assert outcome.stderr.endswith("ValueError: the end\n")
    assert len(outcome.stdout) + len(outcome.stderr) == 20000
    assert outcome.omitted == 30000 + len(outcome.stderr) - 20000


async def test_pipe_reader_keeps_only_head_within_budget():
    reader = _PipeReader(keep_tail=False)

    for _ in range(50):
        reader.data_received(b"x" * 10_000)

    assert reader.text == "x" * OUTPUT_BUDGET
    assert reader.dropped == 500_000 - OUTPUT_BUDGET


async def test_pipe_reader_keeps_only_tail_within_budget():
    reader = _PipeReader(keep_tail=True)

    for i in range(50):
        reader.data_received(str(i % 10).encode() * 10_000)

    assert reader.text == "8" * 10_000 + "9" * 10_000
    assert reader.dropped == 500_000 - OUTPUT_BUDGET


async def test_pipe_reader_decodes_char_split_across_chunks():
    reader = _PipeReader(keep_tail=False)
    encoded = "é".encode()

    reader.data_received(encoded[:1])
    reader.data_received(encoded[1:])

    assert reader.text == "é"


async def test_pipe_reader_replaces_truncated_char_at_end_of_file():
    reader = _PipeReader(keep_tail=False)

    reader.data_received("é".encode()[:1])
    reader.connection_lost(None)

    assert reader.text == "�"


async def test_exec_06_stderr_far_above_budget_keeps_tail(manager, catalog_path):
    outcome = await _run(
        """
        import sys
        sys.stderr.write("e" * 100_000 + "END")
        """,
        manager,
        catalog_path,
    )

    assert outcome.stderr == "e" * 19997 + "END"
    assert outcome.omitted == 100_003 - 20000


async def test_exec_06_output_far_above_budget_counts_omitted(manager, catalog_path):
    outcome = await _run(
        """
        for _ in range(20):
            print("x" * 100_000, end="", flush=True)
        """,
        manager,
        catalog_path,
    )

    assert outcome.stdout == "x" * 20000
    assert outcome.omitted == 2_000_000 - 20000


async def test_exec_06_long_stderr_keeps_last_4000(manager, catalog_path):
    outcome = await _run(
        """
        import sys
        print("x" * 30000, end="")
        sys.stderr.write("e" * 10000 + "END")
        """,
        manager,
        catalog_path,
    )

    assert outcome.stderr == "e" * 3997 + "END"
    assert outcome.stdout == "x" * 16000
    assert outcome.omitted == 40003 - 20000


async def test_exec_06_output_at_budget_is_not_cut(manager, catalog_path):
    outcome = await _run('print("x" * 20000, end="")', manager, catalog_path)

    assert outcome.stdout == "x" * 20000
    assert outcome.omitted == 0


async def test_exec_06_long_stderr_fills_unused_stdout_room(manager, catalog_path):
    outcome = await _run(
        """
        import sys
        print("o" * 100, end="")
        sys.stderr.write("e" * 30000)
        """,
        manager,
        catalog_path,
    )

    assert outcome.stdout == "o" * 100
    assert outcome.stderr == "e" * 19900
    assert outcome.omitted == 10100


async def test_exec_21_drain_limit_after_kill(manager, catalog_path):
    start = time.monotonic()

    outcome = await _run(
        """
        import subprocess, sys, time
        subprocess.Popen([sys.executable, "-c",
            "import os, time; os.setsid(); print(os.getpid(), flush=True); "
            "time.sleep(20)"])
        time.sleep(30)
        """,
        manager,
        catalog_path,
        timeout_s=1,
    )
    elapsed = time.monotonic() - start
    with contextlib.suppress(ValueError, ProcessLookupError):
        os.kill(int(outcome.stdout.strip()), signal.SIGKILL)

    assert elapsed < 1 + 3
    assert outcome.timed_out is True


async def test_sbx_03_run_dir_deleted(manager, catalog_path):
    outcome = await _run(
        """
        import os
        print(os.getcwd())
        """,
        manager,
        catalog_path,
    )
    run_dir = Path(outcome.stdout.strip())

    assert run_dir.name.startswith("mcp-exec-")
    assert not run_dir.exists()


async def test_sbx_04_memory_limit(manager, catalog_path):
    outcome = await _run("bytearray(2 * 1024 ** 3)", manager, catalog_path)

    assert outcome.exit_code == 1
    assert outcome.stderr.rstrip().endswith("MemoryError")


@pytest.fixture
def parent_secret(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Set an env var in the parent process only.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Yields:
        str: The variable name.
    """
    monkeypatch.setenv("MCP_EXEC_TEST_SECRET", "s3cret")
    yield "MCP_EXEC_TEST_SECRET"


async def test_sbx_10_minimal_env_unisolated(manager, catalog_path, parent_secret):
    outcome = await _run(
        """
        import os
        print(sorted(os.environ))
        """,
        manager,
        catalog_path,
    )

    assert parent_secret not in outcome.stdout
    assert outcome.stdout == "['HOME', 'LANG', 'PATH']\n"


async def test_spawn_failure_closes_all_pipe_ends(tmp_path):
    fds_before = set(os.listdir("/proc/self/fd"))

    with pytest.raises(FileNotFoundError):
        await _run_process(["/nonexistent-binary"], {}, tmp_path, timeout_s=1)

    assert set(os.listdir("/proc/self/fd")) <= fds_before
