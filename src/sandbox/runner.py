"""Entry script for one execute_code run.

Usage: python -I runner.py <socket path> <code path> <import dir>...

invariant: standard library only; -I ignores PYTHONPATH and leaves the script
directory off sys.path, so this script sets the import path itself.
"""

import importlib
import os
import resource
import sys
from typing import Any

MEMORY_LIMIT_BYTES = 1024**3


def main() -> None:
    """Apply the memory limit, wire the bridge client and run the code."""
    # why: set here, not with preexec_fn, which is unsafe in a threaded parent.
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    # why: SPEC_DEVIATION: bwrap sets PWD after --clearenv; SBX-10 allows only 3 vars.
    os.environ.pop("PWD", None)
    sys.path[:0] = sys.argv[3:]
    bridge_client: Any = importlib.import_module("mcp_bridge")
    bridge_client.SOCKET_PATH = sys.argv[1]
    with open(sys.argv[2], encoding="utf-8") as code_file:
        source = code_file.read()
    # why: running agent code is this script's purpose; isolation is the caller's job.
    exec(compile(source, "<execute_code>", "exec"), {"__name__": "__main__"})  # noqa: S102  # pylint: disable=exec-used


if __name__ == "__main__":
    main()
