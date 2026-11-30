"""Generate typed Python wrappers for catalog tools, used by execute_code."""

from __future__ import annotations

import hashlib
import keyword
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import TYPE_CHECKING

from src.catalog.schema import Catalog

if TYPE_CHECKING:
    from src.catalog.schema import CatalogBackend, CatalogTool

logger = logging.getLogger(__name__)

CODEGEN_VERSION = 1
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


def _type_name(schema: object) -> str:
    """Map a property schema to a Python annotation, `Any` when not one type.

    Args:
        schema: Property schema; JSON Schema also allows booleans here.

    Returns:
        str: The mapped type for a single non-null `type`, else `Any`.
    """
    json_type = schema.get("type") if isinstance(schema, dict) else None
    if isinstance(json_type, list):
        # why: JSON Schema allows `"type": [...]`; nullability is already `| None`.
        non_null = [item for item in json_type if item != "null"]
        json_type = non_null[0] if len(non_null) == 1 else None
    return JSON_TYPES.get(json_type, "Any") if isinstance(json_type, str) else "Any"


def _parameters(tool: CatalogTool) -> list[tuple[str, str, str]]:
    """Return (original name, identifier, rendered parameter) per property."""
    properties = tool.input_schema.get("properties") or {}
    required = set(tool.input_schema.get("required") or [])
    originals = list(properties)
    rendered = []
    for original, identifier in zip(
        originals, unique_identifiers(originals), strict=True
    ):
        type_name = _type_name(properties[original])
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


def wrapper_key(catalog_bytes: bytes, denied: frozenset[str]) -> str:
    """Hash what the generated wrappers depend on.

    Args:
        catalog_bytes: Raw catalog file content.
        denied: Server ids excluded from execute_code.

    Returns:
        str: Hex sha256 of the catalog bytes, the sorted denylist and
        CODEGEN_VERSION, separated by NUL bytes.
    """
    denylist = ",".join(sorted(denied)).encode()
    material = b"\0".join([catalog_bytes, denylist, str(CODEGEN_VERSION).encode()])
    return hashlib.sha256(material).hexdigest()


def _write_server(package: Path, backend: CatalogBackend) -> None:
    package.mkdir()
    names = unique_identifiers([tool.name for tool in backend.tools])
    for tool, name in zip(backend.tools, names, strict=True):
        (package / f"{name}.py").write_text(render_module(tool, name), encoding="utf-8")
    exports = "".join(f"from .{name} import {name}\n" for name in names)
    (package / "__init__.py").write_text(exports, encoding="utf-8")


def _write_package(servers: Path, catalog: Catalog, denied: frozenset[str]) -> None:
    servers.mkdir()
    (servers / "__init__.py").write_text("", encoding="utf-8")
    backends = [backend for backend in catalog.backends if backend.id not in denied]
    names = unique_identifiers([backend.id for backend in backends])
    for backend, name in zip(backends, names, strict=True):
        _write_server(servers / name, backend)


def generate_wrappers(
    catalog_path: Path, denied: frozenset[str], cache_root: Path
) -> Path:
    """Write the `servers` wrapper package for the catalog, once per key.

    Args:
        catalog_path: Tool catalog file.
        denied: Server ids that get no modules.
        cache_root: Cache base, `$XDG_CACHE_HOME` or `~/.cache` in production.

    Returns:
        Path: `<cache_root>/mcp-manager/generated/<key>`, the directory that
        holds `servers/`.

    Raises:
        OSError: The catalog cannot be read or the cache cannot be written.
        ValueError: The catalog content is not a valid catalog.
    """
    data = catalog_path.read_bytes()
    target = cache_root / "mcp-manager" / "generated" / wrapper_key(data, denied)
    if target.is_dir():
        return target
    catalog = Catalog.model_validate_json(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f"{target.name}.tmp", dir=target.parent))
    try:
        _write_package(staging / "servers", catalog, denied)
        try:
            os.rename(staging, target)
        except OSError:
            # invariant: a concurrent start that renamed first wins; its tree is whole.
            if not target.is_dir():
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return target
