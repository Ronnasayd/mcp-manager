"""Integration tests for execute_code runs isolated with bwrap."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import textwrap
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock
import uuid

import pytest

from src.sandbox import runner_process
from src.sandbox.runner_process import (
    SANDBOX_DIR,
    RunOutcome,
    SandboxConfig,
    build_command,
    resolve_isolation,
    run_code,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bwrap")
ISOLATED = SandboxConfig(
    mode="bwrap", denied=frozenset(), generated_dir=None, isolated=True
)
HOME = str(Path.home())


async def _run(code: str, tmp_path: Path) -> RunOutcome:
    outcome = await run_code(
        textwrap.dedent(code), 30, ISOLATED, MagicMock(), tmp_path / "catalog.json"
    )
    assert outcome.exit_code == 0, outcome.stderr
    return outcome


@pytest.fixture
def tcp_listener() -> Iterator[int]:
    """Listen on a host loopback TCP port.

    Yields:
        int: The port number.
    """
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


@needs_bwrap
async def test_sbx_01_no_network(tmp_path, tcp_listener):
    with socket.create_connection(("127.0.0.1", tcp_listener), timeout=2):
        pass

    outcome = await _run(
        f"""
        import socket
        for address in (("127.0.0.1", {tcp_listener}), ("1.1.1.1", 53)):
            try:
                socket.create_connection(address, timeout=2)
                print("connected")
            except OSError:
                print("blocked")
        """,
        tmp_path,
    )

    assert outcome.stdout == "blocked\nblocked\n"


def _connectable_host_socket() -> str | None:
    candidates = [
        os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/nonexistent"), "bus"),
        "/run/dbus/system_bus_socket",
        "/var/run/docker.sock",
    ]
    for path in candidates:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(path)
        except OSError:
            continue
        return path
    return None


@needs_bwrap
async def test_sbx_11_host_sockets_hidden(tmp_path):
    host_socket = _connectable_host_socket()
    if host_socket is None:
        pytest.skip("no connectable host socket on this host")
    xdg = os.environ.get("XDG_RUNTIME_DIR", "/run")

    outcome = await _run(
        f"""
        import os, socket, stat
        try:
            socket.socket(socket.AF_UNIX).connect({host_socket!r})
            print("reachable")
        except OSError:
            print("unreachable")
        found = []
        for root in ("/run", {xdg!r}, "/var/run", "/tmp"):
            for directory, _, files in os.walk(root):
                for name in files:
                    path = os.path.join(directory, name)
                    if stat.S_ISSOCK(os.lstat(path).st_mode):
                        found.append(path)
        print(sorted(set(found)))
        """,
        tmp_path,
    )

    assert outcome.stdout == "unreachable\n['/tmp/bridge.sock']\n"


@needs_bwrap
async def test_sbx_02_only_tmp_writable(tmp_path):
    outcome = await _run(
        f"""
        for path in ("/etc/mcp-exec-probe", {HOME!r} + "/mcp-exec-probe",
                     "/tmp/mcp-exec-probe"):
            try:
                with open(path, "w") as handle:
                    handle.write("x")
                print("written")
            except OSError:
                print("denied")
        """,
        tmp_path,
    )

    assert outcome.stdout == "denied\ndenied\nwritten\n"
    assert not Path(HOME, "mcp-exec-probe").exists()


def _home_entries(paths: list[str]) -> list[str]:
    return sorted(
        {Path(p).relative_to(HOME).parts[0] for p in paths if p.startswith(HOME + "/")}
    )


@needs_bwrap
async def test_sbx_09_home_hidden(tmp_path):
    bound = [os.path.realpath(sys.base_prefix), str(SANDBOX_DIR)]

    outcome = await _run(
        f"""
        import os
        print(sorted(os.listdir({HOME!r})))
        try:
            os.mkdir({HOME!r} + "/mcp-exec-probe")
            print("writable")
        except OSError:
            print("read-only")
        """,
        tmp_path,
    )

    assert outcome.stdout == f"{_home_entries(bound)}\nread-only\n"


@pytest.fixture
def parent_secret(monkeypatch: pytest.MonkeyPatch) -> str:
    """Set an env var in the parent process only.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        str: The variable value.
    """
    monkeypatch.setenv("MCP_EXEC_TEST_SECRET", "s3cret-value")
    return "s3cret-value"


@needs_bwrap
async def test_sbx_10_minimal_env_bwrap(tmp_path, parent_secret):
    outcome = await _run(
        f"""
        import glob, os
        secret = {parent_secret!r}.encode()
        print(sorted(os.environ))
        print(secret in open("/proc/1/environ", "rb").read())
        leaked = []
        readable = 0
        for path in glob.glob("/proc/[0-9]*/environ"):
            try:
                data = open(path, "rb").read()
            except OSError:
                continue
            readable += 1
            if secret in data:
                leaked.append(path)
        print(readable > 1, leaked)
        """,
        tmp_path,
    )

    assert outcome.stdout == "['HOME', 'LANG', 'PATH']\nFalse\nTrue []\n"


@needs_bwrap
async def test_sbx_04_memory_limit_bwrap(tmp_path):
    outcome = await run_code(
        "bytearray(2 * 1024 ** 3)", 30, ISOLATED, MagicMock(), tmp_path / "c.json"
    )

    assert outcome.exit_code == 1
    assert outcome.stderr.rstrip().endswith("MemoryError")


@needs_bwrap
async def test_exec_15_concurrent_runs_isolated(tmp_path):
    code = """
        import os, time, uuid
        marker = uuid.uuid4().hex
        open("/tmp/" + marker, "w").close()
        time.sleep(1)
        print(marker, sorted(os.listdir("/tmp")))
        """

    first, second = await asyncio.gather(_run(code, tmp_path), _run(code, tmp_path))

    for outcome in (first, second):
        marker, listing = outcome.stdout.split(" ", 1)
        assert listing == f"{sorted(['bridge.sock', 'code.py', marker])}\n"
    assert first.stdout.split()[0] != second.stdout.split()[0]


@needs_bwrap
def test_sbx_05_interpreter_command(tmp_path):
    isolated_argv, isolated_env = build_command(True, tmp_path, [SANDBOX_DIR])
    plain_argv, plain_env = build_command(False, tmp_path, [SANDBOX_DIR])
    interpreter = isolated_argv.index(os.path.realpath(sys.executable))

    assert isolated_argv[0] == shutil.which("bwrap")
    assert os.path.isabs(isolated_argv[0])
    assert isolated_argv[interpreter:] == [
        os.path.realpath(sys.executable),
        "-I",
        str(SANDBOX_DIR / "runner.py"),
        "/tmp/bridge.sock",
        "/tmp/code.py",
        str(SANDBOX_DIR),
    ]
    assert plain_argv[:2] == [sys.executable, "-I"]
    assert (
        isolated_env
        == plain_env
        == {
            "PATH": "/usr/bin:/bin",
            "HOME": HOME,
            "LANG": "C.UTF-8",
        }
    )


@needs_bwrap
def test_sbx_12_self_test_uses_run_command(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    real_run = subprocess.run

    def recording_run(
        argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return real_run(argv, check=kwargs.pop("check"), **kwargs)

    monkeypatch.setattr(runner_process.subprocess, "run", recording_run)

    isolated, reason = resolve_isolation("bwrap")

    run_argv, run_env = build_command(True, Path("/x"), [SANDBOX_DIR])
    interpreter = run_argv.index(os.path.realpath(sys.executable))
    assert (isolated, reason) == (True, None)
    assert captured["argv"][0] == run_argv[0]
    assert captured["argv"][-1] == "true"
    assert captured["argv"][: interpreter - 4] == run_argv[: interpreter - 4]
    assert captured["argv"][interpreter - 3 :] == ["/tmp", "--chdir", "/tmp", "true"]
    assert captured["env"] == run_env


def _processes_with(marker: str) -> list[str]:
    found = []
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if marker.encode() in cmdline.read_bytes():
                found.append(cmdline.parent.name)
        except OSError:
            continue
    return found


@needs_bwrap
async def test_exec_05_timeout_kills_isolated_processes(tmp_path):
    marker = f"mcp-exec-marker-{uuid.uuid4().hex}"
    code = f"""
        import subprocess, sys
        print("started", flush=True)
        sleeper = "import time; time.sleep(30)"
        subprocess.run([sys.executable, "-c", sleeper, {marker!r}])
        """

    outcome = await run_code(
        textwrap.dedent(code), 1, ISOLATED, MagicMock(), tmp_path / "c.json"
    )
    await asyncio.sleep(0.5)

    assert outcome.timed_out is True
    assert outcome.stdout == "started\n"
    assert not _processes_with(marker)
