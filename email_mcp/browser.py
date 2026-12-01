"""Capture Microsoft Graph tokens from a user's authenticated browser session.

Reading mail / calendar / OneDrive / SharePoint through Microsoft Graph normally
needs delegated scopes that many tenants gate behind admin approval. This module
avoids that entirely: it reuses the browser profile the user already signed into
(per account, under ``profiles_dir``) to load Microsoft's own web apps and grabs
the Graph access tokens those apps use. Those tokens come from Microsoft
first-party clients that are pre-consented in every tenant, so no admin approval
and no extra consent is involved — it is exactly the access the user already has.

Different web apps mint tokens with different scopes (office.com's home page has
Files/Sites but not Mail; Outlook on the web has Mail/Calendars), so tokens are
kept in a small per-account pool and selected by the scope a call needs.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from collections import defaultdict
from pathlib import Path

from email_mcp.config import Settings

log = logging.getLogger(__name__)

# Which Microsoft web app to load to obtain a token for each capability, and the
# Graph scopes that satisfy it.
CAPABILITY_SCOPES: dict[str, set[str]] = {
    "mail": {"Mail.Read", "Mail.ReadWrite"},
    "mail_send": {"Mail.Send", "Mail.ReadWrite"},
    "calendar": {"Calendars.Read", "Calendars.ReadWrite"},
    "calendar_write": {"Calendars.ReadWrite"},
    "files": {"Files.Read.All", "Files.ReadWrite.All", "Sites.Read.All", "Sites.ReadWrite.All"},
    "any": set(),
}
CAPABILITY_URLS: dict[str, tuple[str, ...]] = {
    "mail": ("https://outlook.office.com/mail/",),
    "mail_send": ("https://outlook.office.com/mail/",),
    "calendar": ("https://outlook.office.com/calendar/view/week",),
    "calendar_write": ("https://outlook.office.com/calendar/view/week",),
    "files": ("https://www.office.com/?auth=2", "https://www.office.com/launch/onedrive"),
    "any": ("https://www.office.com/?auth=2", "https://outlook.office.com/mail/"),
}
# URLs loaded during the interactive sign-in, to pre-fill the pool with tokens
# for every capability in one go.
LOGIN_URLS = (
    "https://outlook.office.com/mail/",
    "https://www.office.com/?auth=2",
    "https://outlook.office.com/calendar/view/week",
)


class BrowserAuthError(Exception):
    """The browser session could not provide a (suitable) token."""


def _b64json(segment: str) -> dict:
    segment += "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(segment))


def jwt_expiry(token: str) -> float | None:
    try:
        return float(_b64json(token.split(".")[1])["exp"])
    except Exception:  # noqa: BLE001
        return None


def jwt_scopes(token: str) -> list[str]:
    try:
        return str(_b64json(token.split(".")[1]).get("scp", "")).split()
    except Exception:  # noqa: BLE001
        return []


class _Token:
    __slots__ = ("value", "scopes", "expiry")

    def __init__(self, value: str):
        self.value = value
        self.scopes = set(jwt_scopes(value))
        self.expiry = jwt_expiry(value) or (time.time() + 1800)

    def valid(self) -> bool:
        return self.expiry - 120 > time.time()


class GraphTokenBroker:
    def __init__(self, settings: Settings, match_host: str = "graph.microsoft.com", dwell: float = 5.0):
        self.settings = settings
        self.match_host = match_host
        self.dwell = dwell
        self._pool: dict[str, list[_Token]] = defaultdict(list)
        self._pool_lock = threading.Lock()
        self._account_locks: dict[str, threading.Lock] = {}
        self._locks_lock = threading.Lock()

    # ---------------------------------------------------------------- public
    def get_token(self, account, capability: str = "any") -> str:
        wanted = CAPABILITY_SCOPES.get(capability, set())
        hit = self._pick(account.id, wanted)
        if hit:
            return hit
        with self._account_lock(account.id):
            hit = self._pick(account.id, wanted)  # another thread may have filled it
            if hit:
                return hit
            profile = self.settings.profiles_dir / account.id
            if not profile.exists():
                raise BrowserAuthError(
                    f"{account.label}: no saved browser session yet — add or re-authenticate the account first"
                )
            tokens = self._capture(profile, CAPABILITY_URLS.get(capability, LOGIN_URLS),
                                   headless=True, timeout=self.settings.auth_timeout // 3 or 40, label=account.label)
            self._add(account.id, tokens)
        hit = self._pick(account.id, wanted)
        if hit:
            return hit
        raise BrowserAuthError(
            f"{account.label}: your browser session's token does not include {capability} access. "
            f"Available: {', '.join(sorted(self.capabilities(account.id))) or 'none'}."
        )

    def login_interactive(self, profile_dir: Path, timeout: int, label: str = "account") -> None:
        """Open a visible browser for the user to sign in, filling the token pool."""
        with self._account_lock(profile_dir.name):
            tokens = self._capture(profile_dir, LOGIN_URLS, headless=False, timeout=timeout, label=label,
                                   interactive=True)
            self._add(profile_dir.name, tokens)
        caps = self.capabilities(profile_dir.name)
        log.info("%s browser session grants: mail=%s calendar=%s files=%s send=%s",
                 label, _yn("mail", caps), _yn("calendar", caps), _yn("files", caps), _yn("mail_send", caps))

    def capabilities(self, account_id: str) -> set[str]:
        with self._pool_lock:
            scopes: set[str] = set()
            for t in self._pool.get(account_id, []):
                if t.valid():
                    scopes |= t.scopes
        return {cap for cap, need in CAPABILITY_SCOPES.items() if cap != "any" and scopes & need}

    def invalidate(self, account_id: str) -> None:
        with self._pool_lock:
            self._pool.pop(account_id, None)

    # --------------------------------------------------------------- helpers
    def _account_lock(self, account_id: str) -> threading.Lock:
        with self._locks_lock:
            return self._account_locks.setdefault(account_id, threading.Lock())

    def _pick(self, account_id: str, wanted: set[str]) -> str | None:
        with self._pool_lock:
            tokens = [t for t in self._pool.get(account_id, []) if t.valid()]
            self._pool[account_id] = tokens
            candidates = [t for t in tokens if not wanted or (t.scopes & wanted)]
            if not candidates:
                return None
            # Prefer the token with the most scopes (richest access).
            return max(candidates, key=lambda t: len(t.scopes)).value

    def _add(self, account_id: str, tokens: list[_Token]) -> None:
        with self._pool_lock:
            have = {t.value for t in self._pool[account_id]}
            self._pool[account_id].extend(t for t in tokens if t.value not in have)

    def _capture(
        self,
        profile_dir: Path,
        urls: tuple[str, ...],
        headless: bool,
        timeout: float,
        label: str = "account",
        interactive: bool = False,
    ) -> list[_Token]:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright

        profile_dir.mkdir(parents=True, exist_ok=True)
        collected: dict[str, _Token] = {}

        def on_request(request) -> None:
            if self.match_host not in request.url:
                return
            auth = (request.headers or {}).get("authorization", "")
            if auth[:7].lower() == "bearer ":
                tok = auth[7:]
                if tok not in collected:
                    collected[tok] = _Token(tok)

        launch_kwargs = dict(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        if not headless:
            launch_kwargs["no_viewport"] = True
        if self.settings.browser_channel:
            launch_kwargs["channel"] = self.settings.browser_channel

        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
            context.on("request", on_request)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                deadline = time.monotonic() + timeout
                for i, url in enumerate(urls):
                    if time.monotonic() > deadline:
                        break
                    try:
                        page.goto(url, wait_until="commit", timeout=30000)
                    except PlaywrightError:
                        pass
                    # On the first page in interactive mode, wait for the user to
                    # finish signing in (first token appearing means we're in).
                    if interactive and i == 0:
                        while not collected and time.monotonic() < deadline:
                            if not context.pages:
                                raise BrowserAuthError(f"{label}: sign-in window was closed before completing")
                            self._pause(page, context)
                    # Dwell so the web app issues its Graph calls.
                    dwell_until = min(deadline, time.monotonic() + self.dwell)
                    while time.monotonic() < dwell_until:
                        if interactive and not context.pages:
                            break
                        self._pause(page, context)
            finally:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
        if not collected:
            raise BrowserAuthError(
                f"{label}: could not get a Microsoft token from the browser session. "
                "The session may not be signed in — re-authenticate the account in the app."
            )
        return list(collected.values())

    @staticmethod
    def _pause(page, context) -> None:
        from playwright.sync_api import Error as PlaywrightError

        try:
            (context.pages[0] if context.pages else page).wait_for_timeout(300)
        except PlaywrightError:
            time.sleep(0.3)


def _yn(cap: str, caps: set[str]) -> str:
    return "yes" if cap in caps else "no"
