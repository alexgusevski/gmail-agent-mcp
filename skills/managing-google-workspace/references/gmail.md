# Google Gmail Tools Reference

MCP tools for Gmail message search, sending, drafting, labels, and filters. All tools require `user_google_email` (string, required).

For triage use state=our_turn, only=humans.

## Contents
- Mailboxes and ignore tags: gmail_mailboxes, gmail_ignore
- Search & Read: search_gmail_messages, gmail_query, get_gmail_message_content, get_gmail_messages_content_batch, get_gmail_thread_content, get_gmail_threads_content_batch, get_gmail_attachment_content
- Scripting Gmail (gmail.sdk)
- Send & Draft: send_gmail_message, draft_gmail_message, manage_gmail_draft, manage_gmail_send_as
- Label Management: list_gmail_labels, manage_gmail_label, modify_gmail_message_labels, batch_modify_gmail_message_labels
- Filter Management: list_gmail_filters, manage_gmail_filter
- Tips

---

## Mailboxes and ignore tags

Call `gmail_mailboxes` once to pick a mailbox and From address. Use
`refresh=true` after adding aliases, `details=true` for all aliases and domains,
and `output="json"` for structured results. Equivalents are `mailboxes()` in
gmail-py and `gmail-cli mailboxes [--refresh] [--details] [--json]`.

Counts cover Sent recipients (To, Cc, Bcc) over the rolling window from
`GMAIL_SEND_CAPS_FILE`. Times are UTC. JSON `today` starts at UTC midnight.
Domain totals combine all registered mailboxes. Compact mode shows alias counts
and every active or near-cap domain. Use `details=true` for alias lists and idle domains. Check `errors` for unavailable mailboxes. This snapshot excludes pending
reservations. Send enforcement and `manage_gmail_send_as(action="quota")` retain
their existing scope and reservation checks.

Keep the registry private at `GMAIL_MAILBOXES_FILE` (default
`~/.local/share/workspace-mcp/mailboxes.json`). See [example JSON](../../../docs/mailboxes.example.json).
Each entry in `mailboxes` needs an `address`, one-line `purpose`, boolean `default`
and optional `notes`. Refresh fills `send_as` (address, optional display_name,
is_default) and top-level `refreshed_at`, retaining cached aliases on failure.
A missing file has no default accounts. Pass explicit accounts or create the registry.
Reply state recognizes every registered mailbox and alias, their private domains
and comma-separated `GMAIL_OUR_ADDRESSES`, even when searching one inbox.

Search and query use all default mailboxes unless `accounts` is supplied.
`user_google_email` selects the authenticated client. Use `accounts=[address]`
to narrow a search, or repeat `-a` in the CLI. A search `page_token` belongs to one mailbox.
For `gmail_query`, repeat the same plan with `next_page` until no token remains.
The page line counts displayed rows. Later candidates may merge or be filtered.

Search, query and mailbox overview share a quota retry budget per call.
`wait_budget_seconds` (CLI `--wait-budget-seconds`) defaults to 45 seconds from
the first quota error. A longer Retry-After returns INCOMPLETE immediately.
Check mailbox coverage before interpreting zero results. The shared pacer
defaults to 4 requests per second per mailbox (`GMAIL_REQUESTS_PER_SECOND`),
counts batch items individually and halves the rate for 60 seconds on quota errors.

- `gmail_ignore(thread_ids=["T"], user_google_email="ops@example.org")` applies
  the registry's `ignore_label` (default `agent/ignore`) to existing messages.
  An untagged real reply resurfaces the thread. Nothing is deleted.
- `senders=["receipts@billing.example", "@digest.example", "weekly-digest"]`
  adds global `ignore_senders` patterns. Matching is case-insensitive by exact
  address, exact domain or substring. Every live sender must match to hide a
  thread by sender alone.
- `gmail_ignore(senders=["@bot.example"], automated=true, user_google_email="ops@example.org")`
  or `gmail-cli ignore --automated --sender @bot.example` adds a pattern to
  `automated_senders` using the same matching rules. Add `undo=true` or `--undo`
  to remove it. A match on the last live inbound sender marks the thread
  automated without hiding it. See the example registry for suggested patterns.
- Use `include_ignored=true` (`--include-ignored`) to audit marked threads.
  Counts cover hidden threads among fetched hits, before the state filter.
  Repeat the ignore call with `undo=true` to remove tags or patterns.
- SDK and CLI examples are `ignore(thread_ids=["T"], account="ops@example.org")`
  and `gmail-cli ignore -a ops@example.org -t T --sender @digest.example --undo`.
  Sender-only SDK and CLI updates need no Gmail access.

### gmail_mailboxes

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | Authenticated account |
| details | boolean | no | false | Include all aliases and domains |
| refresh | boolean | no | false | Update aliases, DNS and warmup status |
| output | string | no | text | text or json |
| wait_budget_seconds | number | no | 45 | Quota retry wait budget |

### gmail_ignore

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | Mailbox for thread labels |
| thread_ids | array of strings | no | null | Threads to label |
| senders | array of strings | no | null | Global sender patterns |
| undo | boolean | no | false | Remove labels or patterns |
| automated | boolean | no | false | Classify matching senders as automated |

## Search & Read

**Reply address.** Read `reply from:` on the thread before replying, even when a
search hit is older. The latest inbound message supplies the first address in
To, Cc, Delivered-To, then X-Original-To that matches this mailbox or one of
its registered send-as aliases. If we wrote last, the row shows our From address.
Pending drafts do not override a live message. A leading `?` means no match.
Check the suggested address before using it. The suggestion prefers a registered
`support@` address on the recipient’s domain and otherwise uses the mailbox.
JSON thread summaries expose `reply_from`, its compatibility alias `via`, and
the boolean `automated`. These fields also appear in thread `analysis`.

**People first.** Search and query text count distinct threads and list people
before automated mail within each page, preserving order in each group. Only
the last inbound message counts. A no-reply sender, List-Unsubscribe, List-Id,
Precedence of bulk/list/junk, or Auto-Submitted other than no marks it automated.
Automated threads take one line each, even with multiple hits or `read_last_n`
set. Use `expand_automated=true` (CLI `--expand-automated`, SDK
`expand_automated=True`) to see the usual rows and requested bodies.
JSON keeps the original order and body settings.

### search_gmail_messages
Search messages by query. Each hit shows date (UTC), from, to, subject, labels,
snippet, ids and its thread context: `msg 3/5 in thread T · last: SENT by us 11 Dec ·
WE replied last · 1 DRAFT pending`. A hit is one message; read the thread state before
following up.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| query | string | yes | | Gmail search query (see operators below) |
| user_google_email | string | yes | | |
| wait_budget_seconds | number | no | 45 | Quota retry wait budget |
| accounts | array of strings | no | null | Registry defaults |
| include_ignored | boolean | no | false | Show ignored threads |
| only | string | no | "all" | "humans" or "automated" filters threads per page after any state filter (CLI `--only humans`) |
| expand_automated | boolean | no | false | Show full rows for automated threads in text |
| page_size | integer | no | 10 | Max results per mailbox page |
| page_token | any | no | | Pagination token |
| group_by_thread | boolean | no | false | One row per thread: count, last sender, reply state |
| output | string | no | "text" | "text" or "json" |
| include_headers | boolean | no | true | Deprecated, ignored: headers are always included |

### gmail_query
Search, group into threads and read them in one call, optionally across accounts.
Prefer it over search plus one read per thread. With several accounts a thread answered
from the other mailbox is marked `ALSO in <account> thread X: WE replied last`.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | Primary authenticated client |
| include_unreplyable | boolean | no | false | Include no-reply senders in our_turn |
| query | string or array of strings | no | null | One or more Gmail search queries; omit for thread_ids or a state filter |
| thread_ids | array of strings | no | null | Threads to include without searching |
| accounts | array of strings | no | null | Registry defaults |
| include_ignored | boolean | no | false | Show ignored threads |
| only | string | no | "all" | "humans" or "automated" filters threads per page after any state filter (CLI `--only humans`) |
| expand_automated | boolean | no | false | Show full rows for automated threads in text |
| max_results | integer | no | 10 | Max candidate threads per query per account (1 to 50) |
| next_page | string | no | null | Continue the same query with the returned token |
| wait_budget_seconds | number | no | 45 | Quota retry wait budget |
| read_last_n | integer | no | 0 | 0 = one row per thread; N = also the newest N messages with bodies |
| state | string | no | "any" | "our_turn" (they wrote last, no reply from any listed account), "their_turn" or "draft_pending" |
| include_drafts | boolean | no | true | false hides draft messages (still counted) |
| keep_quotes | boolean | no | false | Keep quoted history and signatures |
| max_body_chars | integer | no | 1500 | Per-message body cap |
| max_output_chars | integer | no | 20000 | Total output cap; threads that do not fit are listed by row or id |
| output | string | no | "text" | "text" or "json" |

### get_gmail_message_content
Get full content of a single message (subject, sender, recipients, date, Message-ID, body).

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| message_id | string | yes | | |
| user_google_email | string | yes | | |
| format | string | no | "full" | "full" (with body and attachments) or "metadata" (headers only) |
| body_format | string | no | "text" | "text" (plaintext, HTML converted as fallback), "html" (raw HTML body) or "raw" (decoded MIME); requires format="full" |
| full | boolean | no | false | Return the complete untruncated message as a file path (stdio) or download URL (HTTP) instead of the inline body, which is truncated at 20,000 chars. body_format picks the export type ("raw" gives a byte-exact .eml). Stateless mode without GCS staging returns it inline. Requires format="full" |
| include_headers | boolean | no | true | false omits the Subject/From/To/Date summary (attached messages' too) and, with full=true, names the export after the message ID. Requires format="full"; body_format="raw" only when exported to a file |
| include_links | boolean | no | false | Append a LINKS section listing the http(s) URLs from the HTML body that the text output omits; only applies to body_format="text" |
| page_offset | integer | no | null | Start at 0 to return JSON body pages; follow next_offset until complete=true. Character offsets, not bytes. Requires format="full", full=false, body_format="text" or "html" |
| page_size | integer | no | 20000 | Body characters per page, 1 to 20,000; requires page_offset |
| expected_sha256 | string | no | null | Previous body_sha256; rejects a changed representation. Requires page_offset |
| thread_context | boolean | no | true | First line says where the message sits in its thread (ids before/after, last sender, reply state); false saves one API call |

Keep body_format and include_links unchanged while paging. The JSON includes body,
page_offset, next_offset, total_chars, complete, and body_sha256, plus a headers object
when include_headers=true. Attachments and attached messages are excluded; use the
attachment tools or full=true for exports. Every page checks current Gmail access, then
reuses a process-local body cache (five minutes, at most 128 entries and 64 MiB) keyed by
account, message, body_format, and include_links. A cache miss re-fetches the message, and
expected_sha256 detects a changed representation. Raw and rendered messages are capped at
64 MiB, or WORKSPACE_MCP_MAX_FILE_BYTES when smaller.

### get_gmail_messages_content_batch
Get content of multiple messages in one request. Auto-batches in chunks of 25.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| message_ids | array of strings | yes | | |
| user_google_email | string | yes | | |
| format | string | no | "full" | "full" (with body) or "metadata" (headers only) |
| body_format | string | no | "text" | "text" (plaintext, HTML converted as fallback), "html" (raw HTML body) or "raw" (decoded MIME); requires format="full" |
| include_links | boolean | no | false | Append a LINKS section listing the http(s) URLs from the HTML body that the text output omits; only applies to body_format="text" |

### get_gmail_thread_content
Get all messages in a conversation thread.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| thread_id | string | yes | | |
| user_google_email | string | yes | | |
| body_format | string | no | "text" | "text" (plaintext, HTML converted as fallback), "html" (raw HTML body) or "raw" (decoded MIME) |
| include_analysis | boolean | no | false | Return a dict with the thread content plus ownership analysis (last sender, ball-in-court verdict, per-sender counts, participants) instead of a string |
| include_links | boolean | no | false | Append a LINKS section listing the http(s) URLs from the HTML body that the text output omits; only applies to body_format="text" |
| last_n | integer | no | null | Only the newest N messages; earlier ones are listed by id |
| max_body_chars | integer | no | 4000 | Per-message body cap; 0 = no cap |
| keep_quotes | boolean | no | false | Keep quoted history ("On … wrote:", `>` lines) and signatures, which are stripped by default |
| include_drafts | boolean | no | true | false hides draft messages; the summary line still counts them |

### get_gmail_threads_content_batch
Get content of multiple threads in one request. Auto-batches in chunks of 25.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| thread_ids | array of strings | yes | | |
| user_google_email | string | yes | | |
| body_format | string | no | "text" | "text" (plaintext, HTML converted as fallback), "html" (raw HTML body) or "raw" (decoded MIME) |
| include_links | boolean | no | false | Append a LINKS section listing the http(s) URLs from the HTML body that the text output omits; only applies to body_format="text" |
| last_n | integer | no | null | Only the newest N messages; earlier ones are listed by id |
| max_body_chars | integer | no | 4000 | Per-message body cap; 0 = no cap |
| keep_quotes | boolean | no | false | Keep quoted history ("On … wrote:", `>` lines) and signatures, which are stripped by default |
| include_drafts | boolean | no | true | false hides draft messages; the summary line still counts them |

### get_gmail_attachment_content
Download an attachment to local disk (stdio mode) or get a temporary URL (HTTP mode, 1-hour expiry).

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| message_id | string | yes | | |
| attachment_id | string | yes | | |
| user_google_email | string | yes | | |
| attachment_index | integer | no | | Zero-based position from the message-content listing; lets the server re-resolve Gmail's refreshed attachment IDs before downloading |
| return_base64 | boolean | no | false | Also include the attachment as standard base64 in the response, for clients that cannot reach the file path or URL |

---

## Scripting Gmail (gmail.sdk)

Run `gmail-py script.py` or `gmail-py -c 'print(render(search("is:unread")))'`.
Both also work with `python -m gmail.sdk` and pre-import the SDK functions.
For ordinary Python files, import what you need from `gmail.sdk`. The SDK uses
the same stored Gmail credentials as `gmail-cli` and returns plain Python dicts.
Search and query default to all enabled mailboxes. Single thread, message and draft reads use the first default. Only `ignore` writes to Gmail.

- `search(query, account=None, max_results=10, threads=False, page_token=None, *, accounts=None, include_ignored=False, wait_budget_seconds=45)` returns hits, threads and `next_page_token` for one mailbox. Multiple mailboxes return per-mailbox `results` and `errors`. `threads=True` groups the text by thread.
- `thread(thread_id, account=None, last_n=None, keep_quotes=False, max_body_chars=4000, include_drafts=True)` returns the thread summary and selected messages in order.
- `message(message_id, account=None)` returns one message and its context in the thread.
- `query(queries=None, accounts=None, max_results=10, read_last_n=0, state="any", ...)` takes a search string or list and returns `threads`, `matched`, and `errors`. Other options include `include_ignored`, `thread_ids`, `include_drafts`, `keep_quotes`, `max_body_chars`, `max_output_chars` (text only), `cross_check` and `all_pages`. With `all_pages=True`, `max_results` is the page size.
- `drafts(account=None, query=None, *, max_results=50, page_token=None)` lists draft and message IDs. Pass Gmail's `nextPageToken` back as `page_token` for more.
- `render(view_or_list)` returns compact text. Draft listings and errors render as JSON.
- Async calls are `amailboxes`, `aignore`, `asearch`, `athread`, `amessage`, `aquery`, and `adrafts`. `await gather(*coros)` runs up to four calls at a time and returns results in input order. A failed call returns `{"error": "...", "type": "..."}`.

Search default inboxes for Jane, read up to five threads that need a reply,
and give each one line. Drafts count among the last three messages.

```python
import asyncio

async def main():
    plan = await aquery("jane", state="our_turn")
    if plan["errors"]:
        raise RuntimeError("\n".join(plan["errors"]))
    views = await gather(*(athread(t["thread_id"], t["account"], last_n=3)
                           for t in plan["threads"][:5]))
    for view in views:
        if "error" in view:
            raise RuntimeError(view["error"])
        print(view["account"], view["thread_id"], view["subject"], len(view["messages"]))

asyncio.run(main())
```

Show all threads matching the last seven days across all default mailboxes where we owe a
reply, oldest last-message date first.

```python
plan = query("newer_than:7d", max_results=100, all_pages=True, state="our_turn")
if plan["errors"]:
    raise RuntimeError("\n".join(plan["errors"]))
for t in reversed(plan["threads"]):
    print(t["last"]["date"], t["account"], t["thread_id"], t["subject"])
```

## Send & Draft

### send_gmail_message
Send an email. Supports new messages, replies, forwards, HTML, attachments, CC/BCC, and Send As aliases. Sends immediately; Gmail's API cannot schedule a send.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| to | string | conditional | | Recipient address. Required unless reply_all derives it; always required when forwarding |
| subject | string | conditional | | Required for a new message. Optional when replying with thread_id (inherited, "Re:" added if absent) or forwarding (defaults to "Fwd: <original subject>") |
| body | string | conditional | | Plain text or HTML content. Required unless forwarding, where it is an optional note prepended above the original |
| body_format | string | no | "plain" | "plain" or "html" |
| direction | string | no | "auto" | Base text direction: "auto" (from the first strong character), "ltr" or "rtl". On a forward it orients the note |
| forward_message_id | string | no | | Gmail message ID to forward instead of composing; reply and signature options do not apply |
| include_forwarded_attachments | boolean | no | true | Carry over the original's attachments; ignored unless forward_message_id is set |
| user_google_email | string | yes | | |
| reply_to_inbound | boolean | no | false | Use the reply cap for a verified inbound thread at send time |
| cc | string | no | | |
| bcc | string | no | | |
| from_name | string | no | | Display name, e.g. "John Doe" |
| from_email | string | no | | Send As alias (must be configured in Gmail settings) |
| thread_id | string | no | | Thread ID for replies; defaults to its latest non-draft, non-trash message with an RFC `Message-ID` |
| in_reply_to | string | no | | RFC Message-ID of a specific reply target; omit to reply to the latest eligible message |
| references | string | no | | Optional Message-ID ancestry chain; normally derived from thread_id |
| reply_all | boolean | no | false | Derive recipients from the thread: To = sender being replied to, Cc = other participants (minus you and from_email). Requires thread_id; explicit to/cc win |
| quote_original | boolean | no | false | Quote the message being replied to, as Gmail web does (requires thread_id); if the quote cannot be built the result says why |
| include_signature | boolean | no | true | Append Gmail signature if available |
| attachments | array | no | | See attachment format below |
| priority | string | no | normal | `high` or `low` adds Importance / X-Priority / Priority headers that Outlook, Apple Mail and Thunderbird display; Gmail does not show them |

**Attachment format** (each item is an object):
- **File path**: `{"path": "path/to/file.pdf"}` -- optionally add `"filename"` and `"mime_type"`. Use forward slashes on all platforms
- **Base64 content**: `{"content": "base64data", "filename": "doc.pdf"}` -- optionally add `"mime_type"` (must be standard base64, not urlsafe)

### draft_gmail_message
Create a draft. Same capabilities as send (including forwards and reply_all).

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| subject | string | conditional | | Required for a new draft. Optional when replying with thread_id (inherited) or forwarding (defaults to "Fwd: <original subject>") |
| body | string | conditional | | Required unless forwarding, where it is an optional note prepended above the original |
| body_format | string | no | "plain" | "plain" or "html" |
| direction | string | no | "auto" | Base text direction: "auto" (from the first strong character), "ltr" or "rtl". On a forward it orients the note |
| forward_message_id | string | no | | Gmail message ID to save a forward of as a draft; reply and signature options do not apply |
| include_forwarded_attachments | boolean | no | true | Carry over the original's attachments; ignored unless forward_message_id is set |
| user_google_email | string | yes | | |
| to | string | no | | Can be empty for drafts, including forwards; a reply draft fills it from the thread |
| cc | string | no | | |
| bcc | string | no | | |
| from_name | string | no | | Display name |
| from_email | string | no | Gmail default | Send As alias; when omitted, resolves `isDefault`, then `isPrimary`, then the first Send-As entry, and finally the authenticated email if no usable entry is available |
| thread_id | string | no | | For reply drafts; defaults to its latest non-draft, non-trash message with an RFC `Message-ID` |
| in_reply_to | string | no | | RFC Message-ID of a specific reply target; omit for the latest eligible message |
| references | string | no | | Optional Message-ID ancestry chain; normally derived from thread_id |
| attachments | array | no | | Same format as send. Existing Gmail attachments also accept `message_id`, `attachment_id` and `filename` |
| include_signature | boolean | no | true | Append Gmail signature if available |
| reply_all | boolean | no | false | Derive recipients from the thread: To = sender being replied to, Cc = other participants (minus you and from_email). Requires thread_id; explicit to/cc win |
| quote_original | boolean | no | false | Quote the message being replied to, as Gmail web does (requires thread_id); if the quote cannot be built the result says why |
| priority | string | no | normal | `high` or `low` adds Importance / X-Priority / Priority headers that Outlook, Apple Mail and Thunderbird display; Gmail does not show them |

An explicit From must be the mailbox's primary address or an accepted send-as alias. This also applies when signatures are off.

### manage_gmail_draft
Read or manage existing drafts. Update keeps omitted fields, existing attachments and reply headers.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| action | string | yes | | list, get, update, send or delete |
| user_google_email | string | yes | | Owning mailbox |
| reply_to_inbound | boolean | no | false | Use the reply cap for a verified inbound thread at send time |
| query | string | no | null | Gmail search filter for list |
| draft_id | string | except list and quota | | Gmail draft ID |
| page_size | integer | no | 50 | List page size, up to 500 |
| page_token | string | no | | List token from the previous page |
| to | string | no | | Update To. Empty clears the header |
| cc | string | no | | Update Cc. Empty clears the header |
| bcc | string | no | | Update Bcc. Empty clears the header |
| subject | string | no | | Replace subject. Gmail requires a matching subject to keep a reply in its original thread |
| body | string | no | | Replace body. Empty clears it |
| body_format | string | no | plain | Format of the replacement body, plain or html |
| from_email | string | no | | Verified From address |
| from_name | string | no | | Replace the From display name |
| add_attachments | array | no | | Same format as draft_gmail_message |
| remove_attachment_indexes | array | no | | Zero-based indexes from the current draft's get result |

### manage_gmail_send_as
Use list to find verified From addresses. Create, delete, verify and edits to non-primary addresses require a delegated Workspace service account.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| action | string | yes | | list, quota, get, create, update, delete or verify. Verify resends the confirmation email |
| user_google_email | string | yes | | Owning mailbox |
| domain | string | no | null | Restrict quota to one sending domain |
| send_as_email | string | except list and quota | | Gmail From address |
| display_name | string | no | | Display name |
| reply_to_address | string | no | | Reply-To address |
| signature | string | no | | HTML signature. Empty clears it |
| treat_as_alias | boolean | no | | Mark as an alias of the primary sender |
| is_default | boolean | no | | Set true on update to make this address the default |
| smtp_msa | object | no | | SMTP host, port, username, password and securityMode |

---

## Label Management

### list_gmail_labels
List all labels with IDs, names, and types.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| prefix | string | no | | Only labels whose name starts with this exact, case-sensitive string (filtered after fetching the full list) |
| include_system | boolean | no | true | Set false to return user labels only |
| compact | boolean | no | false | Return minimal JSON `{"count", "labels": [{"id", "name"}]}` sorted by name instead of formatted text |

### manage_gmail_label
Create, update, or delete a label.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| action | string | yes | | "create", "update", or "delete" |
| name | string | conditional | | Required for create, optional for update |
| label_id | string | conditional | | Required for update and delete |
| label_list_visibility | string | no | "labelShow" on create | "labelShow", "labelShowIfUnread" or "labelHide". On update, omitting it keeps the label's current setting |
| message_list_visibility | string | no | "show" on create | "show" or "hide". On update, omitting it keeps the label's current setting |
| background_color | string | no | | Hex color, e.g. "#fb4c2f". Set with text_color. Gmail accepts only its own [palette](https://developers.google.com/gmail/api/reference/rest/v1/users.labels#Label); other values are rejected before the request. User labels only |
| text_color | string | no | | Hex color, e.g. "#ffffff". Set with background_color. Same palette |
| clear_color | boolean | no | false | On update, remove the current color. Cannot be combined with background_color or text_color |

Colors are optional, but Gmail requires both when one is given, so passing only
one is rejected. On update, passing neither keeps the color the label already had;
set clear_color to remove it. Color parameters are ignored for delete actions.

### modify_gmail_message_labels
Add or remove labels on a single message.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| message_id | string | yes | | |
| add_label_ids | array of strings | no | | Label IDs to add |
| remove_label_ids | array of strings | no | | Label IDs to remove |

### batch_modify_gmail_message_labels
Add or remove labels on multiple messages, or on every message of whole threads, at once.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| message_ids | array of strings | one of | | Message IDs |
| thread_ids | array of strings | one of | | Thread IDs; changes every message in each thread |
| add_label_ids | array of strings | no | | Label IDs to add |
| remove_label_ids | array of strings | no | | Label IDs to remove |
| verify | boolean | no | true | Read messages back and report which ids actually changed (Gmail silently ignores unknown ids). Set false for very large sweeps. Not needed for thread_ids |

**Common label operations:**
- Archive: remove `"INBOX"`
- Mark read: remove `"UNREAD"`
- Mark unread: add `"UNREAD"`
- Star: add `"STARRED"`
- Trash: add `"TRASH"`

---

## Filter Management

### list_gmail_filters
List all filters with their criteria and actions.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |

### manage_gmail_filter
Create, delete, update, or apply a filter. Update recreates the filter (Gmail has no update API), so its ID changes. Apply runs a filter's label actions on mail already in the mailbox (never forwarding) and also needs the gmail.modify scope.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| action | string | yes | | "create", "delete", "update" or "apply" |
| criteria | object | for create | | Filter criteria (see below). On update, replaces the whole object; omit to keep the old one |
| filter_action | object | for create | | Actions to apply (see below). On update, replaces the whole object; omit to keep the old one |
| filter_id | string | for delete/update | | ID of the filter. For apply, pass it or criteria + filter_action for an ad-hoc run |
| dry_run | boolean | no | false | Apply only: report the search query and match count without changing anything |
| max_messages | integer | no | 5000 | Apply only: safety cap on messages changed |

**Criteria object keys:** `from`, `to`, `subject`, `query`, `negatedQuery`, `hasAttachment` (bool), `excludeChats` (bool), `size` (int), `sizeComparison` (string).

**Filter action object keys:** `addLabelIds` (array), `removeLabelIds` (array), `forward` (string).

---

## Tips

**Search syntax**: The `query` parameter uses standard Gmail search syntax (`from:`, `to:`, `subject:`, `is:unread`, `has:attachment`, `newer_than:7d`, `label:`, `category:`, `rfc822msgid:`).

### Threading and Replies
- Every search result returns both a `message_id` and a `thread_id`. Use the thread_id to read the full conversation.
- For a normal reply, pass `thread_id` and omit `in_reply_to` and `references`. The server targets the latest non-draft, non-trash message with an RFC `Message-ID` and derives both RFC reply headers through it.
- Set `in_reply_to` only when deliberately replying to a specific older message. Use that message's RFC `Message-ID` header, not its Gmail API message ID; `references` can still be omitted and derived automatically.
- Keep the subject consistent with the thread, normally prefixed with `Re: `.

### Pagination
- `search_gmail_messages` returns a `next_page_token` when more results exist. Pass it as `page_token` in the next call.
- Unpaginated search results are incomplete -- always check for and follow `next_page_token` when you need full coverage.

### Batch Operations
- `get_gmail_messages_content_batch` and `get_gmail_threads_content_batch` fetch in chunks of 25 to avoid SSL exhaustion.
- `batch_modify_gmail_message_labels` sends `message_ids` in one Gmail call, which accepts up to 1000 ids; split larger sets across calls.

### Label IDs
- System labels use uppercase IDs: `INBOX`, `SENT`, `TRASH`, `SPAM`, `DRAFT`, `UNREAD`, `STARRED`, `IMPORTANT`.
- Custom labels have generated IDs (e.g., `Label_123`). Use `list_gmail_labels` to discover them.
- Use label IDs (not names) in `modify_gmail_message_labels`, `batch_modify_gmail_message_labels`, and filter actions.

### Drafts vs Send
- Use `draft_gmail_message` when you want the user to review before sending. It supports `include_signature` (auto-appends Gmail signature) and `quote_original` (includes quoted reply text).
- Use `send_gmail_message` for immediate delivery.
- To forward, pass `forward_message_id` to either tool; the original subject, quoted body and (by default) attachments are carried over, and `body` becomes an optional note.

### Attachments
- To find attachments, read the message with `get_gmail_message_content` -- attachment IDs are listed in the response.
- Download with `get_gmail_attachment_content` using both the message_id and attachment_id. Also pass the listed `attachment_index`, since Gmail can refresh attachment IDs between reads.
- When sending/drafting, attachments can be specified as file paths (auto-encoded) or pre-encoded base64 content (standard base64, not urlsafe).
