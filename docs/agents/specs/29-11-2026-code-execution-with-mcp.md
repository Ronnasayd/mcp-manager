# Proposal – Code Execution with MCP in mcp-manager

> **Date:** 2026-11-29
> **Status:** Proposed (not implemented). The binding requirements are in
> `.specs/features/code-execution/spec.md`; where this document and the spec differ, the spec wins.
> **Source:** [Code execution with MCP: Building more efficient agents](https://www.anthropic.com/research/code-execution-with-mcp) (Anthropic, 2025-11-04)

## 1. Problem Summary

mcp-manager already solves the first problem that the article describes: tool definitions
do not load upfront. Agents use `search_tools` and `get_tool_schema` to load them on demand.

The second problem is still open. Every intermediate result goes through the model context.
The article states it like this:

> "Every intermediate result must pass through the model. In this example, the full call
> transcript flows through twice."

Example: an agent that must count the open bug issues of a repository calls
`call_tool("github", "list_issues", ...)`. The full issue list (every title, body and label)
goes into the context, and only then does the agent filter it.

**Goal:** add a code execution tool. The agent sends Python code. The code calls backend tools
through generated wrappers, and the agent receives only what the code prints.

**Out of scope:** state that persists between runs (a workspace directory) and reusable agent
functions (a skills directory). The article describes both. This proposal does not include them.
Each run is stateless.

## 2. What the Article Proposes

| #   | Idea                                                  | Quote                                                                                                  |
| --- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| Q1  | Expose servers as a code API                          | "present MCP servers as code APIs rather than direct tool calls"                                       |
| Q2  | One file per tool, discovered from the filesystem     | "generate a file tree of all available tools from connected MCP servers"                               |
| Q3  | Measured saving (article's number, not measured here) | "This reduces the token usage from 150,000 tokens to 2,000 tokens"                                     |
| Q4  | Detail levels in search                               | "Including a detail level parameter in the `search_tools` tool …"                                      |
| Q5  | Results stay in the execution environment             | "the agent only sees what you explicitly log or return"                                                |
| Q6  | Cost of the approach                                  | "requires a secure execution environment with appropriate sandboxing, resource limits, and monitoring" |

## 3. Current State of the Code

| Capability                                                                          | Where                                                                          | Reused by this proposal                     |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ | ------------------------------------------- |
| Tool catalog (schemas of all backends)                                              | `catalog.json`, `src/catalog/schema.py:112` (`Catalog`), `find_tool` at `:126` | Source for the wrapper generation           |
| Argument validation and result conversion                                           | `src/tools/call_tool.py:114` (`call_tool`)                                     | Every call from the sandbox goes through it |
| Backend routing (stdio and HTTP)                                                    | `src/backends/connection_manager.py:330` (`ConnectionManager.call_tool`)       | Unchanged                                   |
| On-demand search                                                                    | `src/tools/search_tools.py:54` (`search_tools`)                                | Gets a `detail` parameter                   |
| Server instructions sent to the agent                                               | `src/proxy/server.py:73`                                                       | Updated to describe `execute_code`          |
| CLI arguments (`--config`, `--catalog`, `--transport`, `--port`, `--build-catalog`) | `src/proxy/server.py:176-204`                                                  | Gets `--sandbox` and `--exec-deny`          |

## 4. Deployment Context

The current client configuration starts mcp-manager with `uvx` from the Git repository, over
stdio:

```json
"aipp:mcp-manager": {
  "command": "uvx",
  "args": [
    "--from", "git+https://github.com/Ronnasayd/mcp-manager.git",
    "mcp-manager",
    "--config", "${MCP_MANAGER_BACKEND}",
    "--catalog", "${MCP_MANAGER_CATALOG}",
    "--transport", "stdio"
  ],
  "type": "stdio",
  "alwaysLoad": true
}
```

Consequences for this proposal:

- `uvx` only downloads the code. The `mcp-manager` process runs on the user's machine, so
  `execute_code` also runs on the user's machine.
- `uvx` installs the package into a cache environment that uv can delete or recreate. Generated
  files must not go into the package directory (see 5.3).
- `bwrap` is a system binary. `uvx` cannot install it (see 5.5).
- The Git URL has no ref, so `uvx` uses the cached or latest `master`. For a tool that runs code,
  a fixed tag is safer (see 6).

## 5. Proposed Architecture

```
Agent ──tools/call execute_code(code)──► mcp-manager (parent process)
                                           │ spawn (bwrap)
                                           ▼
                                  sandboxed Python subprocess
                                    from servers import github as gh
                                    gh.list_issues(...) ──► call_mcp_tool()
                                           │ JSON lines over a Unix socket
                                           ▼
                                  parent: call_tool() → ConnectionManager → backend
                                  ◄── only stdout/stderr (truncated) returns to the agent
```

### 5.1 New tool `execute_code`

Input:

| Field       | Type    | Default  | Meaning                                                                                                                                             |
| ----------- | ------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `code`      | string  | required | Python source to run                                                                                                                                |
| `timeout_s` | integer | 60       | Wall-clock limit in seconds, at most 300 (larger values run with 300; values below 1 are an error). The parent kills the process group at the limit |

Output: a `CallToolResult` with one text block that contains stdout, then a `--- stderr ---` line
and stderr when stderr is not empty. The parent keeps at most 20,000 characters (the last 4,000
characters of stderr are kept first) and adds `[output truncated: <N> characters omitted]`. If the
code raises an exception, exits with a non-zero code or the timeout occurs, the result has
`isError: true`; a timeout adds `Execution timed out after <N> s` before the output.

The tool is registered by default. Every server in `--config` is callable from code unless it is
in the `--exec-deny` denylist (see 6).

`execute_code` is a new contract. It does not change ADR-001
(`docs/adr/ADR-001-call-tool-faithful-passthrough.md`): `call_tool` continues to return the
backend `CallToolResult` unchanged.

### 5.2 Bridge between the sandbox and the parent

- The subprocess does not open backend connections. Each call opens one connection to a Unix
  socket in the run directory, sends one JSON line (`{"server", "tool", "arguments"}`) and blocks
  until the one-line response (`{"result": ...}` or `{"error": ...}`) arrives.
- A request line can be up to 16 MiB. A line that is longer, is not valid JSON, or lacks a field
  gets `{"error": "Invalid bridge request: ..."}`.
- The parent rejects requests for servers that are in `--exec-deny`.
- The parent sends each accepted request to the existing `call_tool` function. Validation,
  catalog lookup, connection reuse and idle cleanup stay in one place.
- Reason: one owner for the backend connections. A separate process (for example a CLI that the
  agent runs with Bash) would have to start the stdio backends again on each run.

### 5.3 Generated wrappers

At startup, mcp-manager reads the file given by `--catalog` and writes one function per tool to a
cache directory:

```
<cache>/mcp-manager/generated/<key>/servers/<server>/<tool>.py
```

`<cache>` is `$XDG_CACHE_HOME`, or `~/.cache` when it is not set. `<key>` is the sha256 of the
catalog file bytes, the sorted denylist and the codegen version. The generator writes into a
temporary sibling directory and renames it into place; an existing key directory is reused
without writes. Old key directories are not deleted.

```python
# servers/github/list_issues.py
from typing import Any

from mcp_bridge import call_mcp_tool as _call_mcp_tool


def list_issues(*, owner: str, repo: str, state: str | None = None) -> Any:
    'List issues in a GitHub repository.'
    _pairs = (('owner', owner), ('repo', repo), ('state', state),)
    return _call_mcp_tool(
        'github',
        'list_issues',
        {_key: _value for _key, _value in _pairs if _value is not None},
    )
```

Parameters are keyword-only. Arguments that are `None` are not sent, so an optional property the
caller leaves out does not reach the backend as `null`. `servers/<server>/__init__.py` re-exports
each function, so `from servers import github` and `github.list_issues(...)` work.

- Generation at startup, not in `catalog-builder`: the wrappers always match the loaded catalog,
  no extra build step is necessary, and nothing is written into the `uvx` cache environment. If the
  catalog changes, the hash changes and mcp-manager generates the wrappers again.
- Function parameters come from `inputSchema`. The docstring comes from the tool description.
- Server, tool and property names that are not valid Python identifiers (for example
  `similarity-mcp`) get `_` in place of invalid characters, a `_` before a leading digit and a `_`
  after a Python keyword (`class` becomes `class_`). The wrapper keeps the original name in the
  call. Names that convert to the same identifier get `_2`, `_3`, ... and a WARNING in the log.
  Local names in the wrapper start with `_`, so a property such as `arguments` does not shadow
  them.
- Return value (ADR-002, converted in `mcp_bridge`): `structuredContent` if the backend sends it.
  Otherwise the first text block parsed as JSON. Otherwise the text blocks joined with `\n`.
  Otherwise (for example images only) the list of content blocks. `call_mcp_tool(..., raw=True)`
  returns the `CallToolResult` dict unchanged. A backend `isError` raises `McpToolError`.
- The wrappers and `mcp_bridge` use only the Python standard library.
- Python, not TypeScript: the project is Python, the generator lives in the same package, and
  no new runtime is necessary.

### 5.4 `detail` parameter in `search_tools`

Values: `"name"`, `"summary"`, `"full"` (Q4). `"full"` includes the input schema and the wrapper
signature, so the agent does not need a separate `get_tool_schema` call. The default keeps the
current output, so current clients do not break.

### 5.5 Sandbox (Q6)

Why the sandbox is necessary:

- **Client permissions are bypassed.** The client asks for approval of each Bash command, but an
  MCP tool is usually approved once. After that, any code sent to `execute_code` runs without
  review.
- **Prompt injection.** Backends return untrusted external content (web pages, issues, e-mails).
  That content can make the model write code that reads local files (for example `~/.ssh`) and
  sends them over the network.
- **Errors without bad intent.** Infinite loops, unbounded memory use, file deletion in a wrong
  path.

An in-process Python sandbox is not a security boundary. This proposal uses OS-level isolation
with `bubblewrap` (`bwrap`):

- No network access. The bridge socket is the only channel out.
- Read-only root filesystem. `$HOME` is replaced by an empty read-only `tmpfs`; only the
  interpreter's base prefix, `src/sandbox` and the generated wrappers are bound into it read-only.
  `/run` (and `$XDG_RUNTIME_DIR`) are empty, so host Unix sockets (D-Bus, Docker) are not
  reachable.
- A per-run directory (`mcp-exec-*`, created on the host and bound at `/tmp`) is the only
  writable path. It is deleted when the run ends. Nothing persists between runs.
- The environment holds only `PATH=/usr/bin:/bin`, `HOME` and `LANG=C.UTF-8`, so backend tokens
  in the server environment do not reach the code.
- `RLIMIT_AS` of 1 GiB (set by `runner.py`), a wall-clock timeout, and a kill of the process
  group.
- The interpreter is `realpath(sys.executable)` started with `-I`. Inside `bwrap` the venv
  `site-packages` is not available, so code can use only the standard library, `mcp_bridge` and
  the generated wrappers.
- At startup a self-test runs the full `bwrap` command with `true`. If it fails, its stderr is
  logged and the fallback below is used.

If `--sandbox bwrap` is active and `bwrap` is not installed, the self-test fails, or the OS is not
Linux,
`execute_code` falls back to an unisolated subprocess (timeout, memory limit and minimal
environment only), at the user's own risk. The server logs
`bwrap not available: execute_code runs WITHOUT isolation` at startup and prefixes each result
with `WARNING: executed without sandbox isolation`. `--sandbox none` gives the same per-result
prefix. In both cases the `execute_code` tool description starts with a warning that the code has
full filesystem and network access. Isolation backends other than `bwrap` are out of
scope.

What the sandbox does not protect: the bridge can reach backends that run code or commands
outside the sandbox (`ssh-mcp`, `blender`, `rea`, `krita`). Only the `--exec-deny` denylist
limits this. All servers are enabled by default, so these backends are reachable from code until
the user adds them to the denylist.

| Scenario                                                                             | Recommended protection                               |
| ------------------------------------------------------------------------------------ | ---------------------------------------------------- |
| The client asks for approval of each `execute_code` call and the user reads the code | Subprocess, timeout and rlimits. `bwrap` is optional |
| `execute_code` is approved permanently, or the client runs in bypass mode            | `bwrap` and the denylist                             |
| Several users, or a remote server                                                    | Container or VM                                      |

### 5.6 Sensitive data tokenization (out of scope)

The article describes a bridge that replaces sensitive values in results with tokens
(`[EMAIL_1]`) and restores them in outgoing arguments ("Privacy-preserving operations"). Detection
is unreliable and has false positives. This feature does not include it.

## 6. Configuration

New CLI arguments, added next to the current ones in `main()` of `src/proxy/server.py`:

| Argument      | Environment variable  | Default                     | Purpose                                                   |
| ------------- | --------------------- | --------------------------- | --------------------------------------------------------- |
| `--sandbox`   | `MCP_PROXY_SANDBOX`   | `bwrap`                     | `bwrap` or `none` (`none` only for development)           |
| `--exec-deny` | `MCP_PROXY_EXEC_DENY` | empty (all servers enabled) | Comma-separated denylist of servers that code cannot call |

Client configuration with the new arguments:

```json
"aipp:mcp-manager": {
  "command": "uvx",
  "args": [
    "--from", "git+https://github.com/Ronnasayd/mcp-manager.git@v0.2.0",
    "mcp-manager",
    "--config", "${MCP_MANAGER_BACKEND}",
    "--catalog", "${MCP_MANAGER_CATALOG}",
    "--transport", "stdio",
    "--sandbox", "bwrap",
    "--exec-deny", "ssh-mcp,blender"
  ],
  "type": "stdio",
  "alwaysLoad": true
}
```

- The new arguments are optional. Without them, `execute_code` is registered and every server
  is callable from code. The current tools (`search_tools`, `get_tool_schema`, `call_tool`,
  `list_servers`, `get_tools_by_server`) do not change.
- To disable servers gradually, add their names to `--exec-deny`. The denylist applies in two
  places: mcp-manager does not generate wrappers for denied servers (the agent does not see them),
  and the bridge rejects calls to them (protection against code that calls `call_mcp_tool`
  directly). The names must match the server ids in `--config`; an unknown name is logged as a
  warning at startup.
- `@v0.2.0` is an example tag. A fixed ref prevents unexpected behavior changes.
- The example denylist disables `ssh-mcp` and `blender`, because they run code or commands
  outside the sandbox. `rea` and `krita` have the same property and are candidates for the next
  step.

### 6.1 Remote transport (`--transport sse`)

With `--transport sse`, mcp-manager can run on another machine and
be exposed on the network. `execute_code` is **not registered** in this mode. The other tools work
as before.

## 7. Client Flow

1. The agent finds functions: `search_tools("github issues", detail="full")` returns the wrapper
   signature. With stdio transport, the agent can also read the generated directory with its own
   file tools. The server instructions give the path.
2. The agent calls the tool:

   ```json
   {
     "name": "execute_code",
     "arguments": {
       "code": "from servers import github as gh\nissues = gh.list_issues(owner='o', repo='r', state='open')\nbugs = [i for i in issues if 'bug' in [l['name'] for l in i['labels']]]\nprint(len(bugs))\nfor b in bugs[:5]:\n    print(b['number'], b['title'])",
       "timeout_s": 60
     }
   }
   ```

3. mcp-manager runs the code in the sandbox. Each wrapper call goes through the bridge to
   `call_tool`. The full issue list stays in the sandbox.
4. The agent receives only stdout:

   ```json
   {
     "content": [
       { "type": "text", "text": "3\n42 Crash on reconnect\n57 ...\n61 ..." }
     ],
     "isError": false
   }
   ```

5. On error, the agent reads the traceback, corrects the code and calls the tool again.

The server instructions (`EXECUTE_CODE_INSTRUCTIONS` in `src/proxy/server.py`) tell the agent
when to use `execute_code`: tasks with several tool calls or large intermediate results. They
also give the generated wrapper directory. Without this instruction, the model
will probably continue to use `call_tool`.

## 8. Delivery Plan (Vertical Slices)

Each slice is tested end to end before the next one starts.

| #   | Slice                                                                                                                        | Acceptance evidence                                                                                                                                                                                                                                                                  |
| --- | ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | `execute_code` with a generic `call_mcp_tool(server, tool, args)`, subprocess, timeout, stdout limit, `--exec-deny` denylist | Integration test with `tests/fixtures/mock_servers.py`: code calls a mock tool, prints a filtered value, the result contains only that value; without `--exec-deny` every server is callable; a server in `--exec-deny` is rejected; an unknown name in `--exec-deny` logs a warning |
| 2   | Typed wrappers generated at startup in the cache directory                                                                   | Unit test of the generator (name conversion, parameters, docstring, hash-based directory, no wrappers for denied servers); integration test that imports a wrapper in the sandbox                                                                                                    |
| 3   | `detail` parameter in `search_tools`                                                                                         | Tests in `tests/unit/test_search_tools.py` for each level and for the default                                                                                                                                                                                                        |
| 4   | `bwrap` isolation and resource limits                                                                                        | Negative tests: network blocked, write outside the temporary directory blocked, temporary directory deleted after the run, timeout kills the process, missing `bwrap` falls back with a warning                                                                                      |

Slice 4 must be complete before real use. Before slice 4, `execute_code` is arbitrary code
execution with the user's privileges.

## 9. Risks and Open Questions

| Risk / question                                                                      | Impact  | Mitigation / status                                                                                        |
| ------------------------------------------------------------------------------------ | ------- | ---------------------------------------------------------------------------------------------------------- |
| Security: code runs with user privileges                                             | High    | Slice 4 before real use; denylist                                                                          |
| All servers enabled by default, including backends that run code outside the sandbox | High    | The user adds them to `--exec-deny`; the startup log lists every server that is callable from code         |
| Overlap with the client's own Bash tool                                              | Medium  | The benefit exists only when backend results stay out of the context, which needs the bridge in the server |
| Backends without `structuredContent`                                                 | Medium  | JSON-parse fallback; the agent handles text                                                                |
| `bwrap` is Linux-only                                                                | Medium  | Decided: other platforms fall back to an unisolated subprocess with a warning                              |
| `uvx` cache path differs between machines                                            | Low     | Resolved: the mount path is `realpath(sys.base_prefix)` at runtime                                         |
| Concurrent `execute_code` runs share backend connections                             | Low     | Open question: per-run request limit                                                                       |
| Real token saving in this project                                                    | Unknown | Q3 is the article's number. Measure: same multi-step task with `call_tool` and with `execute_code`         |

## 10. Files Affected

| File                                                                                                                                         | Status   | Purpose                                                                                                                                           |
| -------------------------------------------------------------------------------------------------------------------------------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/sandbox/__init__.py`                                                                                                                    | NEW      | Package marker                                                                                                                                    |
| `src/sandbox/mcp_bridge.py`                                                                                                                  | NEW      | Standard-library client module imported in the sandbox (`call_mcp_tool`, `McpToolError`)                                                          |
| `src/sandbox/runner.py`                                                                                                                      | NEW      | Entry script in the sandbox: memory limit, import path, runs the code                                                                             |
| `src/sandbox/bridge.py`                                                                                                                      | NEW      | Unix socket server in the parent; denylist check; routes requests to `call_tool`                                                                  |
| `src/sandbox/runner_process.py`                                                                                                              | NEW      | `SandboxConfig`, `bwrap` command line and self-test, subprocess with timeout and output budget                                                    |
| `src/tools/execute_code.py`                                                                                                                  | NEW      | Tool entry point: timeout bounds and result formatting                                                                                            |
| `src/catalog/codegen.py`                                                                                                                     | NEW      | Wrapper generation from the catalog into the cache directory                                                                                      |
| `src/tools/search_tools.py`                                                                                                                  | MODIFIED | `detail` parameter                                                                                                                                |
| `src/proxy/server.py`                                                                                                                        | MODIFIED | `--sandbox` and `--exec-deny`; wrapper generation at startup; registration of `execute_code`; updated instructions and `search_tools` description |
| `src/hooks/mcp_manager_context.py`                                                                                                           | MODIFIED | Session hook text lists the six tools and when to use `execute_code`                                                                              |
| `tests/unit/test_mcp_bridge.py`, `tests/unit/test_bridge.py`, `tests/unit/test_execute_code.py`, `tests/unit/test_codegen.py`                | NEW      | Unit tests for the client, bridge, tool entry and generator                                                                                       |
| `tests/integration/test_runner_process.py`, `tests/integration/test_bwrap_isolation.py`, `tests/integration/test_execute_code_mcp_client.py` | NEW      | Subprocess, isolation and MCP client tests                                                                                                        |
| `tests/unit/test_search_tools.py`, `tests/integration/test_call_tool_mcp_client.py`, `tests/unit/test_mcp_manager_context.py`                | MODIFIED | `detail` levels, `search_tools` description, hook text                                                                                            |
| `docs/adr/ADR-002-sandbox-result-conversion.md`                                                                                              | NEW      | Result conversion in `mcp_bridge`                                                                                                                 |
| `README.md`                                                                                                                                  | MODIFIED | Documents `execute_code`, the new arguments and the `bwrap` requirement                                                                           |
