"""Microsoft 365 / Outlook.com provider via Microsoft Graph."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from email_mcp.config import ConfigError, Settings, is_real
from email_mcp.oauth import OAuthConfig
from email_mcp.providers.base import Provider, iso_utc

if TYPE_CHECKING:
    from email_mcp.accounts import AccountApi

GRAPH = "https://graph.microsoft.com/v1.0"

SCOPES = [
    "offline_access",
    "openid",
    "profile",
    "email",
    "User.Read",
    "Mail.ReadWrite",
    "Mail.Send",
    "Calendars.ReadWrite",
]

MSG_SELECT = "id,conversationId,subject,from,toRecipients,receivedDateTime,bodyPreview,isRead,hasAttachments"


def _addr(r: dict | None) -> str:
    if not r:
        return ""
    ea = r.get("emailAddress", {})
    name, address = ea.get("name", ""), ea.get("address", "")
    return f"{name} <{address}>" if name and name != address else address


def _addrs(rs: list[dict] | None) -> str:
    return ", ".join(_addr(r) for r in rs or [])


def _recipients(addrs: list[str] | None) -> list[dict]:
    return [{"emailAddress": {"address": a}} for a in addrs or []]


def _graph_time(value: dict | None) -> str:
    """Graph returns e.g. '2026-12-01T10:00:00.0000000' in the requested zone (UTC)."""
    if not value:
        return ""
    dt = value.get("dateTime", "")
    if value.get("timeZone", "UTC") == "UTC" and dt and not dt.endswith("Z"):
        dt = dt.split(".")[0] + "Z"
    return dt


def _summary(m: dict) -> dict[str, Any]:
    return {
        "id": m["id"],
        "thread_id": m.get("conversationId"),
        "from": _addr(m.get("from")),
        "to": _addrs(m.get("toRecipients")),
        "subject": m.get("subject") or "",
        "date": m.get("receivedDateTime", ""),
        "snippet": m.get("bodyPreview", ""),
        "unread": not m.get("isRead", True),
    }


def _event(ev: dict) -> dict[str, Any]:
    return {
        "id": ev.get("id"),
        "subject": ev.get("subject") or "(no title)",
        "start": _graph_time(ev.get("start")),
        "end": _graph_time(ev.get("end")),
        "all_day": ev.get("isAllDay", False),
        "location": (ev.get("location") or {}).get("displayName", ""),
        "organizer": (ev.get("organizer") or {}).get("emailAddress", {}).get("address", ""),
        "attendees": [
            {
                "email": a.get("emailAddress", {}).get("address"),
                "response": (a.get("status") or {}).get("response"),
            }
            for a in ev.get("attendees", [])
        ],
        "link": ev.get("webLink", ""),
        "description": (ev.get("bodyPreview") or "")[:2000],
    }


class MicrosoftProvider(Provider):
    key = "m365"
    display_name = "Microsoft 365 / Outlook"

    def is_configured(self, settings: Settings) -> bool:
        return is_real(settings.ms_client_id)

    def config_hint(self) -> str:
        return ("MS_CLIENT_ID in exports is missing or still the placeholder. Register an app in Microsoft Entra "
                "(see exports.example) and put its Application (client) ID in exports, then restart.")

    def oauth_config(self, settings: Settings) -> OAuthConfig:
        if not self.is_configured(settings):
            raise ConfigError(self.config_hint())
        base = f"https://login.microsoftonline.com/{settings.ms_tenant}/oauth2/v2.0"
        return OAuthConfig(
            provider=self.key,
            authorize_url=f"{base}/authorize",
            token_url=f"{base}/token",
            client_id=settings.ms_client_id,
            client_secret=settings.ms_client_secret,
            scopes=SCOPES,
            redirect_uri=f"http://localhost:{settings.oauth_redirect_port}/",
            extra_auth_params={"prompt": "select_account"},
            send_scope_on_refresh=True,
        )

    def identity(self, api: "AccountApi") -> str:
        me = api.get(f"{GRAPH}/me", params={"$select": "mail,userPrincipalName"})
        return me.get("mail") or me.get("userPrincipalName") or ""

    def unread_count(self, api: "AccountApi") -> int:
        return int(api.get(f"{GRAPH}/me/mailFolders/inbox", params={"$select": "unreadItemCount"}).get("unreadItemCount", 0))

    def list_messages(self, api, unread_only=False, limit=20, query=None):
        if query:
            # $search cannot be combined with $orderby/$filter; filter unread locally.
            data = api.get(
                f"{GRAPH}/me/messages",
                params={"$search": f'"{query}"', "$top": limit, "$select": MSG_SELECT},
            )
            items = [m for m in data.get("value", []) if not (unread_only and m.get("isRead"))]
        else:
            params: dict[str, Any] = {"$top": limit, "$select": MSG_SELECT, "$orderby": "receivedDateTime desc"}
            if unread_only:
                # Graph requires orderby properties to appear first in $filter.
                params["$filter"] = "receivedDateTime ge 1900-01-01T00:00:00Z and isRead eq false"
            items = api.get(f"{GRAPH}/me/mailFolders/inbox/messages", params=params).get("value", [])
        return [_summary(m) for m in items[:limit]]

    def get_message(self, api, message_id, max_chars=20000):
        m = api.get(
            f"{GRAPH}/me/messages/{message_id}",
            params={"$select": MSG_SELECT + ",ccRecipients,replyTo,body,internetMessageId,categories"},
            headers={"Prefer": 'outlook.body-content-type="text"'},
        )
        body = (m.get("body") or {}).get("content", "") or ""
        attachments = []
        if m.get("hasAttachments"):
            att = api.get(
                f"{GRAPH}/me/messages/{message_id}/attachments", params={"$select": "name,contentType,size"}
            )
            attachments = [
                {"filename": a.get("name"), "mime_type": a.get("contentType"), "size": a.get("size")}
                for a in att.get("value", [])
            ]
        result = _summary(m)
        result.update(
            {
                "cc": _addrs(m.get("ccRecipients")),
                "reply_to": _addrs(m.get("replyTo")),
                "message_id_header": m.get("internetMessageId", ""),
                "labels": m.get("categories", []),
                "body": body[:max_chars],
                "body_truncated": len(body) > max_chars,
                "attachments": attachments,
            }
        )
        return result

    def send_message(self, api, to, subject, body, cc=None, bcc=None):
        message = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": _recipients(to),
            "ccRecipients": _recipients(cc),
            "bccRecipients": _recipients(bcc),
        }
        api.post(f"{GRAPH}/me/sendMail", json={"message": message, "saveToSentItems": True})
        return {"status": "sent"}

    def reply(self, api, message_id, body, reply_all=False):
        action = "replyAll" if reply_all else "reply"
        api.post(f"{GRAPH}/me/messages/{message_id}/{action}", json={"comment": body})
        return {"status": "sent", "in_reply_to": message_id}

    def set_read(self, api, message_id, read=True):
        api.patch(f"{GRAPH}/me/messages/{message_id}", json={"isRead": read})
        return {"id": message_id, "unread": not read}

    def list_events(self, api, start, end, limit=50):
        data = api.get(
            f"{GRAPH}/me/calendarView",
            params={
                "startDateTime": iso_utc(start),
                "endDateTime": iso_utc(end),
                "$top": limit,
                "$orderby": "start/dateTime",
                "$select": "id,subject,start,end,isAllDay,location,organizer,attendees,webLink,bodyPreview",
            },
            headers={"Prefer": 'outlook.timezone="UTC"'},
        )
        return [_event(ev) for ev in data.get("value", [])]

    def create_event(self, api, subject, start, end, tz="UTC", location=None, body=None, attendees=None):
        payload: dict[str, Any] = {
            "subject": subject,
            "start": {"dateTime": start, "timeZone": tz},
            "end": {"dateTime": end, "timeZone": tz},
        }
        if location:
            payload["location"] = {"displayName": location}
        if body:
            payload["body"] = {"contentType": "Text", "content": body}
        if attendees:
            payload["attendees"] = [{"emailAddress": {"address": a}, "type": "required"} for a in attendees]
        return _event(api.post(f"{GRAPH}/me/events", json=payload, headers={"Prefer": 'outlook.timezone="UTC"'}))
