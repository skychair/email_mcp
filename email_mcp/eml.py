"""Read .eml files."""

from __future__ import annotations

from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any

from email_mcp.providers.base import html_to_text


def _text(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError):  # unknown or wrong charset
        return (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")


def _header(msg: EmailMessage, name: str) -> str:
    try:
        return str(msg[name] or "")
    except Exception:  # noqa: BLE001 - malformed header
        return ""


def message_date(msg: EmailMessage) -> datetime | None:
    """The message's date in UTC, or None if missing or malformed."""
    try:
        date = msg["Date"].datetime
        if date.tzinfo is None:  # "-0000": UTC, sender's zone unknown
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def parse(data: bytes) -> EmailMessage:
    msg = BytesParser(policy=policy.default).parsebytes(data)
    if not any(h in msg for h in ("From", "Date", "Subject", "MIME-Version")):
        raise ValueError("downloaded file is not an email")
    return msg


def content(msg: EmailMessage, max_chars: int) -> dict[str, Any]:
    """Body, headers and attachments, in the shape the providers' get_message uses."""
    part = msg.get_body(preferencelist=("plain", "html"))
    body = _text(part) if part is not None else ""
    if part is not None and part.get_content_subtype() == "html":
        body = html_to_text(body)
    body = body.replace("\r\n", "\n").strip()
    attachments = [
        {"filename": a.get_filename() or "", "mime_type": a.get_content_type(),
         "size": len(a.get_payload(decode=True) or b"")}
        for a in msg.iter_attachments()
    ] if msg.is_multipart() else []
    return {
        "from": _header(msg, "From"),
        "to": _header(msg, "To"),
        "cc": _header(msg, "Cc"),
        "reply_to": _header(msg, "Reply-To"),
        "message_id_header": _header(msg, "Message-ID"),
        "subject": _header(msg, "Subject"),
        "body": body[:max_chars],
        "body_truncated": len(body) > max_chars,
        "attachments": attachments,
    }
