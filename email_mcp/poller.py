"""Background new-mail polling across all accounts."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any

from email_mcp.accounts import STATE_AUTHENTICATING, STATE_ERROR, STATE_NEEDS_REAUTH, STATE_OK, Account, AccountManager
from email_mcp.oauth import ReauthRequired

log = logging.getLogger(__name__)


class Poller:
    def __init__(self, manager: AccountManager, interval: int):
        self.manager = manager
        self.interval = interval
        self.paused = False
        self.next_check: float = time.time()
        self._wake = threading.Event()
        self._stop = threading.Event()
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
        self._wake.set()

    def set_interval(self, seconds: int) -> None:
        self.interval = max(30, seconds)
        self.next_check = time.time() + self.interval
        log.info("Poll interval set to %ss", self.interval)

    def _run(self) -> None:
        while not self._stop.is_set():
            delay = max(0.0, self.next_check - time.time())
            woke = self._wake.wait(timeout=delay)
            self._wake.clear()
            if self._stop.is_set():
                break
            if self.paused and not woke:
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
        provider = self.manager.provider(account)
        try:
            api = self.manager.api(account, "mail")
            account.unread = provider.unread_count(api)
            recent = provider.list_messages(api, unread_only=True, limit=25)
        except ReauthRequired as exc:
            # Browser sessions whose token has no mail scope report this; don't
            # spam it as an error or keep retrying the mail check every cycle.
            if account.browser_session and "does not include" in str(exc):
                account.state, account.state_detail = STATE_OK, "mail not available on this browser session"
            return []
        except Exception as exc:  # noqa: BLE001
            account.state, account.state_detail = STATE_ERROR, str(exc)[:200]
            log.error("Check failed for %s: %s", account.display, exc)
            return []
        account.last_check = time.time()
        if account.state == STATE_ERROR:
            account.state, account.state_detail = STATE_OK, ""
        ids = {m["id"] for m in recent}
        new: list[dict[str, Any]] = []
        with self._lock:
            first = account.id not in self._seen
            seen = self._seen.setdefault(account.id, set())
            if not first:
                for m in recent:
                    if m["id"] not in seen:
                        m = {"account_id": account.id, "account": account.label, "account_email": account.email, **m}
                        new.append(m)
                        self._new.append(m)
            seen |= ids
        for m in new:
            log.info("New mail [%s] from %s: %s", account.label, m["from"], m["subject"])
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
