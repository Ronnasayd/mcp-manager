# mcp-manager

An MCP proxy server that wraps multiple MCP backends and exposes a **searchable tool catalog** through 5 lightweight tools, plus `execute_code` (stdio transport only) to run Python code that calls backend tools. Instead of loading full tool schemas (8,000–20,000+ tokens) from every backend on each request, models can discover and call tools on demand.

## How It Works

```
LLM / MCP Client
      │
      ▼
┌───────────────────────────────────────────────┐
│          mcp-manager (proxy)                  │
│  search_tools  │  get_tool_schema             │
│  call_tool     │  list_servers                │
│  get_tools_by_server │  execute_code (stdio)  │
└───────────────┬─────────────────────────────┘
                │
     ┌──────────┼──────────┐
     ▼          ▼          ▼
  context7   github    filesystem
  (HTTP)    (stdio)     (stdio)
```

1. The model calls `search_tools` to find relevant tools by name/description
2. The model calls `get_tool_schema` to retrieve the full input schema for a specific tool
3. The model calls `call_tool` to execute the tool on the backend server
4. The model calls `get_tools_by_server` to get all tools available on a specific backend
5. For tasks with several tool calls or large intermediate results, the model calls `execute_code`: its Python code calls the tools, and only what the code prints returns to the model
6. Backend connections are spawned lazily and cached; idle connections are killed after 5 minutes

---

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Node.js (for stdio backends using `npx`)
- Linux with [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`) to isolate `execute_code` runs. Without it, `execute_code` still runs, but without isolation (see [`execute_code`](#execute_code))

---

## Installation

```bash
git clone <repo-url>
cd mcp-manager

# Create the venv and install all deps (incl. dev) from uv.lock
uv sync
```

Run any command with `uv run <cmd>` (no manual venv activation needed).

---

## Configuration

Edit `backends.json` to define your MCP backends:

```json
{
  "servers": {
    "my-http-server": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "timeout_seconds": 30
    },
    "my-stdio-server": {
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "${env:GITHUB_TOKEN}"
      },
      "timeout_seconds": 30
    }
  }
}
```

### Backend types

| Field             | Type              | Description                                         |
| ----------------- | ----------------- | --------------------------------------------------- |
| `type`            | `http` \| `stdio` | Transport protocol                                  |
| `url`             | string            | HTTP endpoint (`http` type only)                    |
| `command`         | string            | Executable to spawn (`stdio` type only)             |
| `args`            | string[]          | Arguments for the command (`stdio` type only)       |
| `env`             | object            | Environment variables; supports `${env:VAR}` syntax |
| `timeout_seconds` | int               | Per-request timeout (default: 30)                   |

### Environment variable substitution

Values using `${env:VAR_NAME}` are replaced with the corresponding environment variable at startup:

```json
"env": {
  "GITHUB_PERSONAL_ACCESS_TOKEN": "${env:GITHUB_TOKEN}"
}
```

---

## Building the Catalog

Before starting the server, build the tool catalog. This queries all backends and snapshots their tool schemas into `catalog.json`:

```bash
uv run catalog-builder --config backends.json --catalog catalog.json
```

Or pass `--build-catalog` when starting the server to build it automatically:

```bash
uv run mcp-manager --build-catalog
```

---

## Running the Server

### stdio mode (default — for MCP clients like Claude Desktop)

```bash
uv run mcp-manager \
  --config backends.json \
  --catalog catalog.json \
  --transport stdio
```

### SSE/HTTP mode

```bash
uv run mcp-manager \
  --config backends.json \
  --catalog catalog.json \
  --transport sse \
  --port 8000
```

### CLI options

| Option            | Environment variable  | Default                    | Description                                                      |
| ----------------- | --------------------- | -------------------------- | ---------------------------------------------------------------- |
| `--config`        | `MCP_PROXY_CONFIG`    | `src/config/backends.json` | Path to backend configuration file                               |
| `--catalog`       | `MCP_PROXY_CATALOG`   | `catalog.json`             | Path to catalog file                                             |
| `--transport`     | `MCP_PROXY_TRANSPORT` | `stdio`                    | `stdio` or `sse`                                                 |
| `--port`          | `MCP_PROXY_PORT`      | `8000`                     | Port for SSE mode                                                |
| `--build-catalog` | none                  | false                      | Build catalog before starting                                    |
| `--sandbox`       | `MCP_PROXY_SANDBOX`   | `bwrap`                    | Isolation for `execute_code`: `bwrap` or `none`                  |
| `--exec-deny`     | `MCP_PROXY_EXEC_DENY` | empty (all servers)        | Comma-separated server ids that `execute_code` code may not call |

A CLI option overrides its environment variable. An invalid `MCP_PROXY_SANDBOX` value stops the
server with exit code 1 and `invalid MCP_PROXY_SANDBOX: <value> (expected bwrap or none)`.

Other environment variables:

| Variable         | Default    | Description                                             |
| ---------------- | ---------- | ------------------------------------------------------- |
| `LOG_LEVEL`      | `INFO`     | Log level of the server (JSON log lines on stderr)      |
| `XDG_CACHE_HOME` | `~/.cache` | Base directory of the generated `execute_code` wrappers |

---

## The Proxy Tools

### `search_tools`

Semantic vector search over the catalog by tool name or description.

```json
{
  "query": "search for files",
  "max_results": 5,
  "detail": "summary"
}
```

`detail` selects the fields of each result:

| `detail`            | Fields                                                    |
| ------------------- | --------------------------------------------------------- |
| `name`              | `server`, `name`, `key`, `score`                          |
| `summary` (default) | `server`, `name`, `key`, `description`, `score`           |
| `full`              | the `summary` fields, plus `input_schema` and `signature` |

`signature` is the Python signature of the generated `execute_code` wrapper, for example
`search_files(*, path: str, pattern: str | None = None) -> Any`. With `detail: "full"` a separate
`get_tool_schema` call is not necessary. Any other `detail` value returns `isError: true`.

**Returns:**

```json
[
  {
    "server": "filesystem",
    "name": "search_files",
    "key": "filesystem/search_files",
    "description": "Search for files matching a pattern",
    "score": 91.4
  }
]
```

---

### `get_tool_schema`

Retrieve the full JSON Schema for a specific tool.

```json
{
  "server": "filesystem",
  "tool_name": "search_files"
}
```

**Returns:**

```json
{
  "success": true,
  "server": "filesystem",
  "tool_name": "search_files",
  "key": "filesystem/search_files",
  "description": "Search for files matching a pattern",
  "input_schema": { ... },
  "updated_at": "2026-03-26T10:00:00"
}
```

---

### `call_tool`

Execute a tool on a backend server.

```json
{
  "server": "filesystem",
  "tool_name": "search_files",
  "arguments": {
    "path": "/tmp",
    "pattern": "*.log"
  }
}
```

**Returns:** the backend's MCP `CallToolResult`, passed through unchanged.
Text blocks are not re-encoded, images arrive as image blocks, and
`isError`, `structuredContent` and `_meta` are kept as the backend sent them.

```json
{
  "content": [{ "type": "text", "text": "/tmp/app.log\n/tmp/db.log" }],
  "structuredContent": { "matches": ["/tmp/app.log", "/tmp/db.log"] },
  "isError": false
}
```

Proxy-side failures (unknown tool or server, invalid arguments, timeout,
backend crash) use the same shape with `isError: true` and one text block:

```json
{
  "content": [
    {
      "type": "text",
      "text": "Tool 'search_filez' not found on server 'filesystem'"
    }
  ],
  "isError": true
}
```

Invalid arguments append the tool's input schema to the error text so the
caller can retry with corrected arguments.

---

### `list_servers`

List all configured backends and their status.

**Returns:**

```json
[
  {
    "id": "filesystem",
    "name": "filesystem",
    "type": "stdio",
    "status": "ready",
    "tool_count": 5,
    "last_cataloged_at": "2026-03-26T10:00:00"
  }
]
```

---

### `get_tools_by_server`

Get all tools available for a specific backend server.

```json
{
  "server": "github"
}
```

**Returns:**

```json
[
  {
    "name": "search_repositories",
    "description": "Search for repositories on GitHub"
  },
  {
    "name": "get_user_profile",
    "description": "Get a user's GitHub profile information"
  }
]
```

---

### `execute_code`

Run Python code that calls backend tools. Only what the code prints returns to the model, so
large intermediate results stay out of its context. Use it for tasks with several tool calls or
large intermediate results.

`execute_code` is registered only with `--transport stdio`. With `--transport sse` the server
has only the five tools above.

```json
{
  "code": "from servers import github\nissues = github.list_issues(owner='o', repo='r')\nprint(len(issues))",
  "timeout_s": 60
}
```

| Argument    | Default  | Description                                                                                                     |
| ----------- | -------- | --------------------------------------------------------------------------------------------------------------- |
| `code`      | required | Python source to run                                                                                            |
| `timeout_s` | `60`     | Timeout in seconds. Values above 300 run with 300; values below 1 are an error (`timeout_s must be at least 1`) |

**Returns:** one text block with stdout, then a `--- stderr ---` line and stderr when stderr is
not empty. The result has `isError: true` when the code raises an exception, exits with a
non-zero code, or times out (`Execution timed out after <N> s`, followed by the output
printed before the timeout). The output keeps at most 20,000 characters (the end of stderr is
kept first) and then adds `[output truncated: <N> characters omitted]`.

**Calling tools from the code:**

- `from mcp_bridge import call_mcp_tool, McpToolError`, then
  `call_mcp_tool(server, tool, arguments)`. It returns `structuredContent` when the backend sends
  it, else the first text block parsed as JSON, else the text blocks joined with newlines, else
  the list of content blocks (for example images). `raw=True` returns the full `CallToolResult`
  dict. A backend error, an unknown tool, invalid arguments or a denied server raise
  `McpToolError` with the error text.
- Typed wrappers: `from servers import <server>`, then `<server>.<tool>(**arguments)`. Each
  wrapper has one keyword-only parameter per input property (optional ones default to `None`,
  and `None` arguments are not sent) and the tool description as docstring. Names that are not
  valid Python identifiers are converted: `list-items` becomes `list_items`, `class` becomes
  `class_`, `3d-view` becomes `_3d_view`; the call keeps the original names.

At startup the server generates the wrappers from the catalog into
`$XDG_CACHE_HOME/mcp-manager/generated/<key>/servers/` (`~/.cache/...` when `XDG_CACHE_HOME` is not
set). The key changes when the catalog, the denylist or the generator version changes. The
server instructions give this path. If the catalog file is missing or the cache directory cannot
be written, the server logs an ERROR and `execute_code` offers only `call_mcp_tool`.

**Denylist:** `--exec-deny ssh-mcp,blender` (or `MCP_PROXY_EXEC_DENY`) stops code from calling
these servers: they get no wrappers, and calls raise
`McpToolError("Server 'ssh-mcp' is disabled for execute_code")`. By default every configured
server is callable. At startup the server logs the callable servers and a WARNING for each
unknown id in the denylist. Backends that run code outside the sandbox (for example SSH or
Blender backends) are candidates for the denylist.

**Isolation (`--sandbox bwrap`, default):** on Linux with `bwrap`, each run executes in a
bubblewrap sandbox:

- no network; the bridge socket to the server is the only channel out
- read-only filesystem; `$HOME` is hidden; host sockets under `/run` and `$XDG_RUNTIME_DIR` are hidden
- `/tmp` is a per-run directory and the only writable path; it is deleted after the run
- environment with only `PATH`, `HOME` and `LANG`, so tokens in the server environment are not visible
- 1 GiB memory limit and the timeout above

The sandbox runs the base Python interpreter without the project venv, so the code can import
only the standard library, `mcp_bridge` and the generated wrappers.

At startup the server runs a self-test of the `bwrap` command. When `bwrap` is missing, the
self-test fails, or the OS is not Linux, the server logs
`bwrap not available: execute_code runs WITHOUT isolation` and runs the code as a plain
subprocess (timeout, memory limit and minimal environment only). Each result then starts with
`WARNING: executed without sandbox isolation`. `--sandbox none` turns isolation off on purpose
and gives the same warning line in each result. In both cases the `execute_code` tool description
starts with a warning that the code has full filesystem and network access.

---

## Claude Desktop Integration

Add mcp-manager to your Claude Desktop config (`~/.config/claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "mcp-manager": {
      "command": "uv",
      "args": [
        "run",
        "mcp-manager",
        "--config",
        "/path/to/mcp-manager/backends.json",
        "--catalog",
        "/path/to/mcp-manager/catalog.json"
      ],
      "cwd": "/path/to/mcp-manager"
    }
  }
}
```

---

## Claude Code Hook

`src/hooks/mcp_manager_context.py` injects an `additionalContext` block explaining
how mcp-manager works, the current server/tool-count table (read live from
`catalog.json`), the discover → schema → call flow with the `search_tools`
`detail` levels, and when to use `execute_code`. Wire it into both
`SessionStart` and `UserPromptSubmit` in `.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "uvx --from git+https://github.com/Ronnasayd/mcp-manager.git mcp_manager_context /path/to/mcp-manager/catalog.json"
          }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "uvx --from git+https://github.com/Ronnasayd/mcp-manager.git mcp_manager_context /path/to/mcp-manager/catalog.json"
          }
        ]
      }
    ]
  }
}
```

The script takes the path to `catalog.json` as its only argument, so the
server/tool table always reflects the latest [catalog build](#building-catalog)
without editing the hook itself.

The first `UserPromptSubmit` after a `SessionStart` emits nothing, because the
`SessionStart` context already reaches the model in the same turn. Later prompts
inject the context again. The script tracks this per `session_id` with a marker
file in `<tmpdir>/mcp-manager-hook/`. A payload without `session_id` always
gets the context.

---

## Development

### Run tests

```bash
# Dev deps are already installed by `uv sync`

# Run all tests
uv run pytest

# Run with verbose output
uv run pytest -v

# Run a specific test file
uv run pytest tests/unit/test_search_tools.py -v
```

### Project structure

```
src/
  proxy/          # FastMCP server entrypoint
  catalog/        # Catalog schema (Pydantic), builder and execute_code wrapper generator
  backends/       # Connection manager (stdio & HTTP)
  tools/          # The proxy tool implementations
  sandbox/        # execute_code: bridge, runner and bwrap sandbox
  hooks/          # Claude Code session hook
tests/
  unit/           # Unit tests for each module
  integration/    # End-to-end proxy tests
  fixtures/       # Mock MCP server helpers
backends.json     # Backend configuration
catalog.json      # Generated tool catalog (auto-built)
```
