import json
import re

from src.hooks.mcp_manager_context import (
    SERVER_DESCRIPTIONS,
    build_context,
    handle_event,
)


def _catalog(tmp_path, ids):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"backends": [{"id": i, "tool_count": 1} for i in ids]}))
    return str(path)


def test_includes_description_for_known_server(tmp_path):
    out = build_context(_catalog(tmp_path, ["exa"]))

    assert "| Server | Tools | Description |" in out
    assert f"| exa | 1 | {SERVER_DESCRIPTIONS['exa']} |" in out


def test_unknown_server_leaves_description_empty(tmp_path):
    out = build_context(_catalog(tmp_path, ["new-server"]))

    assert "| new-server | 1 |  |" in out


def test_every_cataloged_server_has_description():
    with open("catalog.json", encoding="utf-8") as f:
        ids = {b["id"] for b in json.load(f)["backends"]}

    assert ids <= SERVER_DESCRIPTIONS.keys()


def test_hook_01_describes_six_tools_and_execute_code():
    out = build_context(None)

    assert {
        "list_servers",
        "search_tools",
        "get_tool_schema",
        "call_tool",
        "get_tools_by_server",
        "execute_code",
    } <= set(re.findall(r"`(\w+)`", out))
    assert "6 tools" in out
    assert "semantic" in out
    assert "fuzzy" not in out
    assert 'detail="full"' in out
    assert '`detail` is "name", "summary" (default) or "full"' in out
    assert 'detail="full"` replaces `get_tool_schema`' in out
    assert "several tool calls or large intermediate results" in out
    assert "stdio" in out


def _hook(tmp_path, event, session_id="s1"):
    payload = {"hook_event_name": event, "session_id": session_id}
    return handle_event(payload, None, tmp_path / "state")


def test_session_start_emits_context(tmp_path):
    out = _hook(tmp_path, "SessionStart")

    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "# mcp-manager" in out["hookSpecificOutput"]["additionalContext"]


def test_first_prompt_after_session_start_is_skipped(tmp_path):
    _hook(tmp_path, "SessionStart")

    assert _hook(tmp_path, "UserPromptSubmit") is None


def test_second_prompt_after_session_start_emits_context(tmp_path):
    _hook(tmp_path, "SessionStart")
    _hook(tmp_path, "UserPromptSubmit")

    out = _hook(tmp_path, "UserPromptSubmit")

    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "# mcp-manager" in out["hookSpecificOutput"]["additionalContext"]


def test_skip_is_scoped_to_session(tmp_path):
    _hook(tmp_path, "SessionStart", session_id="a")

    assert _hook(tmp_path, "UserPromptSubmit", session_id="b") is not None
    assert _hook(tmp_path, "UserPromptSubmit", session_id="a") is None


def test_prompt_without_session_start_emits_context(tmp_path):
    assert _hook(tmp_path, "UserPromptSubmit") is not None


def test_missing_session_id_always_emits(tmp_path):
    state = tmp_path / "state"
    handle_event({"hook_event_name": "SessionStart"}, None, state)

    out = handle_event({"hook_event_name": "UserPromptSubmit"}, None, state)

    assert out is not None


def test_session_id_cannot_escape_state_dir(tmp_path):
    _hook(tmp_path, "SessionStart", session_id="../evil")

    assert not (tmp_path / "evil").exists()
    assert _hook(tmp_path, "UserPromptSubmit", session_id="../evil") is None


def test_other_event_does_not_consume_skip(tmp_path):
    _hook(tmp_path, "SessionStart")
    _hook(tmp_path, "Stop")

    assert _hook(tmp_path, "UserPromptSubmit") is None
