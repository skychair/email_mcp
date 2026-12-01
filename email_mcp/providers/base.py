"""Provider interface shared by Google and Microsoft 365."""

from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from email_mcp.config import Settings
from email_mcp.oauth import OAuthConfig

if TYPE_CHECKING:
    from email_mcp.accounts import AccountApi


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def html_to_text(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Provider(ABC):
    key: str = ""
    display_name: str = ""

    @abstractmethod
    def is_configured(self, settings: Settings) -> bool: ...

    @abstractmethod
    def config_hint(self) -> str: ...

    @abstractmethod
    def oauth_config(self, settings: Settings) -> OAuthConfig: ...

    @abstractmethod
    def identity(self, api: "AccountApi") -> str:
        """Return the email address for the authenticated user."""

    @abstractmethod
    def unread_count(self, api: "AccountApi") -> int: ...

    @abstractmethod
    def list_messages(
        self, api: "AccountApi", unread_only: bool = False, limit: int = 20, query: str | None = None
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def get_message(self, api: "AccountApi", message_id: str, max_chars: int = 20000) -> dict[str, Any]: ...

    @abstractmethod
    def send_message(
        self,
        api: "AccountApi",
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def reply(self, api: "AccountApi", message_id: str, body: str, reply_all: bool = False) -> dict[str, Any]: ...

    @abstractmethod
    def set_read(self, api: "AccountApi", message_id: str, read: bool = True) -> dict[str, Any]: ...

    @abstractmethod
    def list_events(
        self, api: "AccountApi", start: datetime, end: datetime, limit: int = 50
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def create_event(
        self,
        api: "AccountApi",
        subject: str,
        start: str,
        end: str,
        tz: str = "UTC",
        location: str | None = None,
        body: str | None = None,
        attendees: list[str] | None = None,
    ) -> dict[str, Any]: ...
