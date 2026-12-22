"""Search and read the .eml archive written by ``email_mcp.archive``."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from email_mcp import eml
from email_mcp.accounts import Account
from email_mcp.archive import SENT_DIR, account_dirname

log = logging.getLogger(__name__)

FOLDERS = ("inbox", "sent")


def _day(value: str, end: bool = False) -> datetime:
    """Parse an ISO date or time; a bare date used as an end includes that day."""
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if end and len(value.strip()) == 10:
        dt += timedelta(days=1)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class ArchiveSearch:
    def __init__(self, root: Path):
        self.root = root
        # Archived files never change, so each is parsed once and kept as text.
        self._cache: dict[Path, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def _entries(self, account: Account, folder: str) -> list[dict[str, Any]]:
        directory = self.root / account_dirname(account)
        if folder == "sent":
            directory = directory / SENT_DIR
        out = []
        for path in directory.glob("*.eml"):
            try:
                mtime = path.stat().st_mtime
                hit = self._cache.get(path)
                if hit is None or hit[0] != mtime:
                    hit = (mtime, self._read(path, folder))
                    self._cache[path] = hit
                out.append(hit[1])
            except Exception as exc:  # noqa: BLE001 - one bad file must not hide the rest
                log.warning("Cannot read archived message %s: %s", path.name, exc)
        return out

    @staticmethod
    def _read(path: Path, folder: str) -> dict[str, Any]:
        msg = eml.parse(path.read_bytes())
        entry = eml.content(msg, max_chars=1_000_000)
        date = eml.message_date(msg) or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        entry.update(id=path.stem.rsplit("_", 1)[-1], folder=folder, date=date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     _date=date)
        entry["_text"] = "\n".join(
            [entry[k] for k in ("from", "to", "cc", "subject", "body")]
            + [a["filename"] for a in entry["attachments"]]).casefold()
        return entry

    def search(self, account: Account, folder: str = "all", query: str | None = None, since: str | None = None,
               until: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Messages containing every word of ``query``, newest first."""
        if folder not in (*FOLDERS, "all"):
            raise ValueError(f"folder must be 'inbox', 'sent' or 'all', not {folder!r}")
        words = (query or "").casefold().split()
        start, end = _day(since) if since else None, _day(until, end=True) if until else None
        with self._lock:
            entries = [e for f in (FOLDERS if folder == "all" else (folder,)) for e in self._entries(account, f)]
        hits = [e for e in entries if all(w in e["_text"] for w in words)
                and (start is None or e["_date"] >= start) and (end is None or e["_date"] < end)]
        hits.sort(key=lambda e: e["_date"], reverse=True)
        return [{**{k: e[k] for k in ("id", "folder", "from", "to", "cc", "subject", "date")},
                 "snippet": " ".join(e["body"][:400].split())[:200],
                 "attachments": [a["filename"] for a in e["attachments"]]} for e in hits[:limit]]

    def get(self, account: Account, message_id: str, max_chars: int) -> dict[str, Any]:
        with self._lock:
            entry = next((e for f in FOLDERS for e in self._entries(account, f) if e["id"] == message_id), None)
        if entry is None:
            raise ValueError(f"no archived message {message_id} for {account.label}")
        result = {k: v for k, v in entry.items() if not k.startswith("_")}
        result["body"] = entry["body"][:max_chars]
        result["body_truncated"] = entry["body_truncated"] or len(entry["body"]) > max_chars
        return result
