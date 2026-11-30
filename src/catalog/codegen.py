"""Generate typed Python wrappers for catalog tools, used by execute_code."""

from __future__ import annotations

import keyword
import logging
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.catalog.schema import CatalogTool

logger = logging.getLogger(__name__)

CALL_ALIAS = "_call_mcp_tool"
# invariant: generated names never take these; the module itself uses them.
RESERVED = frozenset({CALL_ALIAS, "_pairs", "__init__"})
JSON_TYPES = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
}


def to_identifier(name: str) -> str:
    """Convert a server, tool or property name into a Python identifier.

    Args:
        name: Original name from the catalog.

    Returns:
        str: The name itself when valid, else invalid characters replaced by
        `_`, `_` before a leading digit and `_` after a keyword.
    """
    if name.isidentifier() and not keyword.iskeyword(name):
        return name
    identifier = re.sub(r"\W", "_", name) or "_"
    if identifier[0].isdigit():
        identifier = f"_{identifier}"
    if keyword.iskeyword(identifier):
        identifier = f"{identifier}_"
    return identifier


def unique_identifiers(
    names: list[str], reserved: frozenset[str] = RESERVED
) -> list[str]:
    """Convert names to identifiers, suffixing `_2`, `_3`, ... on collisions.

    Args:
        names: Original names in catalog order.
        reserved: Identifiers that no name may take.

    Returns:
        list[str]: One distinct identifier per name, in the same order.
    """
    taken = set(reserved)
    result = []
    for name in names:
        base = to_identifier(name)
        identifier, suffix = base, 2
        while identifier in taken:
            identifier, suffix = f"{base}_{suffix}", suffix + 1
        if identifier != base:
            logger.warning(
                '"wrapper name collision: %s becomes %s instead of %s"',
                name,
                identifier,
                base,
            )
        taken.add(identifier)
        result.append(identifier)
    return result


def _parameters(tool: CatalogTool) -> list[tuple[str, str, str]]:
    """Return (original name, identifier, rendered parameter) per property."""
    properties = tool.input_schema.get("properties") or {}
    required = set(tool.input_schema.get("required") or [])
    originals = list(properties)
    rendered = []
    for original, identifier in zip(
        originals, unique_identifiers(originals), strict=True
    ):
        type_name = JSON_TYPES.get(properties[original].get("type"), "Any")
        if original in required:
            text = f"{identifier}: {type_name}"
        elif type_name == "Any":
            text = f"{identifier}: Any = None"
        else:
            text = f"{identifier}: {type_name} | None = None"
        rendered.append((original, identifier, text))
    return rendered


def render_signature(tool: CatalogTool, name: str | None = None) -> str:
    """Render the Python signature of a tool's generated wrapper.

    Args:
        tool: Catalog tool.
        name: Function name; defaults to the tool name as an identifier.

    Returns:
        str: For example `list_issues(*, owner: str, state: str | None = None) -> Any`.
    """
    params = [text for _, _, text in _parameters(tool)]
    inner = f"*, {', '.join(params)}" if params else ""
    return f"{name or to_identifier(tool.name)}({inner}) -> Any"


def render_module(tool: CatalogTool, name: str | None = None) -> str:
    """Render the source of one wrapper module.

    Args:
        tool: Catalog tool.
        name: Function name; defaults to the tool name as an identifier.

    Returns:
        str: Module source defining one keyword-only function that sends only
        non-None arguments, under their original names, to call_mcp_tool.
    """
    pairs = ", ".join(
        f"({original!r}, {identifier})" for original, identifier, _ in _parameters(tool)
    )
    return (
        "from typing import Any\n\n"
        f"from mcp_bridge import call_mcp_tool as {CALL_ALIAS}\n\n\n"
        f"def {render_signature(tool, name)}:\n"
        f"    {tool.description!r}\n"
        f"    _pairs = ({pairs}{',' if pairs else ''})\n"
        f"    return {CALL_ALIAS}(\n"
        f"        {tool.server_id!r},\n"
        f"        {tool.name!r},\n"
        "        {_key: _value for _key, _value in _pairs if _value is not None},\n"
        "    )\n"
    )
