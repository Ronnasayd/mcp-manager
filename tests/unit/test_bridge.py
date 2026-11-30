"""Unit tests for the execute_code bridge server over a real Unix socket."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.sandbox import bridge as bridge_module
from src.sandbox import mcp_bridge
from src.sandbox.bridge import BridgeServer
from src.sandbox.mcp_bridge import McpToolError, call_mcp_tool
from tests.catalog_helpers import write_catalog

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

ROWS = {"content": [{"type": "text", "text": '{"rows": [1]}'}]}


@pytest.fixture
def catalog_path(tmp_path: Path) -> Path:
    """Write a catalog with one tool on each of two servers.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        Path: Path to catalog.json.
    """
    schema = {
        "type": "object",
        "required": ["query"],
        "properties": {"query": {"type": "string"}},
    }
    path = tmp_path / "catalog.json"
    tool = {"name": "search_records", "description": "d", "input_schema": schema}
    write_catalog(path, {"server_a": [tool], "server_b": [tool]})
    return path


@pytest.fixture
def manager() -> MagicMock:
    """Build a manager whose call_tool is an AsyncMock.

    Returns:
        MagicMock: The mocked manager.
    """
    mock = MagicMock()
    mock.call_tool = AsyncMock(return_value=ROWS)
    return mock


async def _start(
    tmp_path: Path,
    manager: MagicMock,
    catalog_path: Path,
    denied: frozenset[str] = frozenset(),
) -> BridgeServer:
    server = BridgeServer(manager, catalog_path, denied)
    await server.start(tmp_path / "bridge.sock")
    return server


@pytest.fixture
async def bridge(
    tmp_path: Path,
    manager: MagicMock,
    catalog_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[BridgeServer]:
    """Start a bridge with an empty denylist and point mcp_bridge at it.

    Args:
        tmp_path: Pytest temporary directory.
        manager: Mocked connection manager.
        catalog_path: Test catalog path.
        monkeypatch: Pytest monkeypatch fixture.

    Yields:
        BridgeServer: The running bridge.
    """
    server = await _start(tmp_path, manager, catalog_path)
    monkeypatch.setattr(mcp_bridge, "SOCKET_PATH", str(tmp_path / "bridge.sock"))
    yield server
    await server.close()


async def _call(server: str, tool: str, arguments: dict[str, Any]) -> Any:
    return await asyncio.to_thread(call_mcp_tool, server, tool, arguments)


async def test_exec_01_forwards_to_call_tool(bridge, manager):
    result = await _call("server_a", "search_records", {"query": "x"})

    assert result == {"rows": [1]}
    manager.call_tool.assert_awaited_once_with(
        "server_a", "search_records", {"query": "x"}
    )


async def test_exec_12_unknown_tool_text(bridge, manager):
    with pytest.raises(McpToolError) as exc_info:
        await _call("server_a", "ghost", {})

    assert str(exc_info.value) == "Tool 'ghost' not found on server 'server_a'"
    manager.call_tool.assert_not_awaited()


async def test_exec_13_validation_text(bridge, manager):
    with pytest.raises(McpToolError) as exc_info:
        await _call("server_a", "search_records", {})

    message = str(exc_info.value)
    assert message.startswith("Validation failed: Missing required argument: 'query'")
    assert "Expected schema:" in message
    manager.call_tool.assert_not_awaited()


async def test_cfg_02_denied_server_refused(
    tmp_path, manager, catalog_path, monkeypatch
):
    server = await _start(tmp_path, manager, catalog_path, frozenset({"server_b"}))
    monkeypatch.setattr(mcp_bridge, "SOCKET_PATH", str(tmp_path / "bridge.sock"))
    try:
        with pytest.raises(McpToolError) as exc_info:
            await _call("server_b", "search_records", {"query": "x"})
        allowed = await _call("server_a", "search_records", {"query": "x"})
    finally:
        await server.close()

    assert str(exc_info.value) == "Server 'server_b' is disabled for execute_code"
    assert allowed == {"rows": [1]}
    manager.call_tool.assert_awaited_once_with(
        "server_a", "search_records", {"query": "x"}
    )


async def test_exec_14_disconnect_before_reply_ignored(
    bridge: BridgeServer,
    manager: MagicMock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_call(*_args: object) -> dict[str, Any]:
        started.set()
        await release.wait()
        return ROWS

    manager.call_tool.side_effect = slow_call
    loop_errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: loop_errors.append(context)
    )
    request = {
        "server": "server_a",
        "tool": "search_records",
        "arguments": {"query": "x"},
    }
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(tmp_path / "bridge.sock"))
    client.sendall(json.dumps(request).encode() + b"\n")
    await asyncio.wait_for(started.wait(), timeout=5)
    client.close()

    with caplog.at_level(logging.WARNING):
        release.set()
        await asyncio.sleep(0.3)
        manager.call_tool.side_effect = None
        after = await _call("server_a", "search_records", {"query": "x"})

    assert not loop_errors
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert after == {"rows": [1]}


async def test_exec_14_disconnect_before_request_ignored(
    bridge: BridgeServer, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    loop_errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: loop_errors.append(context)
    )
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(tmp_path / "bridge.sock"))

    with caplog.at_level(logging.WARNING):
        client.close()
        await asyncio.sleep(0.3)
        after = await _call("server_a", "search_records", {"query": "x"})

    assert not loop_errors
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert after == {"rows": [1]}


async def test_result_reaches_code_with_meta_key(bridge, manager):
    manager.call_tool.return_value = {**ROWS, "_meta": {"trace": "t1"}}

    result = await asyncio.to_thread(
        call_mcp_tool, "server_a", "search_records", {"query": "x"}, raw=True
    )

    assert result == {**ROWS, "_meta": {"trace": "t1"}, "isError": False}


async def test_bridge_accepts_request_above_default_line_limit(bridge, manager):
    query = "a" * 200_000

    result = await _call("server_a", "search_records", {"query": query})

    assert result == {"rows": [1]}
    manager.call_tool.assert_awaited_once_with(
        "server_a", "search_records", {"query": query}
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (b"not json\n", "Invalid bridge request: "),
        (b'{"server": "server_a"}\n', "Invalid bridge request: 'tool'"),
        (b"1\n", "Invalid bridge request: 'int' object is not subscriptable"),
    ],
)
async def test_bridge_replies_error_to_malformed_request(
    bridge: BridgeServer, manager: MagicMock, tmp_path: Path, line: bytes, expected: str
) -> None:
    def roundtrip() -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(tmp_path / "bridge.sock"))
            client.sendall(line)
            return json.loads(client.makefile("rb").readline())

    reply = await asyncio.to_thread(roundtrip)

    assert reply["error"].startswith(expected)
    manager.call_tool.assert_not_awaited()


async def test_bridge_replies_error_to_request_over_limit(
    tmp_path, manager, catalog_path, monkeypatch
):
    monkeypatch.setattr(bridge_module, "REQUEST_LIMIT", 1024)
    monkeypatch.setattr(mcp_bridge, "SOCKET_PATH", str(tmp_path / "bridge.sock"))
    server = await _start(tmp_path, manager, catalog_path)
    try:
        with pytest.raises(McpToolError) as exc_info:
            await _call("server_a", "search_records", {"query": "a" * 2048})
    finally:
        await server.close()

    assert str(exc_info.value).startswith("Invalid bridge request: ")
    manager.call_tool.assert_not_awaited()


async def test_bridge_sends_nothing_for_empty_request(bridge, tmp_path):
    def roundtrip() -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(tmp_path / "bridge.sock"))
            client.shutdown(socket.SHUT_WR)
            return client.makefile("rb").read()

    assert await asyncio.to_thread(roundtrip) == b""
