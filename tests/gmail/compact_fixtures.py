"""Mock Gmail mailboxes for the compact-view tests and bench/measure.py."""

import base64
from datetime import datetime, timezone
from unittest.mock import Mock

US = "me@ourco.test"
OTHER = "support@ourco.test"
US_FROM = f"Sam Owner <{US}>"
THEM = "Jane Doe <jane@vendor.test>"
THEM_EMAIL = "jane@vendor.test"
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

QUOTED = (
    "\n\nOn Thu, 10 Dec 2026 at 09:12, Jane Doe <jane@vendor.test> wrote:\n"
    "> Hi Sam, can you send the revised price for 8 kits?\n"
    "> We need it before Friday.\n"
)
SIGNATURE = "\n-- \nSam Owner\nOurCo Inc\n+1 202 555 0100\n"


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def msg(
    mid,
    tid,
    day,
    hour,
    sender,
    to,
    labels,
    body,
    subject="Kit quote",
    cc=None,
    rfc=None,
):
    """A Gmail API message in `full` format."""
    when = datetime(2026, 12, day, hour, 0, tzinfo=timezone.utc)
    headers = [
        {"name": "Subject", "value": subject},
        {"name": "From", "value": sender},
        {"name": "To", "value": to},
        {"name": "Date", "value": when.strftime("%a, %d %b %Y %H:%M:%S +0000")},
        {"name": "Message-ID", "value": rfc or f"<{mid}@mail.example>"},
    ]
    if cc:
        headers.append({"name": "Cc", "value": cc})
    return {
        "id": mid,
        "threadId": tid,
        "labelIds": list(labels),
        "snippet": " ".join(body.split())[:150],
        "internalDate": str(int(when.timestamp() * 1000)),
        "payload": {
            "mimeType": "text/plain",
            "headers": headers,
            "body": {"data": _b64(body)},
        },
    }


def thread_5():
    """5 messages: 2 inbound, 1 sent reply, 1 later inbound, 1 pending draft."""
    tid = "t-kit"
    re = "Re: Kit quote"
    return {
        "id": tid,
        "messages": [
            msg(
                "m1",
                tid,
                8,
                8,
                THEM,
                US,
                ["INBOX"],
                "Hi Sam, can you send the revised price for 8 kits?\n"
                "We need it before Friday.",
            ),
            msg(
                "m2",
                tid,
                9,
                9,
                THEM,
                US,
                ["INBOX"],
                "Also: is the 12 month term still possible?" + QUOTED,
                subject=re,
            ),
            msg(
                "m3",
                tid,
                10,
                15,
                US_FROM,
                THEM_EMAIL,
                ["SENT"],
                "Hi Jane,\n\nRevised price is 1.95 USD per kit on 12 months."
                + SIGNATURE
                + QUOTED,
                subject=re,
            ),
            msg(
                "m4",
                tid,
                11,
                9,
                THEM,
                US,
                ["INBOX", "UNREAD"],
                "Thanks. Can you do 1.85 if we take 16?\n\nSent from my iPhone"
                + QUOTED,
                subject=re,
            ),
            msg(
                "m5",
                tid,
                11,
                16,
                US_FROM,
                THEM_EMAIL,
                ["DRAFT"],
                "Hi Jane,\n\n1.88 at 16 kits works for us." + QUOTED,
                subject=re,
            ),
        ],
    }


def thread_we_replied():
    tid = "t-done"
    return {
        "id": tid,
        "messages": [
            msg(
                "d1",
                tid,
                7,
                8,
                THEM,
                US,
                ["INBOX"],
                "Do you have A100 stock?",
                subject="A100 stock",
            ),
            msg(
                "d2",
                tid,
                7,
                10,
                US_FROM,
                THEM_EMAIL,
                ["SENT"],
                "Yes, 40 units from January.",
                subject="Re: A100 stock",
            ),
        ],
    }


def single(i):
    tid = f"t-s{i}"
    return {
        "id": tid,
        "messages": [
            msg(
                f"s{i}",
                tid,
                1 + i,
                7,
                THEM,
                US,
                ["INBOX"],
                f"Question number {i} about delivery times and invoicing details.",
                subject=f"Question {i}",
            )
        ],
    }


def mailbox_10():
    """10 search hits across 7 threads, as (hits, threads)."""
    threads = [thread_5(), thread_we_replied()] + [single(i) for i in range(1, 6)]
    hit_ids = ["m4", "m2", "m1", "d1", "m5", "s1", "s2", "s3", "s4", "s5"]
    by_message = {m["id"]: t["id"] for t in threads for m in t["messages"]}
    hits = [{"id": mid, "threadId": by_message[mid]} for mid in hit_ids]
    return hits, {t["id"]: t for t in threads}


class FakeBatch:
    def __init__(self, callback):
        self._callback = callback
        self._requests = []

    def add(self, request, request_id):
        self._requests.append((request_id, request))

    def execute(self):
        for request_id, request in self._requests:
            try:
                self._callback(request_id, request.execute(), None)
            except Exception as exc:
                self._callback(request_id, None, exc)


def strip_to_metadata(thread):
    """What threads.get(format=metadata) returns: no bodies."""
    out = {"id": thread["id"], "messages": []}
    for message in thread["messages"]:
        copy = dict(message)
        copy["payload"] = {"headers": message["payload"]["headers"]}
        out["messages"].append(copy)
    return out


def build_service(hits, threads, next_page_token=None, search_results=None):
    """Mock Gmail service. `search_results` maps a query to its hit list."""
    service = Mock()
    service.users().labels().list.return_value.execute.return_value = {"labels": []}
    service.calls = {"list": [], "thread_get": [], "message_get": []}

    def message_list(**kwargs):
        service.calls["list"].append(kwargs)
        request = Mock()
        found = hits if search_results is None else search_results.get(kwargs["q"], [])
        response = {"messages": found[: kwargs.get("maxResults", 100)]}
        if next_page_token:
            response["nextPageToken"] = next_page_token
        request.execute.return_value = response
        return request

    def thread_get(**kwargs):
        service.calls["thread_get"].append(kwargs)
        request = Mock()
        thread = threads.get(kwargs["id"])
        if thread is None:
            request.execute.side_effect = RuntimeError("not found")
        elif kwargs.get("format") == "metadata":
            request.execute.return_value = strip_to_metadata(thread)
        else:
            request.execute.return_value = thread
        return request

    def message_get(**kwargs):
        service.calls["message_get"].append(kwargs)
        request = Mock()
        for thread in threads.values():
            for message in thread["messages"]:
                if message["id"] == kwargs["id"]:
                    request.execute.return_value = message
                    return request
        request.execute.side_effect = RuntimeError("not found")
        return request

    service.users().messages().list.side_effect = message_list
    service.users().messages().get.side_effect = message_get
    service.users().threads().get.side_effect = thread_get
    service.new_batch_http_request.side_effect = FakeBatch
    return service
