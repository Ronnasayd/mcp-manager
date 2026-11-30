#!/usr/bin/env python3
"""SessionStart/UserPromptSubmit hook: injects mcp-manager usage context.

Usage: mcp_manager_context.py <path-to-catalog.json>

The first UserPromptSubmit after a SessionStart emits nothing, because the
SessionStart context reaches the model in the same turn.
"""

import hashlib
import json
from pathlib import Path
import sys
import tempfile

STATE_DIR = Path(tempfile.gettempdir()) / "mcp-manager-hook"

SERVER_DESCRIPTIONS: dict[str, str] = {
    "vrep": "CoppeliaSim (V-REP): search API docs, call functions on running sim",
    "krita": "Krita: documents, layers, drawing, filters, run Python in Krita",
    "figma-console": "Figma: design tokens, components, nodes, plugin console, audits",
    "similarity-mcp": "Text similarity: pairwise cosine matrix from embeddings",
    "rea": "Reverse engineering: native, managed, Electron, firmware, browser targets",
    "rag-rat": "Repo intel: semantic search, symbols, callers, impact",
    "codebase-memory": "Code graph: index repo, trace calls, file outlines",
    "serena": "LSP-based semantic code navigation and symbol-level editing",
    "godot": "Godot engine: launch editor, run projects, read debug output",
    "magick": "ImageMagick: convert, resize, and transform images",
    "image-tools": "Image inspection: load, dimensions, crop, sample pixel colors",
    "blender": "Blender: inspect scenes and execute Python code in Blender",
    "mobile-mcp": "Android/iOS device automation: apps, taps, screenshots",
    "notebooklm": "NotebookLM: manage notebooks, ask questions on sources",
    "iconify": "Iconify: search and fetch icons/icon sets (SVG)",
    "sequentialthinking": "Structured step-by-step reasoning for complex problems",
    "taskmaster-ai": "Task Master: project tasks, subtasks, statuses, PRDs",
    "chrome-devtools": "Chrome DevTools: drive browser, network, console, perf",
    "exa": "Exa: web search and web page fetch",
    "next-devtools": "Next.js dev tools: docs, running-app inspection, browser eval",
    "a11y": "Accessibility audits of web pages (axe)",
    "playwright": "Browser automation and E2E tests (Playwright)",
    "csv-editor": "CSV load/edit/analyze/export",
    "html-to-markdown": "Convert HTML/web pages to Markdown and save it",
    "json-mcp-filter": "Inspect JSON schema and filter large JSON files",
    "large-file": "Read, search, and navigate large files in chunks",
    "laya": "Laya: fast(cpu) typed-decision classifier (choice/score/prob)",
    "clef": "Clef: Web-api LLM typed-decision classifier (choice/score/probability)",
    "drawio": "draw.io: generate/edit diagrams from XML, CSV, Mermaid; search shapes",
}


def load_json(path: str | None) -> dict | None:
    """Load a JSON file, returning None when missing or invalid."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def build_context(catalog_path: str | None) -> str:
    """Build the mcp-manager explanation and server table for hook output.

    Args:
        catalog_path: Path to catalog.json produced by generate.sh, or None.

    Returns:
        Markdown text explaining mcp-manager and listing available servers.
    """
    lines = [
        "# mcp-manager",
        "",
        "mcp-manager is a proxy in front of several MCP backend servers. "
        "It exposes 6 tools: `list_servers`, `search_tools`, `get_tool_schema`, "
        "`call_tool`, `get_tools_by_server`, `execute_code`.",
        "",
        "Flow to use any backend tool:",
        "1. Find the tool: `search_tools(query, detail=...)` (semantic search; "
        '`detail` is "name", "summary" (default) or "full"), or `list_servers` '
        "and `get_tools_by_server(server)` to browse by backend.",
        '2. Load its schema: `search_tools(..., detail="full")` returns '
        '`input_schema` and the wrapper `signature`; `detail="full"` replaces '
        "`get_tool_schema` — `get_tool_schema(server, tool_name)` also works. "
        "ALWAYS load the schema before calling, arguments must match it.",
        "3. Execute: `call_tool(server, tool_name, arguments)`.",
        "",
        "Use `execute_code(code, timeout_s)` (stdio transport only) for tasks with "
        "several tool calls or large intermediate results: the Python code calls "
        "tools with `from mcp_bridge import call_mcp_tool` or "
        "`from servers import <server>`, and only what it prints comes back.",
        "",
        "## Available servers",
        "",
    ]

    catalog = load_json(catalog_path)

    if catalog is None:
        lines.append("(catalog.json not available — run generate.sh to build it)")
    else:
        lines.append("| Server | Tools | Description |")
        lines.append("| --- | --- | --- |")
        for backend in catalog.get("backends", []):
            server_id = backend.get("id", "?")
            tool_count = backend.get("tool_count", len(backend.get("tools", [])))
            description = SERVER_DESCRIPTIONS.get(server_id, "")
            lines.append(f"| {server_id} | {tool_count} | {description} |")

    return "\n".join(lines)


def _marker(state_dir: Path, session_id: str) -> Path:
    # why: session_id comes from stdin; hashing keeps the path inside state_dir.
    return state_dir / hashlib.sha256(session_id.encode()).hexdigest()


def _skip_first_prompt(event: str, session_id: str | None, state_dir: Path) -> bool:
    """Track SessionStart per session; return True for the prompt that follows it."""
    if not session_id:
        return False
    marker = _marker(state_dir, session_id)
    try:
        if event == "SessionStart":
            state_dir.mkdir(parents=True, exist_ok=True)
            marker.touch()
            return False
        if event == "UserPromptSubmit" and marker.exists():
            marker.unlink()
            return True
    except OSError:
        # hazard: state dir unwritable; emitting twice beats failing the hook.
        pass
    return False


def handle_event(
    payload: dict, catalog_path: str | None, state_dir: Path = STATE_DIR
) -> dict | None:
    """Build the hook output for one event, or None when it must stay silent.

    Args:
        payload: Hook stdin payload (`hook_event_name`, `session_id`).
        catalog_path: Path to catalog.json, or None.
        state_dir: Directory holding per-session SessionStart markers.

    Returns:
        The hookSpecificOutput JSON object, or None for the first
        UserPromptSubmit after a SessionStart in the same session.
    """
    event = payload.get("hook_event_name", "UserPromptSubmit")
    if _skip_first_prompt(event, payload.get("session_id"), state_dir):
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": build_context(catalog_path),
        }
    }


def main() -> None:
    """Read the hook's stdin payload, then emit additionalContext as JSON."""
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    catalog_path = sys.argv[1] if len(sys.argv) > 1 else None
    output = handle_event(payload, catalog_path)
    if output is not None:
        sys.stdout.write(json.dumps(output) + "\n")


if __name__ == "__main__":
    main()
