"""Microsoft 365 / Outlook.com provider via Microsoft Graph."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from email_mcp.config import ConfigError, Settings, is_real
from email_mcp.oauth import OAuthConfig
from email_mcp.providers.base import ApiError, Provider, extract_text, iso_utc

if TYPE_CHECKING:
    from email_mcp.accounts import AccountApi

GRAPH = "https://graph.microsoft.com/v1.0"

# Base delegated scopes. These are user-consentable in typical tenants, so sign
# in needs no admin approval. File scopes (Files.Read.All / Sites.Read.All) are
# deliberately NOT here: they trigger admin approval in many tenants. Files are
# read with a token captured from the user's own browser session instead (see
# email_mcp/browser.py). Advanced users can re-add them via MS_EXTRA_SCOPES.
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

# Fields selected when listing drive items.
ITEM_SELECT = "id,name,size,file,folder,webUrl,lastModifiedDateTime,parentReference"
# Don't read more than this inline; larger files are offered via download_url.
MAX_READ_BYTES = 10 * 1024 * 1024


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


def _drive_item(it: dict) -> dict[str, Any]:
    # A "shared with me" entry wraps the real item in remoteItem; prefer that so
    # the returned id/drive_id can be used directly with read_file.
    remote = it.get("remoteItem") or {}
    src = {**it, **remote} if remote else it
    folder = src.get("folder")
    file = src.get("file") or {}
    ref = src.get("parentReference") or {}
    return {
        "id": src.get("id"),
        "name": src.get("name") or it.get("name"),
        "type": "folder" if folder is not None else "file",
        "size": src.get("size"),
        "child_count": (folder or {}).get("childCount") if folder is not None else None,
        "mime_type": file.get("mimeType", ""),
        "modified": src.get("lastModifiedDateTime"),
        "web_url": src.get("webUrl") or it.get("webUrl"),
        "drive_id": ref.get("driveId"),
        "shared": bool(remote),
    }


class MicrosoftProvider(Provider):
    key = "m365"
    display_name = "Microsoft 365 / Outlook"
    supports_files = True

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
            scopes=SCOPES + [s for s in settings.ms_extra_scopes if s not in SCOPES],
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

    def list_sent(self, api, limit=20):
        params = {"$top": limit, "$select": MSG_SELECT, "$orderby": "receivedDateTime desc"}
        items = api.get(f"{GRAPH}/me/mailFolders/sentitems/messages", params=params).get("value", [])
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

    # ------------------------------------------------------------------ files
    def _drive_base(self, drive_id: str | None) -> str:
        return f"{GRAPH}/drives/{drive_id}" if drive_id else f"{GRAPH}/me/drive"

    def list_drives(self, api, limit=50):
        data = api.get(f"{GRAPH}/me/drives", params={"$select": "id,name,driveType,owner,webUrl"})
        out = []
        for d in data.get("value", [])[:limit]:
            owner = ((d.get("owner") or {}).get("user") or {}).get("displayName", "")
            out.append(
                {
                    "drive_id": d.get("id"),
                    "name": d.get("name") or d.get("driveType"),
                    "type": d.get("driveType"),
                    "owner": owner,
                    "web_url": d.get("webUrl"),
                }
            )
        return out

    def list_sites(self, api, query=None, limit=25):
        params = {"search": query} if query else {"search": "*"}
        data = api.get(f"{GRAPH}/sites", params=params)
        out = []
        for s in data.get("value", [])[:limit]:
            entry = {
                "site_id": s.get("id"),
                "name": s.get("displayName") or s.get("name"),
                "web_url": s.get("webUrl"),
                "libraries": [],
            }
            try:
                drives = api.get(f"{GRAPH}/sites/{s['id']}/drives", params={"$select": "id,name,webUrl"})
                entry["libraries"] = [
                    {"drive_id": d.get("id"), "name": d.get("name"), "web_url": d.get("webUrl")}
                    for d in drives.get("value", [])
                ]
            except ApiError:
                pass  # some sites deny drive enumeration; still list the site
            out.append(entry)
        return out

    def list_files(self, api, drive_id=None, folder_id=None, path=None, limit=50):
        # Special target: files other people shared with this user.
        if drive_id == "shared" or path == "shared":
            data = api.get(f"{GRAPH}/me/drive/sharedWithMe")
            return [_drive_item(it) for it in data.get("value", [])[:limit]]
        base = self._drive_base(drive_id)
        if folder_id:
            url = f"{base}/items/{folder_id}/children"
        elif path:
            url = f"{base}/root:/{quote(path.strip('/'))}:/children"
        else:
            url = f"{base}/root/children"
        data = api.get(url, params={"$top": limit, "$select": ITEM_SELECT})
        return [_drive_item(it) for it in data.get("value", [])[:limit]]

    def search_files(self, api, query, drive_id=None, limit=25):
        base = self._drive_base(drive_id)
        escaped = quote(query.replace("'", "''"))
        url = f"{base}/root/search(q='{escaped}')"
        data = api.get(url, params={"$top": limit, "$select": ITEM_SELECT})
        return [_drive_item(it) for it in data.get("value", [])[:limit]]

    def read_file(self, api, item_id=None, drive_id=None, path=None, max_chars=20000):
        base = self._drive_base(drive_id)
        if item_id:
            meta_url = f"{base}/items/{item_id}"
            content_url = f"{base}/items/{item_id}/content"
        elif path:
            p = quote(path.strip("/"))
            meta_url = f"{base}/root:/{p}"
            content_url = f"{base}/root:/{p}:/content"
        else:
            raise ValueError("read_file needs item_id or path")
        meta = api.get(meta_url, params={"$select": ITEM_SELECT + ",@microsoft.graph.downloadUrl"})
        info = _drive_item(meta)
        result = {**info, "download_url": meta.get("@microsoft.graph.downloadUrl")}
        if info["type"] == "folder":
            raise ValueError(f"{info['name']!r} is a folder; use list_files to see its contents")
        size = info.get("size") or 0
        if size > MAX_READ_BYTES:
            result.update(body=None, body_truncated=True,
                          note=f"file is {size} bytes; too large to read inline, use download_url")
            return result
        data = api.content(content_url, max_bytes=MAX_READ_BYTES)
        text, handled = extract_text(info["name"] or "", info["mime_type"], data)
        if handled:
            result.update(body=text[:max_chars], body_truncated=len(text) > max_chars)
        else:
            result.update(body=None, note="not a text/Word file; use download_url to fetch the raw file")
        return result
