# Gmail send caps

Use `manage_gmail_send_as(action="quota")` to see the rolling recipient totals for the active account and registered peers with stored credentials. Add `domain="example.com"` to check a single domain.

Set `GMAIL_SEND_CAPS_FILE` to override the default path, `~/.local/share/workspace-mcp/caps.json`. The server reloads the file when it changes. A missing or invalid file falls back to 20 cold and 60 reply recipients per 24 hours.

```json
{
  "window_hours": 24,
  "default": {"cold": 20, "reply": 60},
  "domains": {
    "example.com": {"cold": 40, "reply": 120}
  },
  "exempt": []
}
```

`{"example.com": 40}` and `{"domains": {"example.com": 40}}` set a cold cap of 40 and a reply cap of 120. A cap of 0 pauses that type of send. `exempt` lists domains without a domain cap and defaults to empty. The canonical format can carry extra top-level metadata when `domains` is present.

Each address in To, Cc and Bcc counts toward the sender's domain total. Both caps use the same total. Set `reply_to_inbound=true` only when replying in a Gmail thread with an incoming message from outside the registered mailboxes and their verified send-as identities. Direct sends use the verified explicit From or Gmail's default. Drafts use their stored From unless an explicit override is supplied, then fall back to Gmail's default if the draft has no From.

The two MCP send actions share a private `.gmail-send-caps.sqlite3` file in the credentials directory. It stores recent reservations and Gmail message IDs so parallel processes cannot reuse the same capacity from their 60-second Gmail caches. Gmail's Sent data takes over once a sent ID is visible. If a participating mailbox cannot be read, a capped send stops. An ambiguous delivery holds its reservation until it ages out of the rolling window. Sends from outside these tools appear after Gmail indexes them and the cache refreshes.
