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


# Extensions we return as decoded text when reading a file.
TEXT_EXTENSIONS = {
    "txt", "text", "md", "markdown", "rst", "csv", "tsv", "json", "jsonl", "log",
    "xml", "yaml", "yml", "ini", "cfg", "conf", "toml", "properties", "env",
    "html", "htm", "css", "py", "js", "mjs", "ts", "tsx", "jsx", "java", "kt",
    "c", "h", "cpp", "hpp", "cc", "cs", "go", "rs", "rb", "php", "swift", "sh",
    "bash", "zsh", "ps1", "sql", "r", "pl", "lua", "vue", "svelte", "gradle",
}
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _docx_text(data: bytes) -> str:
    """Extract visible text from a .docx (an OOXML zip) using only the stdlib."""
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError, OSError):
        return ""
    xml = re.sub(r"(?i)</w:p>", "\n", xml)
    xml = re.sub(r"(?i)<w:tab[ /]", "\t", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(xml)).strip()


def extract_text(name: str, mime: str, data: bytes) -> tuple[str, bool]:
    """Return (text, handled). handled is False for formats we can't read as text."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    mime = (mime or "").lower()
    if ext == "docx" or mime == DOCX_MIME:
        text = _docx_text(data)
        return text, bool(text)
    is_text = (
        ext in TEXT_EXTENSIONS
        or mime.startswith("text/")
        or mime in ("application/json", "application/xml", "application/javascript")
        or mime.endswith("+xml")
        or mime.endswith("+json")
    )
    if is_text:
        text = data.decode("utf-8", errors="replace")
        if ext in ("html", "htm") or mime == "text/html":
            text = html_to_text(text)
        return text, True
    return "", False


class FilesNotSupported(Exception):
    """Raised when a provider has no file/drive access."""


class Provider(ABC):
    key: str = ""
    display_name: str = ""
    supports_files: bool = False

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

    # ------------------------------------------------------------------ files
    # Default: not supported. Providers with file access (Microsoft 365) override.
    def _no_files(self) -> "list[dict[str, Any]]":
        raise FilesNotSupported(f"{self.display_name} does not support file access")

    def list_drives(self, api: "AccountApi") -> list[dict[str, Any]]:
        return self._no_files()

    def list_sites(self, api: "AccountApi", query: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        return self._no_files()

    def list_files(
        self,
        api: "AccountApi",
        drive_id: str | None = None,
        folder_id: str | None = None,
        path: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self._no_files()

    def search_files(
        self, api: "AccountApi", query: str, drive_id: str | None = None, limit: int = 25
    ) -> list[dict[str, Any]]:
        return self._no_files()

    def read_file(
        self,
        api: "AccountApi",
        item_id: str | None = None,
        drive_id: str | None = None,
        path: str | None = None,
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        self._no_files()
        return {}
