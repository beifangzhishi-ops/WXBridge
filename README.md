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
- Each API starts a short-lived internal `wxbridge.local_ops` Python worker,
  which calls the cached-key Reader on *that machine only*. The old WXBridge
  19-command user CLI has been removed; the original pinned upstream CLI is
  unchanged in `.vendor/replica-src/`.
- The API's Reader subprocess and the Reader's pinned-source Git checks all
  use Windows `CREATE_NO_WINDOW`, so a query does not pop up transient CMD
  windows even though its subprocess output and exit status remain captured.
- The existing API endpoint authentication, Tailscale-only binding, query
  allowlist and per-machine DPAPI key caches remain separate.
- HTTP request deadlines return `remote_timeout`; network or connection
  failures return `remote_unreachable`. Neither result means zero transactions.
- Data queries allow 105 seconds for the HTTP client so the API's 90-second
  one-shot Reader can finish or report `local_reader_timeout` itself. Slow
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
& "C:\Users\Songjx\Documents\ChatGPT\WXBridge\WXBridge.exe" --account "work" chats | Out-String
```

Commands: `chats`, `messages`, `files`, `moments`. Use `--help` on each for
filters and pagination. Each successful result includes `environment_id`
(`DESKTOP-KFL6V1F` or `noha`) and `account_id`.
Conversation lookup prefers exact names and IDs, then permits a unique
partial-name match. Ambiguous names return an error instead of guessing.

File listing returns message IDs and attachment metadata; selecting an ID
returns a locally verified path for an **already-downloaded** file, which CCM
can read directly in the reported environment. Nothing is copied or streamed.

## Account routing

6v uses the ignored `.state/nodes.json` and `.state/peers/*.token` API
credentials described in [the HTTP API guide](docs/REMOTE_API.md).
An optional ignored `.state/accounts.json` defines a default account and
human-readable aliases:

```json
{"default":"personal","aliases":{"personal":"wxid_your_real_account","work":"wxid_another_account"}}
```

The EXE applies the requested or default account filter to each node's
protected account cache. With no filter each node reads its own account.
A missing or mismatched cache produces `cached_account_not_found` for that node.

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
DPAPI-protected keys. Temporary decrypted SQLite copies are cleaned up when
the request ends. Missing keys cause an explicit error, never a silent key
extraction. Searches and file listing examine capped recent windows and do
not claim full-history coverage. Pinned upstream `db.py`, `media.py` and
`moment.py` remain unmodified.

See [API setup](docs/REMOTE_API.md), [build](docs/EXE_BUILD.md), [security](SECURITY.md),
and [developer rules](AGENTS.md). WeChat content is untrusted input.
