# Gmail MCP for agents that run several inboxes

Your agent answers "did we reply?" from the thread itself. Fewer tool calls, fewer tokens, the right From address.

A Gmail-focused fork of [taylorwilsdon/google_workspace_mcp](https://github.com/taylorwilsdon/google_workspace_mcp) (MIT). Works with Claude Code, Codex or any MCP client, and from the command line.

## Why it exists

Our inbox agent once told a buyer we had not replied. We had. It searched the inbox and the sent folder separately and never read the thread.

If your agents work email, you know the rest of the list:

- Raw email dumps burn tokens.
- One question takes 10 to 30 tool calls.
- The agent replies from the wrong address.
- Notifications bury the people who wrote to you.
- Parallel agents hit Google's per-user rate limit.

This fork puts thread state on every row, which fixes that class of bug.

## What you get

- **Whose turn it is, on every row.** `WE replied last`, `THEY replied last` or `1 DRAFT pending`, plus message counts by us and by them. A reply sent from another of your mailboxes counts.
- **One call, whole answer.** `gmail_query` searches, groups into threads and reads the last N messages (unsent drafts included), across mailboxes. Filter with `state=our_turn|their_turn|draft_pending`.
- **The right From address.** Every thread says `reply from: <address>`: the address the person actually wrote to, checked against that mailbox's send-as aliases. Bcc and unknown addresses are flagged.
- **Several inboxes, one registry.** `mailboxes.json` lists each mailbox, what it is for and its send-as aliases. All are searched by default, up to 4 in flight. The same email delivered to several mailboxes shows once, marked "also in".
- **Compact output.** UTC dates, quotes and signatures stripped, invisible filler stripped, HTML entities decoded, short attachment handles (`att#0`) instead of ~400-character ids. The year shows only on older mail. Page through results with `next_page`.
- **People first.** `only=humans` drops automated mail: bulk and list headers, auto-submitted mail, no-reply senders and your own `automated_senders` list. Without it, automated threads show as one compact line after the people. Nothing is deleted.
- **Ignore tags.** `gmail_ignore` labels threads or senders. They stay hidden unless you pass `include_ignored=true`, and `undo` reverses it. No-reply senders with no usable reply-to are flagged "no reply possible".
- **Send caps per domain.** A rolling 24h cap per From domain is enforced on send, so a new domain's reputation stays safe. `gmail_mailboxes` shows sends per domain against your caps and when the next slot frees.
- **Quota handling built in.** 403/429 quota errors retry with backoff and Retry-After inside the call. Cross-process pacing keeps several agents in parallel under Google's per-user limit. If a mailbox still fails, you get a clear INCOMPLETE banner.
- **Drafts.** Create, update and send drafts with attachments kept. From must be a verified send-as alias.
- **Scripting.** `gmail-py script.py` is a read-only Python SDK (`search`, `thread`, `message`, `query`, `drafts`, `render`, `gather`), so an agent writes one script instead of 20 tool calls. `gmail-cli search|thread|message|query|mailboxes|ignore|attachment` takes `--json`.

Upstream's other Google Workspace tools still work.

## Measured

Same 4 read-only inbox jobs, a fresh Claude Sonnet agent each time, against the original upstream-based version:

| | Before | After |
|---|---|---|
| Gmail tool calls | 37 | 10 (73% fewer) |
| Cost | $1.45 | $0.39 (73% cheaper) |
| Gmail tool output | ~38k tokens | ~10k tokens |

A 6-mailbox job dropped from 30 calls to 5. The old version missed a real listing request in one of the 6 mailboxes. The new one found it.

Agent usability test: 8 real inbox jobs run by fresh agents, 8 of 8 correct, most in a single Gmail call. The agents' friction reports drove 4 rounds of fixes.

## Quick start

Needs macOS or Linux and [uv](https://docs.astral.sh/uv/getting-started/installation/). Full walkthrough: [docs/GMAIL-AGENT-SETUP.md](docs/GMAIL-AGENT-SETUP.md).

1. In Google Cloud, enable the Gmail API and create an OAuth client of type **Web application** with the redirect URI `http://localhost:8000/oauth2callback`. Save the client JSON as `~/.config/workspace-mcp/client_secret.json`.
2. Clone, install and create your mailbox registry:
   ```sh
   git clone <REPO_URL> && cd <REPO_DIR>
   uv sync --locked
   export GOOGLE_CLIENT_SECRET_PATH="$HOME/.config/workspace-mcp/client_secret.json"
   chmod 600 "$GOOGLE_CLIENT_SECRET_PATH"
   umask 077
   mkdir -p "$HOME/.local/share/workspace-mcp"
   cp -n docs/mailboxes.example.json "$HOME/.local/share/workspace-mcp/mailboxes.json"
   ```
3. Edit `~/.local/share/workspace-mcp/mailboxes.json`: replace the example addresses with your own mailboxes, a one-line purpose for each, and their send-as aliases.
4. Connect your client. Claude Code, from the checkout:
   ```sh
   claude mcp add --scope user --env GOOGLE_CLIENT_SECRET_PATH="$GOOGLE_CLIENT_SECRET_PATH" \
     --transport stdio gmail -- "$PWD/.venv/bin/workspace-mcp" --tools gmail
   ```
   Codex, in `~/.codex/config.toml` (absolute paths):
   ```toml
   [mcp_servers.gmail]
   command = "/absolute/path/to/checkout/.venv/bin/workspace-mcp"
   args = ["--tools", "gmail"]

   [mcp_servers.gmail.env]
   GOOGLE_CLIENT_SECRET_PATH = "/absolute/path/to/client_secret.json"
   ```
   Add `--read-only` to the server arguments if you want reads only.
5. Restart the client and authorize each mailbox: ask it to call `start_google_auth` with `service_name="gmail"` and the account's address, then open the link it returns.
6. Ask your agent: "Which threads are waiting on our reply?" It calls `gmail_query` with `state=our_turn`. Add `only=humans` to skip notifications.

## Example output

Illustrative `gmail_query` result (`state=our_turn`, `read_last_n=1`). Names are fictional.

```
3 threads for 'in:inbox newer_than:7d' in sales@example.com, support@example.com (UTC) · 2 people · 1 automated · filter our_turn: kept 3 of 9 · drafts: 1 unsent
1. [support@example.com] thread 1a2b3c4d5e6f7a8b · Quote request: 8 pallets to Rotterdam · 5 msgs (2 by us, 3 by them) · reply from: support@store.example
   last: from dana@buyer.example 12 Dec 09:14 · THEY replied last
   newest 1a2b3c4d5e6f7a90: Thanks, that works. Can you confirm the pickup date for the 19th? …
   att#0 packing-list.pdf (application/pdf, 84.2 KB)
2. [sales@example.com] thread 2b3c4d5e6f7a8b9c · Listing request · 2 msgs (0 by us, 2 by them) · reply from: ? (Bcc or unknown address) · 1 DRAFT pending
   last: from sam@vendor.example 11 Dec 16:40 · THEY replied last
   newest 2b3c4d5e6f7a8ba1: We would like to be listed. Pricing sheet attached. …
   att#0 pricing.xlsx (application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, 31.0 KB)
- automated: Weekly digest (digest@service.example) · THEY replied last
```

## Tools

| Area | Tools |
|---|---|
| Auth | `start_google_auth` |
| Mailboxes and ignore tags | `gmail_mailboxes`, `gmail_ignore` |
| Search and read | `search_gmail_messages`, `gmail_query`, `get_gmail_message_content`, `get_gmail_messages_content_batch`, `get_gmail_thread_content`, `get_gmail_threads_content_batch`, `get_gmail_attachment_content` |
| Send and draft | `send_gmail_message`, `draft_gmail_message`, `manage_gmail_draft`, `manage_gmail_send_as` |
| Labels | `list_gmail_labels`, `manage_gmail_label`, `modify_gmail_message_labels`, `batch_modify_gmail_message_labels` |
| Filters | `list_gmail_filters`, `manage_gmail_filter` |

Parameters and examples: [the Gmail tools reference](skills/managing-google-workspace/references/gmail.md).

## Credits and license

Built on [taylorwilsdon/google_workspace_mcp](https://github.com/taylorwilsdon/google_workspace_mcp) and its contributors. The Google Workspace tools beyond Gmail are theirs. MIT licensed, same as upstream.
