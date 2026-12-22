"""Background new-mail polling across all accounts."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from email_mcp.accounts import STATE_AUTHENTICATING, STATE_ERROR, STATE_NEEDS_REAUTH, STATE_OK, Account, AccountManager
from email_mcp.oauth import ReauthRequired

if TYPE_CHECKING:
    from email_mcp.archive import Archiver

log = logging.getLogger(__name__)


def _msg_key(m: dict[str, Any]) -> str:
    """A stable identity for a message, resilient to an empty id (scraped mail)."""
    return m.get("id") or f"{m.get('from', '')}|{m.get('subject', '')}|{m.get('date', '')}"


class Poller:
    def __init__(self, manager: AccountManager, interval: int, archiver: Archiver | None = None):
        self.manager = manager
        self.archiver = archiver
        self.interval = interval
        self.paused = False
        self.next_check: float = time.time()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._check_now = False
        self._lock = threading.Lock()
        self._seen: dict[str, set[str]] = {}
        self._new: deque[dict[str, Any]] = deque(maxlen=500)
        self._thread = threading.Thread(target=self._run, name="poller", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def trigger(self) -> None:
        """Request an immediate check of all accounts."""
        self._check_now = True
        self._wake.set()

    def set_interval(self, seconds: int, persist: bool = True) -> None:
        self.interval = max(30, seconds)
        self.next_check = time.time() + self.interval
        # Wake the loop so it re-sleeps for the new interval right away, instead
        # of finishing the old (possibly much longer) sleep first.
        self._wake.set()
        if persist:
            try:
                self.manager.set_pref("poll_interval", self.interval)
            except Exception:  # noqa: BLE001
                log.exception("could not save poll interval")
        log.info("Poll interval set to %ss; next check in %ss", self.interval, self.interval)

    def _run(self) -> None:
        while not self._stop.is_set():
            delay = max(0.0, self.next_check - time.time())
            self._wake.wait(timeout=delay)
            self._wake.clear()
            if self._stop.is_set():
                break
            check_now = self._check_now
            self._check_now = False
            # Woken early only to recompute the schedule (e.g. interval changed):
            # reschedule without checking.
            if not check_now and time.time() < self.next_check:
                continue
            if self.paused and not check_now:
                self.next_check = time.time() + self.interval
                continue
            try:
                self.check()
            except Exception:  # noqa: BLE001
                log.exception("poll cycle failed")
            self.next_check = time.time() + self.interval

    def check(self, account_ref: str | None = None) -> list[dict[str, Any]]:
        """Check accounts now; return messages that are newly seen in this check."""
        found: list[dict[str, Any]] = []
        for account in self.manager.select(account_ref):
            if account.state in (STATE_NEEDS_REAUTH, STATE_AUTHENTICATING):
                continue
            found.extend(self._check_account(account))
        return found

    def _check_account(self, account: Account) -> list[dict[str, Any]]:
        try:
            if self.archiver and self.archiver.supports(account):
                # The archive wants read mail too, so list the whole inbox view.
                inbox = self.manager.inbox_items(account)
                self.archiver.submit(account, inbox)
            else:
                inbox = None
            if inbox is not None and self.manager.mail_scraped(account):
                # Same data a second scrape would return; skip the extra browser run.
                recent = [{k: v for k, v in m.items() if k != "item_ids"}
                          for m in inbox if m.get("unread") in (True, None)][:25]
            else:
                recent = self.manager.mail_summaries(account, unread_only=True, limit=25, query=None)
            account.unread = self.manager.mail_unread_count(account, recent=recent)
        except ReauthRequired:
            return []
        except Exception as exc:  # noqa: BLE001
            account.state, account.state_detail = STATE_ERROR, str(exc)[:200]
            log.error("Check failed for %s: %s", account.display, exc)
            return []
        account.last_check = time.time()
        if account.state == STATE_ERROR:
            account.state, account.state_detail = STATE_OK, ""
        keys = {_msg_key(m) for m in recent}
        new: list[dict[str, Any]] = []
        with self._lock:
            first = account.id not in self._seen
            seen = self._seen.setdefault(account.id, set())
            if not first:
                for m in recent:
                    if _msg_key(m) not in seen:
                        m = {"account_id": account.id, "account": account.label, "account_email": account.email, **m}
                        new.append(m)
                        self._new.append(m)
            seen |= keys
        for m in new:
            subject = (m.get("subject") or "(no subject)").strip()
            sender = (m.get("from") or "unknown").strip()
            log.info("New email on %s (%s) — from %s: %s", account.label, account.email, sender, subject)
        log.debug("Checked %s: %s unread", account.display, account.unread)
        return new

    def drain_new(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._new)
            self._new.clear()
        return items

    def forget(self, account_id: str) -> None:
        with self._lock:
            self._seen.pop(account_id, None)


__all__ = ["Poller", "STATE_OK"]
