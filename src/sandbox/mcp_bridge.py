"""Bridge client used by code running under execute_code.

invariant: standard library only; this module runs in the sandbox interpreter,
which has no third-party packages (EXEC-20).
"""

from __future__ import annotations

import json
import socket
from typing import Any

# invariant: set by runner.py before user code runs.
SOCKET_PATH = ""


class McpToolError(Exception):
    """A backend tool call failed or was refused by the bridge."""


def _texts(result: dict[str, Any]) -> list[str]:
    return [b["text"] for b in result.get("content", []) if b.get("type") == "text"]


# why: results are arbitrary JSON values handed to untyped agent code.
def _convert(result: dict[str, Any]) -> Any:  # noqa: ANN401
    """Convert a CallToolResult dict into a value for agent code (ADR-002).

    Args:
        result: CallToolResult as a JSON dict.

    Returns:
        Any: structuredContent, else the first text block parsed as JSON, else
        the joined text, else the content block dicts.
    """
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    texts = _texts(result)
    if not texts:
        return result.get("content", [])
    try:
        return json.loads(texts[0])
    except ValueError:
        return "\n".join(texts)


def call_mcp_tool(
    server: str,
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    raw: bool = False,
) -> Any:  # noqa: ANN401
    """Call a backend tool through the execute_code bridge.

    Args:
        server: Backend server id.
        tool: Tool name on that server.
        arguments: Tool arguments; None sends an empty dict.
        raw: Return the CallToolResult dict unconverted.

    Returns:
        Any: The converted result, or the CallToolResult dict when raw is True.

    Raises:
        McpToolError: The bridge refused the call, closed without a reply, or
            the backend returned isError.
    """
    request = {"server": server, "tool": tool, "arguments": arguments or {}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(SOCKET_PATH)
        sock.sendall(json.dumps(request).encode() + b"\n")
        with sock.makefile("rb") as reader:
            line = reader.readline()
    if not line:
        raise McpToolError("bridge closed the connection without a reply")
    reply = json.loads(line)
    if "error" in reply:
        raise McpToolError(reply["error"])
    result = reply["result"]
    if result.get("isError"):
        raise McpToolError("\n".join(_texts(result)))
    return result if raw else _convert(result)
