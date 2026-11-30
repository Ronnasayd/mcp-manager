"""Unit tests for the sandbox client module mcp_bridge."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import socket
import sys
import threading
from typing import TYPE_CHECKING, Any

import pytest

from src.sandbox import mcp_bridge
from src.sandbox.mcp_bridge import McpToolError, call_mcp_tool

if TYPE_CHECKING:
    from collections.abc import Iterator

IMAGE = {"type": "image", "data": "aGk=", "mimeType": "image/png"}


class FakeBridge:
    """Unix-socket server that answers each connection with a queued reply."""

    def __init__(self, path: Path) -> None:
        """Bind the socket and start serving in a thread.

        Args:
            path: Filesystem path for the Unix socket.
        """
        self.path = path
        self.requests: list[dict[str, Any]] = []
        self.replies: list[bytes] = []
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(path))
        self._sock.listen()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def reply(self, payload: dict[str, Any]) -> None:
        """Queue one JSON reply line.

        Args:
            payload: Object to send as the next reply.
        """
        self.replies.append(json.dumps(payload).encode() + b"\n")

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as reader:
                self.requests.append(json.loads(reader.readline()))
                conn.sendall(self.replies.pop(0) if self.replies else b"")

    def close(self) -> None:
        """Stop accepting connections."""
        self._sock.close()


@pytest.fixture
def bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBridge]:
    """Start a fake bridge and point mcp_bridge at it.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest monkeypatch fixture.

    Yields:
        FakeBridge: The running fake bridge.
    """
    fake = FakeBridge(tmp_path / "b.sock")
    monkeypatch.setattr(mcp_bridge, "SOCKET_PATH", str(fake.path))
    yield fake
    fake.close()


def _text(*texts: str) -> list[dict[str, str]]:
    return [{"type": "text", "text": t} for t in texts]


def test_request_carries_server_tool_and_arguments(bridge):
    bridge.reply({"result": {"content": _text("ok")}})

    call_mcp_tool("github", "list_issues", {"owner": "o"})

    assert bridge.requests == [
        {"server": "github", "tool": "list_issues", "arguments": {"owner": "o"}}
    ]


def test_missing_arguments_are_sent_as_empty_dict(bridge):
    bridge.reply({"result": {"content": _text("ok")}})

    call_mcp_tool("github", "list_issues")

    assert bridge.requests[0]["arguments"] == {}


def test_exec_08_backend_error_raises(bridge):
    bridge.reply({"result": {"content": _text("boom", "detail"), "isError": True}})

    with pytest.raises(McpToolError) as exc_info:
        call_mcp_tool("srv", "tool", {})

    assert str(exc_info.value) == "boom\ndetail"


def test_cfg_03_denied_error_raises(bridge):
    bridge.reply({"error": "Server 'srv' is disabled for execute_code"})

    with pytest.raises(McpToolError) as exc_info:
        call_mcp_tool("srv", "tool", {})

    assert str(exc_info.value) == "Server 'srv' is disabled for execute_code"


def test_closed_connection_without_reply_raises(bridge):
    with pytest.raises(McpToolError):
        call_mcp_tool("srv", "tool", {})


def test_exec_19_conversion_order_and_raw(bridge):
    structured = {
        "content": _text('{"a": 1}'),
        "structuredContent": {"s": 2},
    }
    bridge.reply({"result": structured})
    bridge.reply({"result": {"content": _text('{"a": 1}', "x")}})
    bridge.reply({"result": {"content": _text("not json", "second")}})
    bridge.reply({"result": {"content": [IMAGE]}})
    bridge.reply({"result": structured})

    assert call_mcp_tool("srv", "t") == {"s": 2}
    assert call_mcp_tool("srv", "t") == {"a": 1}
    assert call_mcp_tool("srv", "t") == "not json\nsecond"
    assert call_mcp_tool("srv", "t") == [IMAGE]
    assert call_mcp_tool("srv", "t", raw=True) == structured


def test_raw_still_raises_on_backend_error(bridge):
    error_result = {"content": _text("boom"), "isError": True}
    bridge.reply({"result": error_result})

    with pytest.raises(McpToolError):
        call_mcp_tool("srv", "t", raw=True)


def test_exec_20_stdlib_only_imports():
    source = Path(mcp_bridge.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    modules = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }

    assert modules
    assert modules <= sys.stdlib_module_names
