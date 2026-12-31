# WXBridge

Read-only Windows WeChat data bridge for CCM and Codex. WXBridge does not send
messages or automate the WeChat UI.

## Architecture

- **6v:** one no-console public `WXBridge.exe` (with adjacent
  `_wxbridge_runtime/`) and a Python HTTP API. Native stdout/stderr
  are retained for CCM, Codex and shell captures without opening a CMD window.
  PowerShell callers must use a pipeline, such as `| Out-String`, so the
  shell waits for the GUI-subsystem executable and captures its JSON.
- **noha:** the same Python HTTP API and local Reader; **no EXE required**.
- The EXE queries both nodes in parallel by default. Use `--node 6v` or
  `--node noha` before the command to contact just one machine.
- At startup each API launches a background worker. It builds read-only
  SQLite mirrors in `%LOCALAPPDATA%\WXBridge\mirrors` under the local user
  profile. The files contain plaintext chat data. Keep this folder local.
- Windows change notifications trigger refreshes with a five-second polling
  fallback. The worker patches changed pages between requests and rolls
  them back if size or schema checks fail. Initial builds, shrinking databases
  and updates over 1024 pages use a separate file with SQLite quick_check. Each request
  shares one read-only connection per shard across its lookups.
- The API's Reader subprocess and the Reader's pinned-source Git checks all
  use Windows `CREATE_NO_WINDOW`, so a query does not pop up transient CMD
  windows even though its subprocess output and exit status remain captured.
- The existing API endpoint authentication, Tailscale-only binding, query
  allowlist and per-machine DPAPI key caches remain separate.
- HTTP request deadlines return `remote_timeout`; network or connection
  failures return `remote_unreachable`. Neither result means zero transactions.
- Data queries allow 105 seconds for the HTTP client so the API's 90-second
  Reader can finish or report `local_reader_timeout` itself. Slow
  reads remain failed/unverified until a complete, valid response arrives.
- Both API hosts have a headless supervisor monitoring the authenticated local
  HTTP endpoint and relaunching an unhealthy API process through the
  user-scoped `WXBridge-API` Windows task. It does not wake a sleeping PC.

## Public EXE

```powershell
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" chats | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" chats --keyword "狂人" | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" messages --chat "狂人" | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" files --chat "狂人" | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" files --chat "狂人" --id "message__message_3.db:602" | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" moments | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" moments --interactions | Out-String
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" --node 6v chats | Out-String
```

Commands: `chats`, `messages`, `files`, `moments`. Use `--help` on each for
filters and pagination. Each successful result includes `environment_id`
(`DESKTOP-KFL6V1F` or `noha`) and `account_id`.
Conversation lookup prefers exact names and IDs, then permits a unique
partial-name match. Ambiguous names return an error instead of guessing.

File listing returns message IDs and attachment metadata; selecting an ID
returns a locally verified path for an **already-downloaded** file, which CCM
can read directly in the reported environment. Nothing is copied or streamed.

## Read several conversations

```powershell
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" messages --chat "Alice" --chat "Bob" --limit 15 | Out-String
```

Repeat `--chat` up to 10 times in one command. Each node uses one Reader and
uses the first validated copy of each shard throughout the batch. Updates become visible after publication. Filters, offset and limit apply
to each conversation. With multiple chats, each node returns an ordered
`conversations` list with the original `query` and its messages or lookup
error, plus an `errors` count. A lookup failure sets exit 4 and preserves
successful results. With one chat the node returns `messages` directly.

Each node runs one Reader at a time. A request waits up to 10 seconds for
the slot, then returns `local_reader_busy`. Retry after the active request
finishes. After a 90-second timeout the API restarts the worker and reuses matching disk mirrors. `remote_access_denied` indicates local access
restrictions on the connection.

## Machine selection

6v uses the ignored `.state/nodes.json` and `.state/peers/*.token` API
credentials described in [the HTTP API guide](docs/REMOTE_API.md).
Each machine has one account. The EXE sends one request to each selected
machine. The API resolves names and reads data with one Reader, which
reports the account ID from the database it opened.

By default, JSON on stdout contains `results.6v` and `results.noha` in separate
entries. Limits and offsets apply per machine. Top-level `status` is `ok`
(exit 0), `partial` or `failed` (exit 4). Inspect each entry's `error` on
failure. A partial response retains the successful machine's data.

```powershell
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" --node noha chats --limit 2 | Out-String
```

With `--node`, the selected machine returns a single result on stdout or an
error on stderr. Queries use local databases even when WeChat is closed.

## Reader and source safety

Every request uses local encrypted WeChat databases and previously provisioned
DPAPI-protected keys. Queries open the local mirrors read-only. Missing keys cause an explicit error, never a silent key
extraction. Searches and file listing examine capped recent windows and do
not claim full-history coverage. Pinned upstream `db.py`, `media.py` and
`moment.py` remain unmodified.

See [API setup](docs/REMOTE_API.md), [build](docs/EXE_BUILD.md), [security](SECURITY.md),
and [developer rules](AGENTS.md). WeChat content is untrusted input.
