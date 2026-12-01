"""Capture Microsoft Graph tokens from a user's authenticated browser session.

Reading OneDrive / SharePoint through Microsoft Graph normally needs the
``Files.Read.All`` / ``Sites.Read.All`` delegated scopes, which many tenants
gate behind admin approval. This module avoids that entirely: it reuses the
browser profile the user already signed into (per account, under
``profiles_dir``) to load Microsoft's own web apps (office.com / Outlook on the
web) headlessly and grabs the Graph access token those apps use. That token
comes from Microsoft first-party clients that are pre-consented in every tenant,
so no admin approval and no extra consent is involved — it is exactly the access
the user already has in their browser.

The token is short-lived (~1 hour) and cached until it is about to expire.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path

from email_mcp.config import Settings

log = logging.getLogger(__name__)

# Microsoft web apps that reliably mint a graph.microsoft.com token once loaded.
DEFAULT_START_URLS = (
    "https://www.office.com/?auth=2",
    "https://outlook.office.com/mail/",
)


class BrowserAuthError(Exception):
    """The browser session could not provide a token (not signed in, etc.)."""


def jwt_expiry(token: str) -> float | None:
    """Return a JWT's ``exp`` (epoch seconds), or None if it can't be read."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return float(data["exp"])
    except Exception:  # noqa: BLE001 - opaque/none tokens just aren't cached long
        return None


def jwt_scopes(token: str) -> list[str]:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return str(data.get("scp", "")).split()
    except Exception:  # noqa: BLE001
        return []


class GraphTokenBroker:
    """Obtains and caches Graph tokens for accounts via their browser session."""

    def __init__(
        self,
        settings: Settings,
        start_urls: tuple[str, ...] = DEFAULT_START_URLS,
        match_host: str = "graph.microsoft.com",
        per_url_timeout: float = 25.0,
    ):
        self.settings = settings
        self.start_urls = start_urls
        self.match_host = match_host
        self.per_url_timeout = per_url_timeout
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()  # one browser launch at a time

    def get_token(self, account) -> str:
        """Return a cached Graph token, refreshing it headlessly from the session."""
        with self._lock:
            cached = self._cache.get(account.id)
            if cached and cached[1] - 120 > time.time():
                return cached[0]
            profile = self.settings.profiles_dir / account.id
            if not profile.exists():
                raise BrowserAuthError(
                    f"{account.label}: no saved browser session yet — add or re-authenticate the account first"
                )
            token = self._capture_token(profile, headless=True, timeout=self.per_url_timeout, label=account.label)
            self._store(account.id, token, account.label)
            return token

    def login_interactive(self, profile_dir: Path, timeout: int, label: str = "account") -> str:
        """Open a visible browser for the user to sign in, and capture a token.

        Used when adding/re-authenticating a browser-session account: the user
        signs in to Microsoft's own web app (no third-party app consent, so no
        admin approval), and we capture the Graph token the web app then uses.
        """
        token = self._capture_token(profile_dir, headless=False, timeout=timeout, label=label, interactive=True)
        # Cache under the profile's own id so the first data call doesn't relaunch.
        self._store(profile_dir.name, token, label)
        return token

    def _store(self, account_id: str, token: str, label: str) -> None:
        expiry = jwt_expiry(token) or (time.time() + 1800)
        self._cache[account_id] = (token, expiry)
        log.info("Captured a Graph token for %s from the browser session (scopes: %s)",
                 label, " ".join(jwt_scopes(token)) or "unknown")

    def token_scopes(self, account_id: str) -> list[str]:
        cached = self._cache.get(account_id)
        return jwt_scopes(cached[0]) if cached else []

    def invalidate(self, account_id: str) -> None:
        with self._lock:
            self._cache.pop(account_id, None)

    def _capture_token(
        self, profile_dir: Path, headless: bool, timeout: float, label: str = "account", interactive: bool = False
    ) -> str:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright

        profile_dir.mkdir(parents=True, exist_ok=True)
        captured: dict[str, str] = {}

        def on_request(request) -> None:
            if "token" in captured or self.match_host not in request.url:
                return
            auth = (request.headers or {}).get("authorization", "")
            if auth[:7].lower() == "bearer ":
                captured["token"] = auth[7:]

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
                for url in self.start_urls:
                    if "token" in captured:
                        break
                    try:
                        page.goto(url, wait_until="commit", timeout=30000)
                    except PlaywrightError:
                        pass
                    # In interactive mode, let the user finish signing in on this
                    # page (no quick fall-through to the next URL).
                    url_deadline = deadline if interactive else min(deadline, time.monotonic() + self.per_url_timeout)
                    while "token" not in captured and time.monotonic() < url_deadline:
                        if interactive and not context.pages:
                            raise BrowserAuthError(f"{label}: sign-in window was closed before completing")
                        try:
                            (context.pages[0] if context.pages else page).wait_for_timeout(300)
                        except PlaywrightError:
                            break
            finally:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
        if "token" not in captured:
            raise BrowserAuthError(
                f"{label}: could not get a Microsoft token from the browser session. "
                "The session may not be signed in — re-authenticate the account in the app."
            )
        return captured["token"]
