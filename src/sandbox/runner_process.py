"""Spawn one execute_code run as a bounded subprocess and collect its output."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING, Literal

from src.sandbox.bridge import BridgeServer

if TYPE_CHECKING:
    from src.backends.connection_manager import ConnectionManager

logger = logging.getLogger(__name__)

SANDBOX_DIR = Path(__file__).resolve().parent
RUNNER = SANDBOX_DIR / "runner.py"
SOCKET_FILE = "bridge.sock"
CODE_FILE = "code.py"
MINIMAL_PATH = "/usr/bin:/bin"
DRAIN_LIMIT_S = 2
OUTPUT_BUDGET = 20_000
STDERR_RESERVE = 4_000
SANDBOX_TMP = "/tmp"  # noqa: S108
SELF_TEST_TIMEOUT_S = 10


@dataclass(frozen=True)
class SandboxConfig:
    """execute_code settings resolved once at server startup."""

    mode: Literal["bwrap", "none"]
    denied: frozenset[str]
    generated_dir: Path | None
    isolated: bool


@dataclass
class RunOutcome:
    """Output and exit status of one run."""

    stdout: str
    stderr: str
    omitted: int
    exit_code: int | None
    timed_out: bool


def _minimal_env() -> dict[str, str]:
    return {"PATH": MINIMAL_PATH, "HOME": str(Path.home()), "LANG": "C.UTF-8"}


def _bwrap_args(run_dir: Path, import_dirs: list[Path]) -> list[str]:
    home = str(Path.home())
    env_args = [
        arg for key, value in _minimal_env().items() for arg in ("--setenv", key, value)
    ]
    args = [
        shutil.which("bwrap") or "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        *env_args,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/run",
    ]  # fmt: skip
    if os.path.isdir("/var/run") and not os.path.islink("/var/run"):
        args += ["--tmpfs", "/var/run"]
    args += ["--tmpfs", home]
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and not Path(runtime_dir).is_relative_to("/run"):
        args += ["--tmpfs", runtime_dir]
    for bound in [os.path.realpath(sys.base_prefix), *map(str, import_dirs)]:
        args += ["--ro-bind", bound, bound]
    return [
        *args,
        "--remount-ro", home,
        "--bind", str(run_dir), SANDBOX_TMP,
        "--chdir", SANDBOX_TMP,
    ]  # fmt: skip


def build_command(
    isolated: bool, run_dir: Path, import_dirs: list[Path]
) -> tuple[list[str], dict[str, str]]:
    """Build the argv and environment of one run.

    Args:
        isolated: Run inside bwrap.
        run_dir: Per-run directory holding the code file and bridge socket.
        import_dirs: Directories put first on the run's import path.

    Returns:
        tuple[list[str], dict[str, str]]: The argv and the minimal environment.
    """
    if isolated:
        prefix = [*_bwrap_args(run_dir, import_dirs), os.path.realpath(sys.executable)]
        seen_run_dir = Path(SANDBOX_TMP)
    else:
        prefix = [sys.executable]
        seen_run_dir = run_dir
    argv = [
        *prefix,
        "-I",
        str(RUNNER),
        str(seen_run_dir / SOCKET_FILE),
        str(seen_run_dir / CODE_FILE),
        *map(str, import_dirs),
    ]
    return argv, _minimal_env()


def resolve_isolation(mode: str) -> tuple[bool, str | None]:
    """Decide once at startup whether runs can use bwrap.

    Args:
        mode: "bwrap" or "none".

    Returns:
        tuple[bool, str | None]: Whether runs are isolated, and why not when
        bwrap mode falls back.
    """
    if mode != "bwrap":
        return False, None
    reason: str | None
    if sys.platform != "linux":
        reason = f"not Linux ({sys.platform})"
    elif shutil.which("bwrap") is None:
        reason = "bwrap not found on PATH"
    else:
        reason = _self_test()
    if reason is not None:
        logger.info('"bwrap isolation unavailable: %s"', reason)
    return reason is None, reason


def _self_test() -> str | None:
    with tempfile.TemporaryDirectory(prefix="mcp-exec-") as run_dir:
        argv = [*_bwrap_args(Path(run_dir), [SANDBOX_DIR]), "true"]
        try:
            result = subprocess.run(  # noqa: S603
                argv,
                env=_minimal_env(),
                capture_output=True,
                text=True,
                timeout=SELF_TEST_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"self-test failed: {exc}"
    if result.returncode != 0:
        return f"self-test failed: {result.stderr.strip()}"
    return None


def _apply_budget(stdout: str, stderr: str) -> tuple[str, str, int]:
    total = len(stdout) + len(stderr)
    kept_stdout = stdout[: OUTPUT_BUDGET - min(len(stderr), STDERR_RESERVE)]
    stderr_room = OUTPUT_BUDGET - len(kept_stdout)
    kept_stderr = stderr[len(stderr) - min(len(stderr), stderr_room) :]
    return kept_stdout, kept_stderr, total - len(kept_stdout) - len(kept_stderr)


class _PipeReader(asyncio.Protocol):
    """Decode a pipe, keep at most OUTPUT_BUDGET characters, count the rest."""

    def __init__(self, *, keep_tail: bool) -> None:
        self.text = ""
        self.dropped = 0
        self.closed = asyncio.get_running_loop().create_future()
        self._keep_tail = keep_tail
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def data_received(self, data: bytes) -> None:
        self._add(self._decoder.decode(data))

    def connection_lost(self, exc: Exception | None) -> None:  # noqa: ARG002
        self._add(self._decoder.decode(b"", final=True))
        self.closed.set_result(None)

    def _add(self, chunk: str) -> None:
        # invariant: OUTPUT_BUDGET chars of head (stdout) or tail (stderr) is all
        # _apply_budget can keep, so a runaway run cannot grow server memory.
        self.text += chunk
        excess = len(self.text) - OUTPUT_BUDGET
        if excess <= 0:
            return
        self.dropped += excess
        self.text = self.text[excess:] if self._keep_tail else self.text[:OUTPUT_BUDGET]


async def _read_pipe(
    fd: int, *, keep_tail: bool
) -> tuple[asyncio.ReadTransport, _PipeReader]:
    loop = asyncio.get_running_loop()
    return await loop.connect_read_pipe(
        lambda: _PipeReader(keep_tail=keep_tail), os.fdopen(fd, "rb", 0)
    )


async def _drain(
    pipes: list[tuple[asyncio.ReadTransport, _PipeReader]],
) -> tuple[str, str, int]:
    await asyncio.wait([reader.closed for _, reader in pipes], timeout=DRAIN_LIMIT_S)
    for transport, _ in pipes:
        transport.close()
    out, err = pipes[0][1], pipes[1][1]
    stdout, stderr, omitted = _apply_budget(out.text, err.text)
    return stdout, stderr, omitted + out.dropped + err.dropped


async def _run_process(
    argv: list[str], env: dict[str, str], cwd: Path, timeout_s: int
) -> RunOutcome:
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=env,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=out_w,
            stderr=err_w,
            start_new_session=True,
        )
    except BaseException:
        os.close(out_r)
        os.close(err_r)
        raise
    finally:
        os.close(out_w)
        os.close(err_w)
    pipes = [
        await _read_pipe(out_r, keep_tail=False),
        await _read_pipe(err_r, keep_tail=True),
    ]
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout_s)
    except TimeoutError:
        timed_out = True
    finally:
        # why: also reaps leftovers of the run's process group after a normal exit.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    await proc.wait()
    stdout, stderr, omitted = await _drain(pipes)
    exit_code = None if timed_out else proc.returncode
    return RunOutcome(stdout, stderr, omitted, exit_code, timed_out)


async def run_code(
    code: str,
    timeout_s: int,
    config: SandboxConfig,
    manager: ConnectionManager,
    catalog_path: Path,
) -> RunOutcome:
    """Run code in a subprocess with a bridge to the backend tools.

    Args:
        code: Python source to run.
        timeout_s: Effective timeout in seconds.
        config: Sandbox settings.
        manager: Connection manager used by the bridge.
        catalog_path: Tool catalog used by the bridge.

    Returns:
        RunOutcome: The run's output, after the output budget, and exit status.
    """
    run_dir = Path(tempfile.mkdtemp(prefix="mcp-exec-"))
    bridge = BridgeServer(manager, catalog_path, config.denied)
    try:
        (run_dir / CODE_FILE).write_text(code, encoding="utf-8")
        await bridge.start(run_dir / SOCKET_FILE)
        import_dirs = [SANDBOX_DIR]
        if config.generated_dir is not None:
            import_dirs.append(config.generated_dir)
        argv, env = build_command(config.isolated, run_dir, import_dirs)
        return await _run_process(argv, env, run_dir, timeout_s)
    finally:
        await bridge.close()
        shutil.rmtree(run_dir, ignore_errors=True)
