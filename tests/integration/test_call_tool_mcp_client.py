"""In-memory MCP client tests for the call_tool passthrough."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, ImageContent, TextContent
import pytest

from src.catalog.schema import Catalog, CatalogBackend, CatalogTool
from src.catalog.vector_store import build_index
from src.proxy.server import build_mcp_server
from src.tools.search_tools import invalidate_catalog_cache

if TYPE_CHECKING:
    from pathlib import Path

IMAGE = {"type": "image", "data": "aGk=", "mimeType": "image/png"}


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the backend connection manager with a mock.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        AsyncMock: The mocked manager.call_tool.
    """
    manager = MagicMock()
    manager.call_tool = AsyncMock()
    monkeypatch.setattr("src.proxy.server._load_manager", lambda _path: manager)
    return manager.call_tool


async def _call(tmp_path: Path, tool_name: str = "my_tool") -> CallToolResult:
    """Call the proxy call_tool tool through an in-memory MCP client.

    Args:
        tmp_path: Directory for the temporary config and catalog.
        tool_name: Backend tool name to request.

    Returns:
        CallToolResult: The result as seen by the client.
    """
    tool = CatalogTool(server_id="srv", name="my_tool", description="d")
    catalog = Catalog(
        backends=[CatalogBackend(id="srv", name="srv", type="http", tools=[tool])]
    )
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(catalog.model_dump_json(), encoding="utf-8")
    mcp, _ = build_mcp_server(tmp_path / "backends.json", catalog_path)

    async with create_connected_server_and_client_session(mcp) as client:
        return await client.call_tool(
            "call_tool", {"server": "srv", "tool_name": tool_name, "arguments": {}}
        )


class TestCallToolThroughMcpClient:
    async def test_json_text_is_single_encoded(self, tmp_path, backend):
        backend.return_value = {"content": [{"type": "text", "text": '{"a": 1}'}]}

        result = await _call(tmp_path)

        assert result.content == [TextContent(type="text", text='{"a": 1}')]

    async def test_image_block_arrives_as_image(self, tmp_path, backend):
        backend.return_value = {"content": [IMAGE]}

        result = await _call(tmp_path)

        assert result.content == [ImageContent(**IMAGE)]

    async def test_backend_error_visible(self, tmp_path, backend):
        backend.return_value = {
            "content": [{"type": "text", "text": "boom"}],
            "isError": True,
        }

        result = await _call(tmp_path)

        assert result.isError is True
        assert result.content == [TextContent(type="text", text="boom")]

    async def test_unknown_tool_is_error(self, tmp_path, backend):
        result = await _call(tmp_path, tool_name="ghost")

        assert result.isError is True
        assert result.content == [
            TextContent(type="text", text="Tool 'ghost' not found on server 'srv'")
        ]
        backend.assert_not_called()

    async def test_tool_description_has_no_envelope_fields(self, tmp_path, backend):
        mcp, _ = build_mcp_server(tmp_path / "backends.json", tmp_path / "c.json")

        async with create_connected_server_and_client_session(mcp) as client:
            tools = (await client.list_tools()).tools

        description = next(t.description for t in tools if t.name == "call_tool")
        assert description
        assert "elapsed_ms" not in description
        assert "success" not in description


async def test_srch_04_invalid_detail_is_error(tmp_path, backend):
    mcp, _ = build_mcp_server(tmp_path / "backends.json", tmp_path / "c.json")

    async with create_connected_server_and_client_session(mcp) as client:
        result = await client.call_tool(
            "search_tools", {"query": "x", "detail": "bogus"}
        )

    assert result.isError is True
    text = result.content[0].text if isinstance(result.content[0], TextContent) else ""
    assert "'name'" in text
    assert "'summary'" in text
    assert "'full'" in text


async def test_srch_05_description_semantic(tmp_path, backend):
    mcp, _ = build_mcp_server(tmp_path / "backends.json", tmp_path / "c.json")

    async with create_connected_server_and_client_session(mcp) as client:
        tools = (await client.list_tools()).tools

    description = next(t.description for t in tools if t.name == "search_tools")
    assert description
    assert "semantic" in description
    assert "fuzzy" not in description


async def test_srch_02_name_detail_via_client(tmp_path, backend):
    tool = CatalogTool(server_id="srv", name="my_tool", description="Fetch records")
    catalog = Catalog(
        backends=[CatalogBackend(id="srv", name="srv", type="http", tools=[tool])]
    )
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(catalog.model_dump_json(), encoding="utf-8")
    build_index(catalog, catalog_path.with_suffix(".db"))
    mcp, _ = build_mcp_server(tmp_path / "backends.json", catalog_path)
    invalidate_catalog_cache()

    try:
        async with create_connected_server_and_client_session(mcp) as client:
            result = await client.call_tool(
                "search_tools", {"query": "fetch records", "detail": "name"}
            )
    finally:
        invalidate_catalog_cache()

    assert result.isError is False
    assert result.structuredContent is not None
    assert [set(r) for r in result.structuredContent["result"]] == [
        {"server", "name", "key", "score"}
    ]
