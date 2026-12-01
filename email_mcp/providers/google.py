"""Google (Gmail + Google Calendar) provider."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import getaddresses
from typing import TYPE_CHECKING, Any

from email_mcp.config import ConfigError, Settings, is_real
from email_mcp.oauth import OAuthConfig
from email_mcp.providers.base import Provider, html_to_text, iso_utc

if TYPE_CHECKING:
    from email_mcp.accounts import AccountApi

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR = "https://www.googleapis.com/calendar/v3"
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"

SCOPES = [
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]


def _b64decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _headers(payload: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in payload.get("headers", [])}


def extract_body(payload: dict) -> tuple[str, list[dict[str, Any]]]:
    """Walk a Gmail MIME payload, returning (text body, attachments)."""
    plain: list[str] = []
    htmls: list[str] = []
    attachments: list[dict[str, Any]] = []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        if part.get("filename"):
            attachments.append(
                {"filename": part["filename"], "mime_type": mime, "size": body.get("size", 0)}
            )
        elif body.get("data"):
            text = _b64decode(body["data"]).decode("utf-8", errors="replace")
            if mime == "text/plain":
                plain.append(text)
            elif mime == "text/html":
                htmls.append(text)
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    if plain:
        return "\n".join(plain).strip(), attachments
    return html_to_text("\n".join(htmls)), attachments


def _summary(msg: dict) -> dict[str, Any]:
    hdr = _headers(msg.get("payload", {}))
    internal = int(msg.get("internalDate", "0")) / 1000
    return {
        "id": msg["id"],
        "thread_id": msg.get("threadId"),
        "from": hdr.get("from", ""),
        "to": hdr.get("to", ""),
        "subject": hdr.get("subject", ""),
        "date": iso_utc(datetime.fromtimestamp(internal, tz=timezone.utc)),
        "snippet": msg.get("snippet", ""),
        "unread": "UNREAD" in msg.get("labelIds", []),
    }


def _event(ev: dict) -> dict[str, Any]:
    start, end = ev.get("start", {}), ev.get("end", {})
    return {
        "id": ev.get("id"),
        "subject": ev.get("summary", "(no title)"),
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "all_day": "date" in start,
        "location": ev.get("location", ""),
        "organizer": ev.get("organizer", {}).get("email", ""),
        "attendees": [
            {"email": a.get("email"), "response": a.get("responseStatus")} for a in ev.get("attendees", [])
        ],
        "link": ev.get("htmlLink", ""),
        "description": (ev.get("description") or "")[:2000],
    }


class GoogleProvider(Provider):
    key = "google"
    display_name = "Google (Gmail / Calendar)"

    def is_configured(self, settings: Settings) -> bool:
        return is_real(settings.google_client_id) and is_real(settings.google_client_secret)

    def config_hint(self) -> str:
        return ("GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET in exports are missing or still placeholders. Create a "
                "Desktop-app OAuth client in Google Cloud (see exports.example), put its values in exports, then restart.")

    def oauth_config(self, settings: Settings) -> OAuthConfig:
        if not self.is_configured(settings):
            raise ConfigError(self.config_hint())
        return OAuthConfig(
            provider=self.key,
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            scopes=SCOPES,
            redirect_uri=f"http://127.0.0.1:{settings.oauth_redirect_port}/",
            # offline + consent guarantees a refresh token is issued.
            extra_auth_params={"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"},
        )

    def identity(self, api: "AccountApi") -> str:
        return api.get(USERINFO).get("email", "")

    def unread_count(self, api: "AccountApi") -> int:
        return int(api.get(f"{GMAIL}/labels/INBOX").get("messagesUnread", 0))

    def list_messages(self, api, unread_only=False, limit=20, query=None):
        q = [query] if query else ["in:inbox"]
        if unread_only:
            q.append("is:unread")
        listing = api.get(f"{GMAIL}/messages", params={"q": " ".join(q), "maxResults": limit})
        out = []
        for ref in listing.get("messages", [])[:limit]:
            msg = api.get(
                f"{GMAIL}/messages/{ref['id']}",
                params=[("format", "metadata")] + [("metadataHeaders", h) for h in ("From", "To", "Subject", "Date")],
            )
            out.append(_summary(msg))
        return out

    def get_message(self, api, message_id, max_chars=20000):
        msg = api.get(f"{GMAIL}/messages/{message_id}", params={"format": "full"})
        payload = msg.get("payload", {})
        hdr = _headers(payload)
        body, attachments = extract_body(payload)
        result = _summary(msg)
        result.update(
            {
                "cc": hdr.get("cc", ""),
                "reply_to": hdr.get("reply-to", ""),
                "message_id_header": hdr.get("message-id", ""),
                "labels": msg.get("labelIds", []),
                "body": body[:max_chars],
                "body_truncated": len(body) > max_chars,
                "attachments": attachments,
            }
        )
        return result

    def _send_raw(self, api, msg: EmailMessage, thread_id: str | None = None) -> dict[str, Any]:
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        payload: dict[str, Any] = {"raw": raw}
        if thread_id:
            payload["threadId"] = thread_id
        sent = api.post(f"{GMAIL}/messages/send", json=payload)
        return {"status": "sent", "id": sent.get("id"), "thread_id": sent.get("threadId")}

    def send_message(self, api, to, subject, body, cc=None, bcc=None):
        msg = EmailMessage()
        msg["To"] = ", ".join(to)
        if cc:
            msg["Cc"] = ", ".join(cc)
        if bcc:
            msg["Bcc"] = ", ".join(bcc)
        msg["Subject"] = subject
        msg.set_content(body)
        return self._send_raw(api, msg)

    def reply(self, api, message_id, body, reply_all=False):
        orig = api.get(
            f"{GMAIL}/messages/{message_id}",
            params=[("format", "metadata")]
            + [("metadataHeaders", h) for h in ("From", "To", "Cc", "Reply-To", "Subject", "Message-ID", "References")],
        )
        hdr = _headers(orig.get("payload", {}))
        me = (api.account.email or "").lower()
        to = [hdr.get("reply-to") or hdr.get("from", "")]
        cc: list[str] = []
        if reply_all:
            for _, addr in getaddresses([hdr.get("to", ""), hdr.get("cc", "")]):
                if addr and addr.lower() != me and addr not in cc:
                    cc.append(addr)
        subject = hdr.get("subject", "")
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        msg = EmailMessage()
        msg["To"] = ", ".join(to)
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        if hdr.get("message-id"):
            msg["In-Reply-To"] = hdr["message-id"]
            msg["References"] = f"{hdr.get('references', '')} {hdr['message-id']}".strip()
        msg.set_content(body)
        return self._send_raw(api, msg, orig.get("threadId"))

    def set_read(self, api, message_id, read=True):
        key = "removeLabelIds" if read else "addLabelIds"
        api.post(f"{GMAIL}/messages/{message_id}/modify", json={key: ["UNREAD"]})
        return {"id": message_id, "unread": not read}

    def list_events(self, api, start, end, limit=50):
        data = api.get(
            f"{CALENDAR}/calendars/primary/events",
            params={
                "timeMin": iso_utc(start),
                "timeMax": iso_utc(end),
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": limit,
            },
        )
        return [_event(ev) for ev in data.get("items", [])]

    def create_event(self, api, subject, start, end, tz="UTC", location=None, body=None, attendees=None):
        payload: dict[str, Any] = {
            "summary": subject,
            "start": {"dateTime": start, "timeZone": tz},
            "end": {"dateTime": end, "timeZone": tz},
        }
        if location:
            payload["location"] = location
        if body:
            payload["description"] = body
        if attendees:
            payload["attendees"] = [{"email": a} for a in attendees]
        params = {"sendUpdates": "all" if attendees else "none"}
        return _event(api.post(f"{CALENDAR}/calendars/primary/events", json=payload, params=params))
