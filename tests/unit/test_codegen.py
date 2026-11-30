"""Unit tests for typed wrapper generation from the catalog."""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
from pathlib import Path
import sys
import types
from typing import Any

import pytest

from src.catalog import codegen
from src.catalog.codegen import (
    generate_wrappers,
    render_module,
    render_signature,
    to_identifier,
    unique_identifiers,
    wrapper_key,
)
from src.catalog.schema import CatalogTool
from tests.catalog_helpers import write_catalog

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


def test_wrap_03_type_list_and_boolean_schema():
    tool = CatalogTool(
        server_id="s",
        name="t",
        input_schema={
            "required": ["nullable", "multi", "only_null", "free"],
            "properties": {
                "nullable": {"type": ["string", "null"]},
                "multi": {"type": ["string", "integer"]},
                "only_null": {"type": ["null"]},
                "free": True,
                "odd": {"type": {"not": "a type"}},
                "opt": {"type": ["integer", "null"]},
            },
        },
    )

    assert render_signature(tool) == (
        "t(*, nullable: str, multi: Any, only_null: Any, free: Any, "
        "odd: Any = None, opt: int | None = None) -> Any"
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


def _write_catalog(path: Path, tools: dict[str, list[str]]) -> Path:
    """Write a catalog with the given tool names per server.

    Args:
        path: Destination of catalog.json.
        tools: Tool names keyed by server id.

    Returns:
        Path: The catalog path.
    """
    write_catalog(
        path, {server: [{"name": n} for n in names] for server, names in tools.items()}
    )
    return path


def _files(root: Path) -> dict[str, int]:
    return {
        str(p.relative_to(root)): p.stat().st_mtime_ns
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _generated(cache_root: Path) -> Path:
    return cache_root / "mcp-manager" / "generated"


def test_wrap_01_module_per_tool_under_key_dir(tmp_path):
    catalog = _write_catalog(
        tmp_path / "catalog.json",
        {"server_a": ["list-items", "a-b", "a_b"], "server-b": ["ping"]},
    )
    material = catalog.read_bytes() + b"\0" + b"\0" + b"1"
    expected_key = hashlib.sha256(material).hexdigest()

    result = generate_wrappers(catalog, frozenset(), tmp_path / "cache")

    assert result == _generated(tmp_path / "cache") / expected_key
    assert set(_files(result)) == {
        "servers/__init__.py",
        "servers/server_a/__init__.py",
        "servers/server_a/list_items.py",
        "servers/server_a/a_b.py",
        "servers/server_a/a_b_2.py",
        "servers/server_b/__init__.py",
        "servers/server_b/ping.py",
    }
    init = (result / "servers/server_a/__init__.py").read_text(encoding="utf-8")
    assert "from .list_items import list_items" in init
    assert "from .a_b_2 import a_b_2" in init
    module = (result / "servers/server_a/a_b_2.py").read_text(encoding="utf-8")
    assert "def a_b_2() -> Any:" in module
    assert "'a_b'" in module


def test_wrap_01_key_uses_sorted_denylist():
    data = b"{}"

    ids = ["h", "c", "f", "a", "g", "b", "e", "d"]

    key = wrapper_key(data, frozenset(ids))

    assert key == hashlib.sha256(b"{}\0a,b,c,d,e,f,g,h\0" + b"1").hexdigest()


def test_wrap_02_existing_dir_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = _write_catalog(tmp_path / "catalog.json", {"server_a": ["ping"]})
    first = generate_wrappers(catalog, frozenset(), tmp_path / "cache")
    before = _files(_generated(tmp_path / "cache"))

    def no_render(*_args: object) -> str:
        raise AssertionError("a reused key directory must not be regenerated")

    monkeypatch.setattr(codegen, "render_module", no_render)

    second = generate_wrappers(catalog, frozenset(), tmp_path / "cache")

    assert second == first
    assert _files(_generated(tmp_path / "cache")) == before
    assert [p.name for p in _generated(tmp_path / "cache").iterdir()] == [first.name]


def test_wrap_06_denied_servers_skipped(tmp_path):
    catalog = _write_catalog(
        tmp_path / "catalog.json", {"server_a": ["ping"], "server_b": ["ping"]}
    )

    result = generate_wrappers(catalog, frozenset({"server_b"}), tmp_path / "cache")

    assert (result / "servers/server_a/ping.py").is_file()
    assert not (result / "servers/server_b").exists()


def test_wrap_10_atomic_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = _write_catalog(tmp_path / "catalog.json", {"server_a": ["ping"]})
    target = _generated(tmp_path / "cache") / wrapper_key(
        catalog.read_bytes(), frozenset()
    )
    real_rename = os.rename
    staging_parents: list[Path] = []

    def racing_rename(src: str, dst: str) -> None:
        staging_parents.append(Path(src).parent)
        (Path(dst) / "servers").mkdir(parents=True)
        (Path(dst) / "servers" / "winner.py").write_text("", encoding="utf-8")
        real_rename(src, dst)

    monkeypatch.setattr(codegen.os, "rename", racing_rename)

    result = generate_wrappers(catalog, frozenset(), tmp_path / "cache")

    assert result == target
    assert set(_files(result)) == {"servers/winner.py"}
    assert staging_parents == [target.parent]
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_wrap_10_failed_write_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = _write_catalog(tmp_path / "catalog.json", {"server_a": ["ping"]})

    def failing_render(*_args: object) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(codegen, "render_module", failing_render)

    with pytest.raises(OSError, match="disk full"):
        generate_wrappers(catalog, frozenset(), tmp_path / "cache")

    assert not list(_generated(tmp_path / "cache").iterdir())


def test_wrap_11_new_key_on_change(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    catalog = _write_catalog(tmp_path / "catalog.json", {"server_a": ["ping"]})
    original = generate_wrappers(catalog, frozenset(), cache)

    denied = generate_wrappers(catalog, frozenset({"server_a"}), cache)
    _write_catalog(catalog, {"server_a": ["ping", "pong"]})
    changed = generate_wrappers(catalog, frozenset(), cache)
    monkeypatch.setattr(codegen, "CODEGEN_VERSION", 2)
    versioned = generate_wrappers(catalog, frozenset(), cache)

    keys = {original.name, denied.name, changed.name, versioned.name}
    assert len(keys) == 4
    assert {p.name for p in _generated(cache).iterdir()} == keys
    assert set(_files(original)) == {
        "servers/__init__.py",
        "servers/server_a/__init__.py",
        "servers/server_a/ping.py",
    }
    assert set(_files(changed)) == {
        "servers/__init__.py",
        "servers/server_a/__init__.py",
        "servers/server_a/ping.py",
        "servers/server_a/pong.py",
    }
