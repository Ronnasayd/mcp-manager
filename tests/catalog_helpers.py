"""Shared builder for catalog.json files in tests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.catalog.schema import Catalog, CatalogBackend, CatalogTool

if TYPE_CHECKING:
    from pathlib import Path


def write_catalog(path: Path, tools: dict[str, list[dict[str, Any]]]) -> Catalog:
    """Write a catalog with one http backend per server id.

    Args:
        path: Destination of catalog.json.
        tools: CatalogTool fields (without server_id) keyed by server id.

    Returns:
        Catalog: The catalog written to *path*.
    """
    catalog = Catalog(
        backends=[
            CatalogBackend(
                id=server,
                name=server,
                type="http",
                tools=[CatalogTool(server_id=server, **fields) for fields in specs],
            )
            for server, specs in tools.items()
        ]
    )
    path.write_text(catalog.model_dump_json(), encoding="utf-8")
    return catalog
