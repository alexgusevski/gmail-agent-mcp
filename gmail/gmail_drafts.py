"""Read and edit Gmail drafts without re-encoding their existing attachments."""

import base64
from collections.abc import Iterator
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import SMTP, default


def parse_draft_mime(raw: str) -> EmailMessage:
    data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    return BytesParser(policy=default).parsebytes(data)


def encode_draft_mime(message: EmailMessage) -> str:
    return base64.urlsafe_b64encode(message.as_bytes(policy=SMTP)).decode("ascii")


def draft_attachment_parts(
    message: EmailMessage,
) -> Iterator[tuple[EmailMessage, EmailMessage, bool]]:
    """Yield attachment parents, parts, and whether they render inline."""
    related = message.get_content_type() == "multipart/related"
    start = message.get_param("start") if related else None
    parts = list(message.iter_parts())
    root = next((part for part in parts if start and part["Content-ID"] == start), None)
    if root is None and parts:
        root = parts[0]

    for part in parts:
        related_resource = related and part is not root
        if (
            related_resource
            or part.is_attachment()
            or part.get_filename()
            or (
                part.get_content_maintype() != "multipart"
                and part.get_content_type() not in {"text/plain", "text/html"}
            )
        ):
            inline = related_resource or part.get_content_disposition() == "inline"
            yield message, part, inline
        else:
            yield from draft_attachment_parts(part)


def attach_draft_part(message: EmailMessage, part: EmailMessage, inline: bool) -> None:
    """Reuse the relevant MIME container or create it around the existing body."""
    html = message.get_body(("html",)) if inline else None
    if html is not None:
        for container in message.walk():
            if (
                container.get_content_type() == "multipart/related"
                and container.get_body(("html",)) is html
            ):
                container.attach(part)
                return
        html.make_related()
        html.attach(part)
    else:
        if message.get_content_type() != "multipart/mixed":
            message.make_mixed()
        message.attach(part)


def replace_draft_content(message: EmailMessage, replacement: EmailMessage) -> None:
    """Replace MIME content while leaving the draft's envelope and reply headers."""
    for name in set(message.keys()):
        if name.lower().startswith("content-"):
            del message[name]
    for name, value in replacement.items():
        if name.lower().startswith("content-"):
            message[name] = value
    if "MIME-Version" not in message:
        message["MIME-Version"] = "1.0"
    message.preamble = replacement.preamble
    message.epilogue = replacement.epilogue
    message.set_payload(replacement.get_payload())
