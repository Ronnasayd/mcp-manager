"""Unit tests for typed wrapper generation from the catalog."""

from __future__ import annotations

import inspect
import logging
import sys
import types
from typing import TYPE_CHECKING, Any

from src.catalog.codegen import (
    render_module,
    render_signature,
    to_identifier,
    unique_identifiers,
)
from src.catalog.schema import CatalogTool

if TYPE_CHECKING:
    import pytest

LIST_ITEMS = CatalogTool(
    server_id="server_a",
    name="list-items",
    description='List items.\nQuotes """ and \\ stay intact.',
    input_schema={
        "type": "object",
        "required": ["owner"],
        "properties": {
            "owner": {"type": "string"},
            "class": {"type": "integer"},
            "3d-view": {"type": "boolean"},
        },
    },
)


def _load(
    tool: CatalogTool, monkeypatch: pytest.MonkeyPatch, name: str | None = None
) -> tuple[Any, list[tuple[str, str, dict[str, Any]]]]:
    """Execute a rendered module against a fake mcp_bridge.

    Args:
        tool: Catalog tool to render.
        monkeypatch: Pytest monkeypatch fixture.
        name: Function name passed to render_module.

    Returns:
        tuple: The generated function and the recorded call_mcp_tool calls.
    """
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def call_mcp_tool(server: str, tool_name: str, arguments: dict[str, Any]) -> str:
        calls.append((server, tool_name, arguments))
        return "backend result"

    fake = types.ModuleType("mcp_bridge")
    fake.call_mcp_tool = call_mcp_tool  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp_bridge", fake)
    namespace: dict[str, Any] = {}
    # why: executing the rendered source is the behaviour under test.
    exec(  # pylint: disable=exec-used
        compile(render_module(tool, name), "<wrapper>", "exec"), namespace
    )
    return namespace[name or to_identifier(tool.name)], calls


def test_wrap_03_signature_and_docstring(monkeypatch):
    function, _ = _load(LIST_ITEMS, monkeypatch)

    params = inspect.signature(function).parameters
    assert list(params) == ["owner", "class_", "_3d_view"]
    assert {p.kind for p in params.values()} == {inspect.Parameter.KEYWORD_ONLY}
    assert params["owner"].default is inspect.Parameter.empty
    assert params["class_"].default is None
    assert params["_3d_view"].default is None
    assert function.__doc__ == LIST_ITEMS.description
    assert render_signature(LIST_ITEMS) == (
        "list_items(*, owner: str, class_: int | None = None, "
        "_3d_view: bool | None = None) -> Any"
    )


def test_wrap_03_json_type_mapping():
    tool = CatalogTool(
        server_id="s",
        name="t",
        input_schema={
            "required": ["s", "i", "n", "b", "a", "o", "m", "r"],
            "properties": {
                "s": {"type": "string"},
                "i": {"type": "integer"},
                "n": {"type": "number"},
                "b": {"type": "boolean"},
                "a": {"type": "array"},
                "o": {"type": "object"},
                "m": {},
                "r": {"$ref": "#/defs/x"},
                "opt": {},
            },
        },
    )

    assert render_signature(tool) == (
        "t(*, s: str, i: int, n: float, b: bool, a: list, o: dict, m: Any, r: Any, "
        "opt: Any = None) -> Any"
    )


def test_wrap_03_no_properties(monkeypatch):
    tool = CatalogTool(server_id="s", name="ping", description="Ping.")

    function, calls = _load(tool, monkeypatch)

    assert render_signature(tool) == "ping() -> Any"
    assert function() == "backend result"
    assert calls == [("s", "ping", {})]


def test_wrap_04_single_property(monkeypatch):
    tool = CatalogTool(
        server_id="s",
        name="get",
        input_schema={"properties": {"id": {"type": "string"}}},
    )
    function, calls = _load(tool, monkeypatch)

    function(id="x")
    function()

    assert calls == [("s", "get", {"id": "x"}), ("s", "get", {})]


def test_wrap_04_none_arguments_omitted(monkeypatch):
    function, calls = _load(LIST_ITEMS, monkeypatch)

    result = function(owner="o", _3d_view=False)

    assert result == "backend result"
    assert calls == [("server_a", "list-items", {"owner": "o", "3d-view": False})]


def test_wrap_05_identifier_conversion():
    assert to_identifier("list-items") == "list_items"
    assert to_identifier("class") == "class_"
    assert to_identifier("3d-view") == "_3d_view"
    assert to_identifier("already_valid") == "already_valid"
    assert to_identifier("a.b c") == "a_b_c"
    assert to_identifier("") == "_"


def test_wrap_05_calls_keep_original_names(monkeypatch):
    function, calls = _load(LIST_ITEMS, monkeypatch)

    function(owner="o", class_=3, _3d_view=True)

    assert calls == [
        ("server_a", "list-items", {"owner": "o", "class": 3, "3d-view": True})
    ]


def test_wrap_12_collisions_and_shadowing(monkeypatch, caplog):
    tool = CatalogTool(
        server_id="s",
        name="call_function",
        input_schema={
            "required": ["arguments"],
            "properties": {
                "arguments": {"type": "object"},
                "a-b": {"type": "string"},
                "a_b": {"type": "string"},
                "call_mcp_tool": {"type": "string"},
                "_call_mcp_tool": {"type": "string"},
            },
        },
    )

    with caplog.at_level(logging.WARNING):
        names = unique_identifiers(["a-b", "a_b", "a.b"])
        function, calls = _load(tool, monkeypatch)
    function(
        arguments={"x": 1},
        a_b="first",
        a_b_2="second",
        call_mcp_tool="c",
        _call_mcp_tool_2="d",
    )

    assert names == ["a_b", "a_b_2", "a_b_3"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("a_b_2" in w and "a_b" in w for w in warnings)
    assert any("_call_mcp_tool_2" in w for w in warnings)
    assert calls == [
        (
            "s",
            "call_function",
            {
                "arguments": {"x": 1},
                "a-b": "first",
                "a_b": "second",
                "call_mcp_tool": "c",
                "_call_mcp_tool": "d",
            },
        )
    ]


def test_wrap_12_name_argument_overrides_function_name(monkeypatch):
    function, calls = _load(LIST_ITEMS, monkeypatch, name="list_items_2")

    function(owner="o")

    assert function.__name__ == "list_items_2"
    assert render_signature(LIST_ITEMS, "list_items_2").startswith("list_items_2(*, ")
    assert calls == [("server_a", "list-items", {"owner": "o"})]
