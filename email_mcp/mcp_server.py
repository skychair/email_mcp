"""Embedded MCP server (streamable HTTP) exposing mail and calendar tools."""

from __future__ import annotations

import asyncio
import hmac
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from email_mcp.accounts import Account, AccountManager
from email_mcp.archive_search import ArchiveSearch
from email_mcp.config import Settings
from email_mcp.poller import Poller

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
Gives access to several email accounts (Microsoft 365 / Outlook and Google) and
their calendars at once. Call list_accounts first to see which accounts exist.
Tools that take an optional `account` act on all accounts when it is omitted;
`account` may be an account id, label or email address. Message ids are only
unique within an account, so always pass the `account_id` returned with a
message back to get_message / reply_to_email / mark_read. If a tool reports an
account needs re-authentication, ask the user to re-authenticate it in the
email_mcp terminal app.

search_archive finds saved copies of received and sent mail (folder "sent" for
mail the user wrote) and get_archived_message returns one in full. Archive ids
only work with get_archived_message, not with the live-mail tools.

Microsoft 365 accounts also expose files: list_drives and list_sharepoint_sites
find OneDrive and shared document libraries (each gives a drive_id), list_files
and search_files browse them, and read_file returns a file's text. Drive and
item ids are per account, so keep the drive_id/account that a file came from."""


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _tag(account: Account, item: dict[str, Any]) -> dict[str, Any]:
    return {"account_id": account.id, "account": account.label, "account_email": account.email, **item}


class EmailTools:
    """Implementation of the MCP tools (synchronous; called from a worker thread)."""

    def __init__(self, manager: AccountManager, poller: Poller):
        self.manager = manager
        self.poller = poller
        root = manager.settings.archive_dir
        self._archive_search = ArchiveSearch(root) if root else None

    def _archive(self) -> ArchiveSearch:
        if self._archive_search is None:
            raise ValueError("The mail archive is off. Set EMAIL_ARCHIVE_DIR in exports and restart the app.")
        return self._archive_search

    def _fan_out(
        self,
        account: str | None,
        fn: Callable[[Account], list[dict[str, Any]]],
        files_only: bool = False,
    ) -> tuple[list, list]:
        accounts = self.manager.select(account)
        if files_only:
            accounts = [a for a in accounts if self.manager.provider(a).supports_files]
        results: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        if not accounts:
            msg = (
                "No file-capable accounts (OneDrive/SharePoint needs a Microsoft 365 account)."
                if files_only
                else "No accounts configured. Add one in the email_mcp app."
            )
            return results, [{"error": msg}]
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            futures = {pool.submit(fn, a): a for a in accounts}
            for fut, acct in futures.items():
                try:
                    results.extend(_tag(acct, item) for item in fut.result())
                except Exception as exc:  # noqa: BLE001
                    errors.append({"account_id": acct.id, "account": acct.label, "error": str(exc)})
        return results, errors

    def list_accounts(self) -> dict[str, Any]:
        return {"accounts": [a.public() for a in self.manager.list()]}

    def list_messages(self, account, unread_only, limit, query) -> dict[str, Any]:
        limit = max(1, min(limit, 100))

        def run(a: Account):
            return self.manager.mail_summaries(a, unread_only, limit, query)

        msgs, errors = self._fan_out(account, run)
        msgs.sort(key=lambda m: m.get("date", ""), reverse=True)
        return {"messages": msgs, "errors": errors}

    def get_message(self, account, message_id, max_chars) -> dict[str, Any]:
        a = self.manager.get(account)
        return _tag(a, self.manager.mail_message(a, message_id, max_chars))

    def search_archive(self, account, folder, query, since, until, limit) -> dict[str, Any]:
        archive, limit = self._archive(), max(1, min(limit, 100))
        msgs, errors = self._fan_out(account, lambda a: archive.search(a, folder, query, since, until, limit))
        msgs.sort(key=lambda m: m["date"], reverse=True)
        return {"messages": msgs[:limit], "errors": errors}

    def get_archived_message(self, account, message_id, max_chars) -> dict[str, Any]:
        a = self.manager.get(account)
        return _tag(a, self._archive().get(a, message_id, max_chars))

    def send_email(self, account, to, subject, body, cc, bcc) -> dict[str, Any]:
        a = self.manager.get(account)
        self.manager.require_mail_write(a)
        res = self.manager.provider(a).send_message(self.manager.api(a, "mail_send"), to, subject, body, cc, bcc)
        log.info("MCP: sent email from %s to %s: %s", a.label, ", ".join(to), subject)
        return _tag(a, res)

    def reply_to_email(self, account, message_id, body, reply_all) -> dict[str, Any]:
        a = self.manager.get(account)
        self.manager.require_mail_write(a)
        res = self.manager.provider(a).reply(self.manager.api(a, "mail_send"), message_id, body, reply_all)
        log.info("MCP: replied from %s to message %s", a.label, message_id)
        return _tag(a, res)

    def mark_read(self, account, message_id, read) -> dict[str, Any]:
        a = self.manager.get(account)
        self.manager.require_mail_write(a)
        return _tag(a, self.manager.provider(a).set_read(self.manager.api(a, "mail"), message_id, read))

    def check_new_mail(self, account) -> dict[str, Any]:
        self.poller.check(account)
        new = self.poller.drain_new()
        if account:
            acct = self.manager.get(account)
            new = [m for m in new if m["account_id"] == acct.id]
        return {
            "new_messages": new,
            "accounts": [a.public() for a in self.manager.select(account)],
        }

    def list_events(self, account, days_back, days_ahead, start, end, limit) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        start_dt = _parse_dt(start) if start else now - timedelta(days=days_back)
        end_dt = _parse_dt(end) if end else now + timedelta(days=days_ahead)

        def run(a: Account):
            return self.manager.provider(a).list_events(self.manager.api(a, "calendar"), start_dt, end_dt, limit)

        events, errors = self._fan_out(account, run)
        events.sort(key=lambda e: e.get("start") or "")
        return {"start": start_dt.isoformat(), "end": end_dt.isoformat(), "events": events, "errors": errors}

    def create_event(self, account, subject, start, end, timezone_name, location, body, attendees) -> dict[str, Any]:
        a = self.manager.get(account)
        res = self.manager.provider(a).create_event(
            self.manager.api(a, "calendar_write"), subject, start, end, timezone_name, location, body, attendees
        )
        log.info("MCP: created event '%s' on %s", subject, a.label)
        return _tag(a, res)

    # -------------------------------------------------------------- files
    def _file_account(self, account: str) -> Account:
        a = self.manager.get(account)
        if not self.manager.provider(a).supports_files:
            raise ValueError(f"{a.label} is a {a.provider} account; file access needs a Microsoft 365 account")
        return a

    def list_drives(self, account) -> dict[str, Any]:
        def run(a: Account):
            return self.manager.provider(a).list_drives(self.manager.file_api(a))

        drives, errors = self._fan_out(account, run, files_only=True)
        return {"drives": drives, "errors": errors}

    def list_sharepoint_sites(self, account, query) -> dict[str, Any]:
        def run(a: Account):
            return self.manager.provider(a).list_sites(self.manager.file_api(a), query)

        sites, errors = self._fan_out(account, run, files_only=True)
        return {"sites": sites, "errors": errors}

    def list_files(self, account, drive_id, folder_id, path, limit) -> dict[str, Any]:
        limit = max(1, min(limit, 200))
        specific = bool(drive_id or folder_id or path)
        if specific and not account:
            return {"files": [], "errors": [{"error": "Specify an account when drive_id, folder_id or path is given."}]}

        def run(a: Account):
            return self.manager.provider(a).list_files(self.manager.file_api(a), drive_id, folder_id, path, limit)

        files, errors = self._fan_out(account, run, files_only=True)
        files.sort(key=lambda f: (f.get("type") != "folder", (f.get("name") or "").lower()))
        return {"files": files, "errors": errors}

    def search_files(self, account, query, drive_id, limit) -> dict[str, Any]:
        limit = max(1, min(limit, 100))
        if drive_id and not account:
            return {"files": [], "errors": [{"error": "Specify an account when drive_id is given."}]}

        def run(a: Account):
            return self.manager.provider(a).search_files(self.manager.file_api(a), query, drive_id, limit)

        files, errors = self._fan_out(account, run, files_only=True)
        return {"files": files, "errors": errors}

    def read_file(self, account, item_id, drive_id, path, max_chars) -> dict[str, Any]:
        a = self._file_account(account)
        res = self.manager.provider(a).read_file(self.manager.file_api(a), item_id, drive_id, path, max_chars)
        log.info("MCP: read file %s from %s", res.get("name") or item_id or path, a.label)
        return _tag(a, res)


def build_server(manager: AccountManager, poller: Poller) -> MCPServer:
    tools = EmailTools(manager, poller)
    mcp = MCPServer(name="email-mcp", instructions=INSTRUCTIONS)

    async def call(fn: Callable[..., Any], *args: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args)
        except Exception as exc:  # noqa: BLE001
            # Expected failures (unknown account, API error, re-auth needed) are
            # reported to the model with their message instead of a generic crash.
            log.warning("MCP tool %s failed: %s", getattr(fn, "__name__", fn), exc)
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    async def list_accounts() -> dict[str, Any]:
        """List configured email accounts with provider, email, auth state and unread count."""
        return await call(tools.list_accounts)

    @mcp.tool()
    async def list_messages(
        account: str | None = None,
        unread_only: bool = False,
        limit: int = 20,
        query: str | None = None,
    ) -> dict[str, Any]:
        """List recent inbox messages across all accounts (or one), newest first.

        query is passed to the provider's search (Gmail search syntax for Google,
        KQL for Microsoft 365) and searches all folders. limit is per account.
        """
        return await call(tools.list_messages, account, unread_only, limit, query)

    @mcp.tool()
    async def get_message(account: str, message_id: str, max_chars: int = 20000) -> dict[str, Any]:
        """Get the full text body, headers and attachment list of one message."""
        return await call(tools.get_message, account, message_id, max_chars)

    @mcp.tool()
    async def search_archive(
        query: str | None = None,
        folder: str = "all",
        account: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search saved copies of received and sent mail, newest first.

        folder is "inbox", "sent" (mail the user sent) or "all". query matches
        messages containing every word, in the sender, recipients, subject, body
        or attachment names; omit it to list the latest. since and until are ISO
        dates (UTC, until included). Read a result with get_archived_message,
        passing its account_id and id.
        """
        return await call(tools.search_archive, account, folder, query, since, until, limit)

    @mcp.tool()
    async def get_archived_message(account: str, message_id: str, max_chars: int = 20000) -> dict[str, Any]:
        """Get the full text, headers and attachment list of a search_archive result."""
        return await call(tools.get_archived_message, account, message_id, max_chars)

    @mcp.tool()
    async def send_email(
        account: str,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send a plain-text email from the given account."""
        return await call(tools.send_email, account, to, subject, body, cc, bcc)

    @mcp.tool()
    async def reply_to_email(account: str, message_id: str, body: str, reply_all: bool = False) -> dict[str, Any]:
        """Reply (or reply-all) to a message in the given account with a plain-text body."""
        return await call(tools.reply_to_email, account, message_id, body, reply_all)

    @mcp.tool()
    async def mark_read(account: str, message_id: str, read: bool = True) -> dict[str, Any]:
        """Mark a message as read (or unread with read=false)."""
        return await call(tools.mark_read, account, message_id, read)

    @mcp.tool()
    async def check_new_mail(account: str | None = None) -> dict[str, Any]:
        """Poll accounts now and return messages that arrived since the previous check.

        The first check after the app starts only records the current inbox, so
        use list_messages(unread_only=true) to see mail that was already waiting.
        """
        return await call(tools.check_new_mail, account)

    @mcp.tool()
    async def list_events(
        account: str | None = None,
        days_back: int = 0,
        days_ahead: int = 7,
        start: str | None = None,
        end: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List calendar events across all accounts (or one). Times are returned in UTC.

        Either give start/end as ISO 8601 datetimes, or a window relative to now
        with days_back/days_ahead.
        """
        return await call(tools.list_events, account, days_back, days_ahead, start, end, limit)

    @mcp.tool()
    async def create_event(
        account: str,
        subject: str,
        start: str,
        end: str,
        timezone: str = "UTC",
        location: str | None = None,
        body: str | None = None,
        attendees: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a calendar event. start/end are local ISO datetimes (e.g. 2026-12-01T15:00:00)
        in the IANA `timezone` (e.g. America/New_York). Attendees receive invitations."""
        return await call(tools.create_event, account, subject, start, end, timezone, location, body, attendees)

    # --- Files: OneDrive and SharePoint document libraries (Microsoft 365) ----
    @mcp.tool()
    async def list_drives(account: str | None = None) -> dict[str, Any]:
        """List the OneDrive(s) available to each Microsoft 365 account.

        Returns a `drive_id` for each drive; pass it to list_files / search_files /
        read_file. For SharePoint / shared team libraries use list_sharepoint_sites.
        Google accounts are skipped.
        """
        return await call(tools.list_drives, account)

    @mcp.tool()
    async def list_sharepoint_sites(account: str | None = None, query: str | None = None) -> dict[str, Any]:
        """Find SharePoint sites and their shared document libraries (Microsoft 365).

        `query` filters sites by name (omit to list sites you follow). Each site
        lists its libraries with a `drive_id` to use with list_files / read_file.
        """
        return await call(tools.list_sharepoint_sites, account, query)

    @mcp.tool()
    async def list_files(
        account: str | None = None,
        drive_id: str | None = None,
        folder_id: str | None = None,
        path: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List files and folders in OneDrive or a SharePoint library (Microsoft 365).

        With no arguments, lists the root of each account's OneDrive. Narrow with
        `drive_id` (from list_drives / list_sharepoint_sites) and then either
        `folder_id` (a folder's id) or `path` (e.g. "Documents/Reports"). Use
        drive_id="shared" for files other people have shared with the account.
        Folders sort first. An account is required when drive_id/folder_id/path is set.
        """
        return await call(tools.list_files, account, drive_id, folder_id, path, limit)

    @mcp.tool()
    async def search_files(
        account: str | None = None, query: str = "", drive_id: str | None = None, limit: int = 25
    ) -> dict[str, Any]:
        """Search file names and contents in OneDrive or a SharePoint library (Microsoft 365).

        Searches each account's OneDrive by default; pass `drive_id` (with an
        `account`) to search one specific drive/library instead.
        """
        return await call(tools.search_files, account, query, drive_id, limit)

    @mcp.tool()
    async def read_file(
        account: str,
        item_id: str | None = None,
        drive_id: str | None = None,
        path: str | None = None,
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        """Read a file's text from OneDrive or a SharePoint library (Microsoft 365).

        Identify the file by `item_id` (from list_files / search_files, with its
        `drive_id`) or by `path` within a drive (e.g. "Documents/notes.txt").
        Text and Word (.docx) files are returned as `body`; other types return a
        `download_url` instead. Large files are not read inline.
        """
        return await call(tools.read_file, account, item_id, drive_id, path, max_chars)

    return mcp


class BearerAuthMiddleware:
    """Minimal ASGI middleware requiring ``Authorization: Bearer <token>``."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope.get("headers", [])).get(b"authorization", b"")
            if not hmac.compare_digest(auth, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await self.app(scope, receive, send)


class McpServerThread(threading.Thread):
    def __init__(self, settings: Settings, manager: AccountManager, poller: Poller):
        super().__init__(name="mcp-server", daemon=True)
        self.settings = settings
        app = build_server(manager, poller).streamable_http_app(host=settings.mcp_host)
        if settings.mcp_auth_token:
            app = BearerAuthMiddleware(app, settings.mcp_auth_token)
        config = uvicorn.Config(
            app,
            host=settings.mcp_host,
            port=settings.mcp_port,
            log_config=None,
            log_level="warning",
            lifespan="on",
        )
        self.server = uvicorn.Server(config)
        self.error: str | None = None

    @property
    def running(self) -> bool:
        return self.is_alive() and self.server.started

    def run(self) -> None:
        try:
            self.server.run()
        except SystemExit:
            self.error = f"could not bind {self.settings.mcp_host}:{self.settings.mcp_port}"
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
        if self.error or not self.server.started:
            self.error = self.error or f"could not start on {self.settings.mcp_host}:{self.settings.mcp_port}"
            log.error("MCP server stopped: %s", self.error)

    def stop(self) -> None:
        self.server.should_exit = True
