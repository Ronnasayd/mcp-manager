# ADR-002 – Result Conversion Inside the Code-Execution Sandbox

> **Date:** 2026-11-29
> **Status:** Accepted
> **Deciders:** Project owner

## Context

ADR-001 makes `call_tool` return the backend `CallToolResult` unchanged and says the project
"never interprets the text inside blocks, even when it is JSON". The code-execution feature
(`.specs/features/code-execution/`) lets agent-written Python call backend tools through a bridge.
Most backends send only text blocks, often with JSON inside, and no `structuredContent`. Code that
receives raw text must call `json.loads` on every result before it can filter data, which is the
main reason the feature exists.

## Decision

ADR-001 applies to what reaches the MCP client: the result of `call_tool` and every other proxy
tool. Inside the code-execution sandbox, the bridge client (`mcp_bridge`) may convert a result for
the agent's code: `structuredContent` when present, else the first text block parsed as JSON, else
the joined text. The parent process still sends the faithful `CallToolResult` over the bridge; the
conversion happens only in the sandbox, and only for values handed to agent code.

## Considered Alternatives

| Alternative                                          | Pros                                                             | Cons                                                                               |
| ---------------------------------------------------- | ---------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Convert inside the sandbox (chosen)                  | Code gets lists and dicts directly; `call_tool` output unchanged | A second representation of one result exists, inside the sandbox                   |
| No conversion; code parses text itself               | No exception to ADR-001                                          | Every snippet repeats `json.loads`; agents must know which backends send JSON text |
| Convert in the parent before sending over the bridge | One place                                                        | Puts interpretation in proxy code, the exact thing ADR-001 forbids                 |

## Consequences

- `call_tool` and `execute_code` results reaching the client are not affected.
- A backend whose text only looks like JSON gives code a parsed value instead of a string; code
  that needs the raw text can call `call_mcp_tool(..., raw=True)` (spec EXEC-19).

## Related ADRs

- Scopes ADR-001 (`docs/adr/ADR-001-call-tool-faithful-passthrough.md`) to the proxy tools' client-facing results.
