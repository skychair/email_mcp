"""Archive inbox and sent mail as .eml files, one directory per account.

Inbox mail is saved in the account's directory and sent mail in ``Sent`` below it.

Every poll hands the current inbox listing to the archiver, which downloads
whatever is not on disk yet through Outlook on the web ("Download as EML", see
``GraphTokenBroker.download_messages``). Each file name ends in a hash of the
message's id, so the directory itself records what has been archived: there is
no index to get out of step, and mail that arrived while the app was not running
is picked up by the next poll.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from email_mcp import eml
from email_mcp.accounts import STATE_AUTHENTICATING, STATE_NEEDS_REAUTH, Account, AccountManager

log = logging.getLogger(__name__)

# Downloads per browser session. The session holds the account's browser profile,
# so keep it short enough that mail checks and file tools get a turn in between.
BATCH_SIZE = 25
# Give up on a message after this many failures, until the app restarts.
MAX_ATTEMPTS = 3
SENT_DIR = "Sent"


def account_dirname(account: Account) -> str:
    """Directory name for an account: its label, made safe for a file system."""
    safe = re.sub(r"[^\w.@ -]+", "_", account.label).strip(" .")
    # Two labels can sanitise to the same name; the id keeps them apart.
    return safe if safe == account.label else f"{safe}-{account.id}".lstrip("-")


def wanted_items(messages: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Map archive key -> what to open, for every individual message listed."""
    wanted: dict[str, dict[str, str]] = {}
    for m in messages:
        if not m.get("date"):
            continue  # not a received message (e.g. noise in scraped data)
        subject = m.get("subject") or "(no subject)"
        if "item_ids" not in m:  # Graph listing: the id is the message itself
            items = [m["id"]] if m.get("id") else []
        else:
            items = m["item_ids"]
        for item_id in items:
            wanted[_key(item_id)] = {"item_id": item_id, "subject": subject}
        if not items:
            log.debug("No message id for %r; it cannot be archived", subject)
    return wanted


def _key(identity: str) -> str:
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def eml_filename(path: Path, key: str) -> str:
    """``<timestamp>_<subject>_<key>.eml`` from the file's headers; raises if not an email.

    The timestamp is the message's date in UTC, so a thread sorts in order, or the
    time of download when the message has no usable date.
    """
    headers = eml.parse(path.read_bytes())
    date = eml.message_date(headers) or datetime.now(timezone.utc)
    try:
        subject = str(headers["Subject"] or "")
    except Exception:  # noqa: BLE001
        subject = ""
    # Bytes, not characters: file names are limited to 255 bytes.
    slug = re.sub(r"[^\w.-]+", "_", subject).strip("_.").encode()[:120].decode(errors="ignore")
    return f"{date:%Y-%m-%d_%H%M%S}_{slug or 'no_subject'}_{key}.eml"


def _archived(directory: Path) -> set[str]:
    return {p.stem.rsplit("_", 1)[-1] for p in directory.glob("*.eml")}


class Archiver:
    def __init__(self, manager: AccountManager, root: Path):
        self.manager = manager
        self.root = root
        self._pending: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._attempts: dict[tuple[str, str], int] = {}
        self._last_error: dict[str, str] = {}
        self._unsupported: set[str] = set()
        self._thread = threading.Thread(target=self._run, name="archiver", daemon=True)

    def start(self) -> None:
        for account in self.manager.list():
            if self.supports(account):
                try:
                    self.directory(account)
                except OSError as exc:
                    log.error("Cannot create archive directory for %s: %s", account.label, exc)
        log.info("Archiving mail to %s", self.root)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def join(self, timeout: float) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout)

    def supports(self, account: Account) -> bool:
        if account.provider == "m365":
            return True
        if account.id not in self._unsupported:
            self._unsupported.add(account.id)
            log.warning("%s: archiving is only available for Microsoft 365 / Outlook accounts", account.label)
        return False

    def directory(self, account: Account, sent: bool = False) -> Path:
        path = self.root / account_dirname(account)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if sent:
            path = path / SENT_DIR
            path.mkdir(exist_ok=True, mode=0o700)
        return path

    def submit(self, account: Account, messages: list[dict[str, Any]]) -> None:
        """Queue an inbox listing; returns at once, downloads run on the archive thread."""
        with self._lock:
            self._pending[account.id] = messages
        self._wake.set()

    # ------------------------------------------------------------ worker
    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait()
            self._wake.clear()
            while not self._stop.is_set():
                with self._lock:
                    if not self._pending:
                        break
                    account_id = next(iter(self._pending))
                    messages = self._pending.pop(account_id)
                account = next((a for a in self.manager.list() if a.id == account_id), None)
                if account is None:
                    continue
                if self._attempt(account, "inbox", lambda: self.archive(account, messages)):
                    self._attempt(account, "sent mail", lambda: self.archive_sent(account, messages))

    def _attempt(self, account: Account, what: str, action: Callable[[], Any]) -> bool:
        key = f"{account.id}:{what}"
        try:
            action()
        except Exception as exc:  # noqa: BLE001
            # The next poll retries; don't repeat the same line each time.
            if self._last_error.get(key) != str(exc):
                self._last_error[key] = str(exc)
                log.error("Archiving %s of %s failed: %s", what, account.label, exc)
            return False
        self._last_error.pop(key, None)
        return True

    def _interrupted(self, account: Account) -> bool:
        return self._stop.is_set() or account.state in (STATE_AUTHENTICATING, STATE_NEEDS_REAUTH)

    def archive_sent(self, account: Account, inbox: list[dict[str, Any]]) -> int:
        """Archive the Sent Items folder; ``inbox`` is the current inbox listing."""
        if self._interrupted(account):
            return 0
        wanted = self._missing(account, self.manager.sent_items(account), self.directory(account, sent=True))
        if self.manager.mail_scraped(account) and wanted:
            # Outlook may load inbox mail too while it opens Sent Items. Ids are
            # unique to a folder, so whatever the inbox has is not sent mail.
            received = set(wanted_items(inbox)) | _archived(self.directory(account))
            if set(wanted) - received:
                # List the inbox again for mail that arrived in the meantime.
                received |= set(wanted_items(self.manager.inbox_items(account, limit=1000)))
            wanted = {k: v for k, v in wanted.items() if k not in received}
        return self._download(account, wanted, self.directory(account, sent=True))

    def archive(self, account: Account, messages: list[dict[str, Any]]) -> int:
        """Download every listed message that is not on disk yet; return how many."""
        directory = self.directory(account)
        return self._download(account, self._missing(account, messages, directory), directory)

    def _missing(self, account: Account, messages: list[dict[str, Any]], directory: Path) -> dict[str, dict[str, str]]:
        have = _archived(directory)
        return {key: item for key, item in wanted_items(messages).items()
                if key not in have and self._attempts.get((account.id, key), 0) < MAX_ATTEMPTS}

    def _download(self, account: Account, wanted: dict[str, dict[str, str]], directory: Path) -> int:
        todo = [{"key": key, **item} for key, item in wanted.items()]
        saved = 0

        def on_file(item: dict[str, str], tmp: Path) -> None:
            nonlocal saved
            name = eml_filename(tmp, item["key"])
            os.chmod(tmp, 0o600)
            os.replace(tmp, directory / name)
            saved += 1

        def on_error(item: dict[str, str], error: str) -> None:
            attempt = (account.id, item["key"])
            self._attempts[attempt] = self._attempts.get(attempt, 0) + 1
            log.warning("%s: could not archive %r (attempt %d of %d): %s", account.label, item["subject"],
                        self._attempts[attempt], MAX_ATTEMPTS, error)

        try:
            for i in range(0, len(todo), BATCH_SIZE):
                if self._interrupted(account):
                    break
                self.manager.broker.download_messages(
                    account, todo[i:i + BATCH_SIZE], directory, on_file, on_error,
                    lambda: self._interrupted(account))
        finally:
            if saved:
                log.info("Archived %d message(s) from %s to %s", saved, account.label, directory)
        return saved
