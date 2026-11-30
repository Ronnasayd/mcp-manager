"""Unix-socket bridge between code under execute_code and backend tools."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

from src.tools.call_tool import call_tool

if TYPE_CHECKING:
    from pathlib import Path

    from src.backends.connection_manager import ConnectionManager

logger = logging.getLogger(__name__)

# why: tool arguments can be large; asyncio's 64 KiB default rejects them.
REQUEST_LIMIT = 16 * 1024 * 1024


class BridgeServer:
    """Serve one JSON request per connection for a single run."""

    def __init__(
        self,
        manager: ConnectionManager,
        catalog_path: Path,
        denied: frozenset[str],
    ) -> None:
        """Store the backend access used to answer requests.

        Args:
            manager: Connection manager passed to call_tool.
            catalog_path: Tool catalog passed to call_tool.
            denied: Server ids that code may not call.
        """
        self._manager = manager
        self._catalog_path = catalog_path
        self._denied = denied
        self._server: asyncio.Server | None = None

    async def start(self, socket_path: Path) -> None:
        """Listen on a Unix socket.

        Args:
            socket_path: Filesystem path of the socket to create.
        """
        self._server = await asyncio.start_unix_server(
            self._handle, path=str(socket_path), limit=REQUEST_LIMIT
        )

    async def close(self) -> None:
        """Stop listening."""
        if self._server is not None:
            self._server.close()

    async def _answer(self, request: dict[str, Any]) -> dict[str, Any]:
        server = request["server"]
        if server in self._denied:
            return {"error": f"Server '{server}' is disabled for execute_code"}
        result = await call_tool(
            server,
            request["tool"],
            request["arguments"],
            self._manager,
            catalog_path=self._catalog_path,
        )
        return {
            "result": result.model_dump(mode="json", by_alias=True, exclude_none=True)
        }

    async def _reply(self, reader: asyncio.StreamReader) -> dict[str, Any] | None:
        try:
            line = await reader.readline()
            if not line:
                return None
            return await self._answer(json.loads(line))
        except (ValueError, KeyError, TypeError) as exc:
            # why: an over-limit or malformed line must reach the client as an error.
            return {"error": f"Invalid bridge request: {exc}"}

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            reply = await self._reply(reader)
            if reply is None:
                return
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            # why: the run ended mid-request; its reply has no reader (EXEC-14).
            logger.debug("Bridge client disconnected before the reply")
        finally:
            writer.close()
