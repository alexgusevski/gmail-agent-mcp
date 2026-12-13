# Local Gmail setup for Claude Code and Codex

Use this checkout on macOS or Linux. The Gmail tools use POSIX file locks.
Run the commands from the repository root. Keep the OAuth client, tokens, mailbox
registry, send limits, logs and downloaded messages outside the repository.

## 1. Configure Google

1. Select or create a project in [Google Cloud](https://console.cloud.google.com/).
   Enable the [Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com).
2. In Google Auth Platform, configure Branding and Audience. For an external
   app in testing, add each Google account you plan to connect as a test user.
3. Under Clients, [create an OAuth client](https://developers.google.com/workspace/guides/create-credentials)
   of type **Web application**. Register the exact redirect URI
   `http://localhost:8000/oauth2callback`. Keep that port free during sign-in.
4. Download the client JSON. Save it as `~/.config/workspace-mcp/client_secret.json`.
   Use the same client for MCP and the command line.

## 2. Install and create a registry

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run:

```sh
uv sync --locked
uv run gmail-cli --help
uv run gmail-py -c 'print(callable(search))'
export GOOGLE_CLIENT_SECRET_PATH="$HOME/.config/workspace-mcp/client_secret.json"
chmod 600 "$GOOGLE_CLIENT_SECRET_PATH"
umask 077
mkdir -p "$HOME/.local/share/workspace-mcp"
cp -n docs/mailboxes.example.json "$HOME/.local/share/workspace-mcp/mailboxes.json"
```

Edit the private copy before connecting. Replace the example addresses with
primary Google account addresses. Remove unused entries, aliases and patterns.
For one account, the entire file can be:

```json
{"mailboxes":[{"address":"jane@example.com","purpose":"Support","default":true,"send_as":[]}]}
```

Search and query use every entry marked `default`. A missing registry selects
no accounts. Use `-a` in the CLI or `accounts` in MCP to select accounts explicitly.
Aliases belong in `send_as` on the owning account. They do not need separate logins.

## 3. Connect a local MCP client

Use one client during sign-in. The following configurations launch the installed
stdio server from this checkout. Run `pwd` to get the absolute checkout path.

For [Claude Code](https://code.claude.com/docs/en/mcp), run in the same shell:

```sh
claude mcp add --scope user --env GOOGLE_CLIENT_SECRET_PATH="$GOOGLE_CLIENT_SECRET_PATH" \
  --transport stdio gmail -- "$PWD/.venv/bin/workspace-mcp" --tools gmail
```

For [Codex](https://developers.openai.com/codex/mcp/), add the following to
`~/.codex/config.toml` and replace both paths with absolute paths:

```toml
[mcp_servers.gmail]
command = "/absolute/path/to/checkout/.venv/bin/workspace-mcp"
args = ["--tools", "gmail"]

[mcp_servers.gmail.env]
GOOGLE_CLIENT_SECRET_PATH = "/absolute/path/to/client_secret.json"
```

Restart the client. This configuration enables Gmail writes. To limit MCP to
reads, add `--read-only` to the server arguments before authorizing.

## 4. Authorize each account

Ask the client to call `start_google_auth` with `service_name="gmail"` and
`user_google_email` set to the primary address. Open the returned link, choose
that account and complete consent while the server is running. Repeat for
each account. To add another account later, add its registry entry and repeat
the sign-in. Verify each connection with a small search using its address:

```sh
uv run gmail-cli search -a jane@example.com 'in:inbox' -n 1
uv run gmail-cli mailboxes --details
```

Use `gmail-cli mailboxes --refresh` to cache verified aliases and DNS results.
Refresh also checks delivery signals for warmup accounts. Once DNS checks are
stored, cold sends require passing SPF, DKIM and DMARC. See [send caps](gmail-send-caps.md)
for the rolling limits. No domain is exempt by default.

## 5. CLI and SDK

Keep `GOOGLE_CLIENT_SECRET_PATH` exported in each shell. Use `uv run` in the
checkout or activate `.venv` and run the installed commands directly.

```sh
uv run gmail-cli search 'is:unread' --threads --json
uv run gmail-cli query --state our_turn --only humans --read-last-n 2
uv run gmail-py -c 'print(render(search("is:unread")))'
```

For a regular Python script, run `uv run python script.py`:

```python
from gmail.sdk import query, render

result = query("in:inbox", state="our_turn", read_last_n=2)
print(render(result))
```

`uv run gmail-py script.py` preloads the SDK functions. It executes Python
with your local permissions. Only run trusted scripts. The [tool reference](../skills/managing-google-workspace/references/gmail.md)
covers pagination, labeling, drafts and aliases.

## Private storage

Set overrides in both the shell and MCP environment. Use absolute paths.

| Variable | Default |
| --- | --- |
| `WORKSPACE_MCP_CREDENTIALS_DIR` | `~/.google_workspace_mcp/credentials` |
| `GMAIL_MAILBOXES_FILE` | `~/.local/share/workspace-mcp/mailboxes.json` |
| `GMAIL_SEND_CAPS_FILE` | `~/.local/share/workspace-mcp/caps.json` |
| `GMAIL_QUOTA_DIR` | `~/.local/share/workspace-mcp/quota-v2` |
| `WORKSPACE_ATTACHMENT_DIR` | `~/.workspace-mcp/attachments` |
| `ALLOWED_FILE_DIRS` | Managed attachment directory only. Separate additional permitted paths with `:` on Unix. |

To assign projects in bulk, keep a separate private plan such as
`{"projects":{"jane@example.com":"Support"},"warmup":["jane@example.com"],"start_date":"2027-01-04"}`.
Omit `warmup` and `start_date` for project changes alone. Preview with
`uv run python scripts/seed_registry.py --plan /path/to/plan.json --dry-run`.
Use `--apply` in place of `--dry-run` to back up and update the registry.
