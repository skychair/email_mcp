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
kept in a small per-account pool and selected by the scope a call needs. Only
tokens for the Microsoft Graph audience can drive the Graph API; tokens for other
Microsoft hosts (e.g. the Outlook substrate) are captured only for diagnostics.
"""

from __future__ import annotations

import base64
import html
import json
import logging
import re
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlparse

from email_mcp.config import Settings

log = logging.getLogger(__name__)

# Microsoft hosts whose requests carry a bearer token we want to inspect.
# Microsoft is migrating its apps to the *.cloud.microsoft domain, so match both.
TOKEN_HOSTS = ("graph.microsoft.com", "outlook.office.com", "outlook.office365.com",
               "substrate.office.com", "cloud.microsoft")
# Hosts whose JSON responses may carry the inbox (Outlook on the web, old + new).
MAIL_DATA_HOSTS = ("outlook.office.com", "outlook.office365.com", "substrate.office.com",
                   "outlook.cloud.microsoft", "cloud.microsoft", "outlook.live.com")
# A token's audience is Microsoft Graph when its `aud` claim is one of these.
GRAPH_AUDS = {"https://graph.microsoft.com", "https://graph.microsoft.com/", "00000003-0000-0000-c000-000000000000"}

CAPABILITY_SCOPES: dict[str, set[str]] = {
    "mail": {"Mail.Read", "Mail.ReadWrite"},
    "mail_send": {"Mail.Send", "Mail.ReadWrite"},
    "calendar": {"Calendars.Read", "Calendars.ReadWrite"},
    "calendar_write": {"Calendars.ReadWrite"},
    "files": {"Files.Read.All", "Files.ReadWrite.All", "Sites.Read.All", "Sites.ReadWrite.All"},
    "any": set(),
}
CAPABILITY_URLS: dict[str, tuple[str, ...]] = {
    "mail": ("https://outlook.office.com/mail/", "https://www.office.com/?auth=2"),
    "mail_send": ("https://outlook.office.com/mail/", "https://www.office.com/?auth=2"),
    "calendar": ("https://outlook.office.com/calendar/", "https://www.office.com/?auth=2"),
    "calendar_write": ("https://outlook.office.com/calendar/", "https://www.office.com/?auth=2"),
    "files": ("https://www.office.com/?auth=2", "https://www.office.com/launch/onedrive"),
    "any": ("https://www.office.com/?auth=2", "https://outlook.office.com/mail/"),
}
# Loaded during interactive sign-in to pre-fill the pool for every capability.
# Outlook first (this is a mail app, and sign-in is detected by URL now), then
# office.com so we also capture the Files/Sites/Calendar Graph token.
LOGIN_URLS = (
    "https://outlook.office.com/mail/",
    "https://www.office.com/?auth=2",
    "https://outlook.office.com/calendar/",
    "https://www.office.com/launch/onedrive",
)
# Hosts that mean "signed in and inside an app" (vs the login/consent pages).
SIGNED_IN_HOSTS = ("office.com", "outlook.office.com", "outlook.office365.com", "microsoft365.com",
                   "sharepoint.com", "cloud.microsoft", "outlook.live.com")
LOGIN_HOSTS = ("login.microsoftonline.com", "login.live.com", "login.windows.net")

# Requests that would change the mailbox. Opening a message makes Outlook mark it
# read; the archiver must not have that side effect, so its session drops these.
_WRITE_ACTION = re.compile(
    r"^(UpdateItem|ApplyConversationAction|Mark\w*|CreateItem|DeleteItem|MoveItem|SendItem)$", re.I)
_WRITE_GRAPHQL = re.compile(r"\bmutation\b", re.I)
# What Outlook requests for "Download as EML"; its id parameter names the message.
_DOWNLOAD_REQUEST = re.compile(r"/service\.svc/s/DownloadMessage\?", re.I)


class BrowserAuthError(Exception):
    """The browser session could not provide a (suitable) token."""


def _b64json(segment: str) -> dict:
    segment += "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(segment))


def _claims(token: str) -> dict:
    try:
        return _b64json(token.split(".")[1])
    except Exception:  # noqa: BLE001
        return {}


def jwt_expiry(token: str) -> float | None:
    exp = _claims(token).get("exp")
    return float(exp) if exp is not None else None


def jwt_scopes(token: str) -> list[str]:
    return str(_claims(token).get("scp", "")).split()


def jwt_audience(token: str) -> str:
    return str(_claims(token).get("aud", ""))


def jwt_upn(token: str) -> str:
    c = _claims(token)
    return str(c.get("preferred_username") or c.get("upn") or c.get("unique_name") or c.get("email") or "")


class _Token:
    __slots__ = ("value", "scopes", "expiry", "audience", "is_graph")

    def __init__(self, value: str, is_graph: bool | None = None):
        self.value = value
        self.scopes = set(jwt_scopes(value))
        self.expiry = jwt_expiry(value) or (time.time() + 1800)
        self.audience = jwt_audience(value)
        # Default to graph when the audience is unknown (e.g. synthetic tokens in
        # tests); real captures pass is_graph based on the host they came from.
        self.is_graph = is_graph if is_graph is not None else (
            not self.audience or self.audience in GRAPH_AUDS or "graph.microsoft.com" in self.audience
        )

    def valid(self) -> bool:
        return self.expiry - 120 > time.time()


def _signed_in(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host or any(h in host for h in LOGIN_HOSTS):
        return False
    return any(h in host for h in SIGNED_IN_HOSTS)


class GraphTokenBroker:
    def __init__(self, settings: Settings, match_hosts: tuple[str, ...] = TOKEN_HOSTS,
                 graph_host: str = "graph.microsoft.com", dwell: float = 5.0):
        self.settings = settings
        self.match_hosts = match_hosts
        self.graph_host = graph_host
        self.dwell = dwell
        self.scrape_hosts = MAIL_DATA_HOSTS
        self.inbox_url = "https://outlook.cloud.microsoft/mail/"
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
        with self.account_lock(account.id):
            hit = self._pick(account.id, wanted)
            if hit:
                return hit
            profile = self.settings.profiles_dir / account.id
            if not profile.exists():
                raise BrowserAuthError(
                    f"{account.label}: no saved browser session yet — add or re-authenticate the account first"
                )
            tokens = self._capture(profile, CAPABILITY_URLS.get(capability, LOGIN_URLS),
                                   headless=True, timeout=max(40, self.settings.auth_timeout // 3), label=account.label)
            self._add(account.id, tokens)
        hit = self._pick(account.id, wanted)
        if hit:
            return hit
        raise BrowserAuthError(
            f"{account.label}: your browser session's token does not include {capability} access "
            f"(Graph scopes available: {', '.join(sorted(self._graph_scopes(account.id))) or 'none'})."
        )

    def login_interactive(self, profile_dir: Path, timeout: int, label: str = "account") -> None:
        """Open a visible browser for the user to sign in, filling the token pool."""
        with self.account_lock(profile_dir.name):
            tokens = self._capture(profile_dir, LOGIN_URLS, headless=False, timeout=timeout, label=label,
                                   interactive=True)
            self._add(profile_dir.name, tokens)
        caps = self.capabilities(profile_dir.name)
        log.info("%s browser session grants: mail=%s calendar=%s files=%s send=%s",
                 label, _yn("mail", caps), _yn("calendar", caps), _yn("files", caps), _yn("mail_send", caps))
        if "mail" not in caps:
            others = self._nongraph_summary(profile_dir.name)
            log.warning("%s: no Graph mail scope from the browser session.%s", label,
                        f" Non-Graph tokens seen for: {others}." if others else "")

    def capabilities(self, account_id: str) -> set[str]:
        scopes = self._graph_scopes(account_id)
        return {cap for cap, need in CAPABILITY_SCOPES.items() if cap != "any" and scopes & need}

    def invalidate(self, account_id: str) -> None:
        with self._pool_lock:
            self._pool.pop(account_id, None)

    def session_email(self, account_id: str) -> str:
        """The signed-in user's address, read from any captured token's claims."""
        with self._pool_lock:
            for t in self._pool.get(account_id, []):
                upn = jwt_upn(t.value)
                if upn:
                    return upn
        return ""

    # ----------------------------------------------- Outlook mail scraping
    def scrape_inbox(self, account, unread_only: bool = False, limit: int = 25) -> list[dict]:
        """Read the inbox from Outlook on the web (for tenants with no Graph mail)."""
        with self.account_lock(account.id):
            profile = self.settings.profiles_dir / account.id
            if not profile.exists():
                raise BrowserAuthError(
                    f"{account.label}: no saved browser session yet — add or re-authenticate the account first"
                )
            messages = self._scrape(profile, account.label)
        if unread_only:
            messages = [m for m in messages if m.get("unread") in (True, None)]
        return messages[:limit]

    def scrape_message(self, account, summary: dict, max_chars: int = 20000) -> dict | None:
        """Open one message in Outlook on the web and return its full body text."""
        with self.account_lock(account.id):
            profile = self.settings.profiles_dir / account.id
            if not profile.exists():
                raise BrowserAuthError(
                    f"{account.label}: no saved browser session yet — add or re-authenticate the account first"
                )
            msg = self._scrape_message(profile, summary, account.label)
        if not msg or not msg.get("body"):
            return None
        body = msg["body"]
        return {"body": body[:max_chars], "body_truncated": len(body) > max_chars}

    @staticmethod
    def _match_body(bodies: dict, target_id: str, subject: str) -> dict | None:
        if target_id and target_id in bodies:
            return bodies[target_id]
        frag = subject[:20].lower()
        for m in bodies.values():
            if frag and frag in (m.get("subject") or "").lower():
                return m
        return next(iter(bodies.values()), None)

    def _click_message(self, page, subject: str) -> bool:
        from playwright.sync_api import Error as PlaywrightError

        frag = subject[:25].strip()
        if not frag:
            return False
        patt = re.compile(re.escape(frag), re.I)
        strategies = (
            lambda: page.get_by_role("option", name=patt),
            lambda: page.locator('[role="option"]').filter(has_text=frag),
            lambda: page.locator('[role="listitem"]').filter(has_text=frag),
            lambda: page.get_by_text(frag, exact=False),
        )
        for make in strategies:
            try:
                make().first.click(timeout=2500)
                return True
            except Exception:  # noqa: BLE001 - try the next locator
                continue
        return False

    def _scrape_message(self, profile_dir: Path, summary: dict, label: str) -> dict | None:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright

        subject = (summary.get("subject") or "").strip()
        target_id = summary.get("id") or ""
        bodies: dict[str, dict] = {}

        def on_response(response) -> None:
            host = (urlparse(response.url).hostname or "").lower()
            if not any(h in host for h in self.scrape_hosts):
                return
            try:
                if "json" not in response.headers.get("content-type", ""):
                    return
                payload = response.json()
            except Exception:  # noqa: BLE001
                return
            for m in parse_messages(payload):
                if m.get("body"):
                    bodies[m.get("id") or f"{m.get('from')}|{m.get('subject')}"] = m

        launch_kwargs = dict(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        if self.settings.browser_channel:
            launch_kwargs["channel"] = self.settings.browser_channel

        clicked = False
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
            self._load_cookies(context, profile_dir)
            context.on("response", on_response)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.goto(self.inbox_url, wait_until="commit", timeout=30000)
                except PlaywrightError:
                    pass
                # Wait for the list to render, then click the target message.
                list_deadline = time.monotonic() + max(20, self.settings.auth_timeout // 8)
                while time.monotonic() < list_deadline:
                    if not context.pages:
                        raise BrowserAuthError(f"{label}: Outlook window closed before the message opened")
                    if self._click_message(page, subject):
                        clicked = True
                        break
                    self._pause(page, context)
                # Wait for the opened message's body to arrive.
                body_deadline = time.monotonic() + max(15, self.settings.auth_timeout // 10)
                while time.monotonic() < body_deadline:
                    if self._match_body(bodies, target_id, subject):
                        break
                    self._pause(page, context)
                save_cookies(context, profile_dir)
            finally:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
        msg = self._match_body(bodies, target_id, subject)
        if not msg:
            log.warning("%s: opened Outlook but could not capture the full body%s",
                        label, "" if clicked else " (could not click the message in the list)")
        return msg

    def _scrape(self, profile_dir: Path, label: str) -> list[dict]:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright

        found: dict[str, dict] = {}

        seen_json: list[str] = []  # candidate JSON endpoints, for diagnostics
        parsed = {"n": 0}

        def on_response(response) -> None:
            url = response.url
            host = (urlparse(url).hostname or "").lower()
            if not any(h in host for h in self.scrape_hosts):
                return
            try:
                headers = response.headers
                if "json" not in headers.get("content-type", ""):
                    return
                if int(headers.get("content-length", "0") or 0) > 8_000_000:
                    return  # skip very large payloads
            except Exception:  # noqa: BLE001
                return
            if len(seen_json) < 60:
                seen_json.append(url.split("?")[0])
            if parsed["n"] >= 120:
                return
            parsed["n"] += 1
            # Outlook's data endpoints vary (and now live on *.cloud.microsoft),
            # so just try to parse every JSON response; the parser ignores
            # anything that isn't a mail item.
            try:
                payload = response.json()
            except Exception:  # noqa: BLE001
                return
            for m in parse_messages(payload):
                key = m["id"] or f'{m["from"]}|{m["subject"]}|{m["date"]}'
                if key in found:  # same conversation again, maybe with more messages
                    ids = found[key]["item_ids"]
                    ids.extend(i for i in m["item_ids"] if i not in ids)
                else:
                    found[key] = m

        launch_kwargs = dict(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        if self.settings.browser_channel:
            launch_kwargs["channel"] = self.settings.browser_channel

        final_urls: list[str] = []
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
            self._load_cookies(context, profile_dir)
            context.on("response", on_response)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.goto(self.inbox_url, wait_until="commit", timeout=30000)
                except PlaywrightError:
                    pass
                deadline = time.monotonic() + max(20, self.settings.auth_timeout // 6)
                # Wait for the inbox data to arrive, then a moment more for extras.
                while not found and time.monotonic() < deadline:
                    if not context.pages:
                        raise BrowserAuthError(f"{label}: Outlook window closed before the inbox loaded")
                    self._pause(page, context)
                settle = time.monotonic() + 2.0
                while time.monotonic() < settle:
                    self._pause(page, context)
                for pg in list(context.pages):
                    try:
                        final_urls.append(pg.url)
                    except PlaywrightError:
                        pass
                save_cookies(context, profile_dir)
            finally:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
        if not found:
            on_login = any(any(h in (urlparse(u).hostname or "") for h in LOGIN_HOSTS) for u in final_urls)
            sample = ", ".join(sorted(set(seen_json))[:15])
            log.warning("%s: Outlook scrape found no messages. Ended at: %s. JSON endpoints seen: %s",
                        label, ", ".join(final_urls)[:200] or "?", sample or "none")
            if on_login:
                raise BrowserAuthError(
                    f"{label}: the saved session is signed out (landed on the Microsoft login page). "
                    "Re-authenticate the account, and choose 'Yes' / 'Stay signed in' when Microsoft asks, "
                    "so the session persists for background mail checks."
                )
            raise BrowserAuthError(
                f"{label}: could not read the inbox from Outlook on the web. The session may have expired "
                "(re-authenticate the account), or Outlook's page changed. See the log for the endpoints seen."
            )
        # Newest first when a date is present.
        return sorted(found.values(), key=lambda m: m.get("date") or "", reverse=True)

    # ------------------------------------------------ Outlook EML downloads
    def download_messages(
        self,
        account,
        items: list[dict],
        directory: Path,
        on_file: Callable[[dict, Path], None],
        on_error: Callable[[dict, str], None],
        should_stop: Callable[[], bool] = lambda: False,
    ) -> None:
        """Save messages with Outlook on the web's "Download as EML".

        Each item has a ``key`` and an ``item_id``.
        ``on_file`` receives a temporary file in ``directory`` and must move it.
        A failing message is reported to ``on_error`` and the rest carry on; a
        signed-out session raises BrowserAuthError, as nothing else would work.
        """
        from playwright.sync_api import sync_playwright

        with self.account_lock(account.id):
            profile = self.settings.profiles_dir / account.id
            if not profile.exists():
                raise BrowserAuthError(f"{account.label}: no saved browser session; re-authenticate the account")
            launch_kwargs = dict(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
                ignore_default_args=["--enable-automation"],
                accept_downloads=True,
                # Requests made by a service worker would bypass the route below.
                service_workers="block",
            )
            if self.settings.browser_channel:
                launch_kwargs["channel"] = self.settings.browser_channel
            with sync_playwright() as pw:
                context = pw.chromium.launch_persistent_context(str(profile), **launch_kwargs)
                try:
                    self._load_cookies(context, profile)
                    context.route("**/*", _block_mailbox_writes)
                    page = context.new_page()
                    rows = self._open_inbox(page, account.label)
                    failures = 0  # in a row
                    for item in items:
                        if should_stop():
                            break
                        tmp = directory / f".{item['key']}.part"
                        try:
                            self._download_eml(page, rows, item["item_id"], tmp, account.label)
                            on_file(item, tmp)
                            failures = 0
                        except Exception as exc:  # noqa: BLE001
                            on_error(item, (str(exc) or type(exc).__name__).splitlines()[0][:200])
                            failures += 1
                            if failures >= 3:  # not about one message; let other accounts go
                                raise RuntimeError("3 downloads in a row failed; trying again at the next check") from exc
                        finally:
                            tmp.unlink(missing_ok=True)
                    save_cookies(context, profile)
                finally:
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass

    def _open_inbox(self, page, label: str, timeout: float = 45.0):
        """Load the inbox and return a locator for the rows of its message list."""
        page.goto(self.inbox_url, wait_until="commit", timeout=30000)
        rows = page.locator("[role=option][data-convid]")
        start = time.monotonic()
        while not rows.count():
            waited = time.monotonic() - start
            on_login = any(h in (urlparse(page.url).hostname or "") for h in LOGIN_HOSTS)
            if on_login and waited > timeout / 2:  # not just passing through
                raise BrowserAuthError(
                    f"{label}: not signed in to Outlook on the web. Re-authenticate the account and answer "
                    "'Yes' when Microsoft asks to stay signed in."
                )
            if waited > timeout:
                raise RuntimeError(f"the inbox did not load (at {page.url.split('?')[0][:120]})")
            page.wait_for_timeout(300)
        return rows

    def _download_eml(self, page, rows, item_id: str, dest: Path, label: str) -> None:
        """Right-click a row > Download > Download as EML, for the message ``item_id``.

        The list only renders a few rows, and one row can stand for a whole thread,
        so any row serves to start the download: the message id in Outlook's
        DownloadMessage request is then set to the one wanted. Right-clicking,
        unlike opening a message, does not mark it read.
        """
        download = page.get_by_role("menuitem", name=re.compile(r"^\W*Download\W*$", re.I))
        as_eml = page.get_by_role("menuitem", name=re.compile(r"^\W*Download as EML\W*$", re.I))
        # Graph ids are the URL-safe spelling of the id Outlook uses.
        wanted = item_id.replace("-", "/").replace("_", "+")
        requested: list[str] = []

        def pin_id(route) -> None:
            url = urlparse(route.request.url)
            query = [(k, wanted if k.lower() == "id" else v) for k, v in parse_qsl(url.query)]
            if any(k.lower() == "id" for k, _ in query):
                requested.append(wanted)
                route.continue_(url=url._replace(query=urlencode(query)).geturl())
            else:
                route.abort()  # unknown form: better no file than the wrong message

        menus: list[str] = []  # what each opened menu offered, for diagnostics
        page.route(_DOWNLOAD_REQUEST, pin_id)
        try:
            for i in range(min(rows.count(), 5)):
                rows.nth(i).click(button="right", timeout=5000)
                try:
                    download.first.wait_for(state="visible", timeout=3000)
                except Exception:  # noqa: BLE001 - not offered for this row
                    menus.append(_visible_names(page, "menuitem"))
                    page.keyboard.press("Escape")
                    continue
                with page.expect_download(timeout=30000) as pending:
                    download.first.click(timeout=5000)
                    as_eml.first.click(timeout=5000)
                if not requested:
                    raise RuntimeError("could not tell which message Outlook downloaded")
                pending.value.save_as(dest)
                return
        finally:
            page.unroute(_DOWNLOAD_REQUEST, pin_id)
            for _ in range(2):  # submenu, then menu, if a step failed
                page.keyboard.press("Escape")
        log.warning("%s: no Download option in Outlook's message menu. Menus opened: %s", label,
                    " | ".join(menus) or "none")
        raise RuntimeError("no Download option in Outlook's message menu")

    # --------------------------------------------------------------- helpers
    def account_lock(self, account_id: str) -> threading.Lock:
        with self._locks_lock:
            return self._account_locks.setdefault(account_id, threading.Lock())

    def _graph_scopes(self, account_id: str) -> set[str]:
        with self._pool_lock:
            scopes: set[str] = set()
            for t in self._pool.get(account_id, []):
                if t.valid() and t.is_graph:
                    scopes |= t.scopes
        return scopes

    def _nongraph_summary(self, account_id: str) -> str:
        with self._pool_lock:
            auds = {t.audience or "?" for t in self._pool.get(account_id, []) if t.valid() and not t.is_graph}
        return ", ".join(sorted(auds))

    def _pick(self, account_id: str, wanted: set[str]) -> str | None:
        with self._pool_lock:
            tokens = [t for t in self._pool.get(account_id, []) if t.valid()]
            self._pool[account_id] = tokens
            # Only Graph-audience tokens can drive the Graph API we call.
            candidates = [t for t in tokens if t.is_graph and (not wanted or (t.scopes & wanted))]
            if not candidates:
                return None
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
            host = (urlparse(request.url).hostname or "").lower()
            if not any(h in host for h in self.match_hosts):
                return
            auth = (request.headers or {}).get("authorization", "")
            if auth[:7].lower() == "bearer ":
                tok = auth[7:]
                if tok not in collected:
                    collected[tok] = _Token(tok, is_graph=self.graph_host in host)

        launch_kwargs = dict(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        if not headless:
            launch_kwargs["no_viewport"] = True
        if self.settings.browser_channel:
            launch_kwargs["channel"] = self.settings.browser_channel

        # Track the current URL(s) so we can log progress and detect sign-in.
        def current_urls() -> list[str]:
            out = []
            for pg in list(context.pages):
                try:
                    out.append(pg.url)
                except PlaywrightError:
                    continue
            return out

        signed_marker = {"n": 0}

        def is_signed_in() -> bool:
            # Primary, reliable signal: a captured bearer token to a Microsoft
            # host only happens once actually authenticated.
            if collected:
                return True
            # Fallback only: stay on an app host (not login) for a sustained
            # period. The new Outlook briefly shows its shell on an app URL
            # before redirecting to the login page, so this must be slow enough
            # not to fire during that — otherwise we'd navigate away mid-login.
            if any(_signed_in(u) for u in current_urls()):
                signed_marker["n"] += 1
            else:
                signed_marker["n"] = 0
            return signed_marker["n"] >= 50  # ~15s of continuous app-host URL

        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
            self._load_cookies(context, profile_dir)
            context.on("request", on_request)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                deadline = time.monotonic() + timeout
                try:
                    page.goto(urls[0], wait_until="commit", timeout=30000)
                except PlaywrightError:
                    pass

                if interactive:
                    log.info("%s: waiting for you to sign in to Outlook in the browser window…", label)
                    next_log = time.monotonic() + 8
                    while not is_signed_in() and time.monotonic() < deadline:
                        if not context.pages:
                            raise BrowserAuthError(f"{label}: sign-in window was closed before completing")
                        if time.monotonic() > next_log:
                            next_log = time.monotonic() + 8
                            here = (current_urls() or ["?"])[0]
                            log.info("%s: still waiting for sign-in (browser at %s)", label, here.split("?")[0][:90])
                        self._pause(page, context)
                    if not is_signed_in():
                        raise BrowserAuthError(f"{label}: timed out waiting for sign-in")
                    log.info("%s: signed in — collecting access tokens…", label)

                # Visit each app so it mints its token (mail/calendar from Outlook,
                # files/sites from office.com). Sign-in persists via the profile.
                for url in urls:
                    if time.monotonic() > deadline:
                        break
                    try:
                        page.goto(url, wait_until="commit", timeout=30000)
                    except PlaywrightError:
                        pass
                    dwell_until = min(deadline, time.monotonic() + self.dwell)
                    while time.monotonic() < dwell_until:
                        if interactive and not context.pages:
                            break
                        self._pause(page, context)
                if collected or interactive:
                    save_cookies(context, profile_dir)
            finally:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass

        if interactive:
            # Signed in is enough: mail is read from the session itself, and the
            # Graph token (if any) adds calendar/files. Email comes from a token.
            if not collected:
                raise BrowserAuthError(
                    f"{label}: signed in, but captured no access token at all; re-authenticate the account."
                )
            if not any(t.is_graph for t in collected.values()):
                log.warning("%s: no Microsoft Graph token from the session — calendar/files may be unavailable "
                            "(mail is read from Outlook directly).", label)
            return list(collected.values())

        if not any(t.is_graph for t in collected.values()):
            raise BrowserAuthError(
                f"{label}: could not get a Microsoft Graph token from the browser session. "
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

    def _load_cookies(self, context, profile_dir: Path) -> None:
        path = profile_dir / _COOKIE_FILE
        if not path.exists():
            return
        try:
            cookies = json.loads(path.read_text())
        except Exception:  # noqa: BLE001
            return
        clean = []
        for c in cookies:
            if not (c.get("name") and "domain" in c and "path" in c):
                continue
            c.pop("partitionKey", None)
            ss = c.get("sameSite")
            if ss not in ("Strict", "Lax", "None"):
                c.pop("sameSite", None)
            clean.append(c)
        try:
            context.add_cookies(clean)
        except Exception:  # noqa: BLE001
            # Fall back to adding cookies one at a time so one bad entry doesn't
            # drop the whole session.
            for c in clean:
                try:
                    context.add_cookies([c])
                except Exception:  # noqa: BLE001
                    pass


# Persist cookies (incl. in-memory session cookies that Chromium doesn't write
# to the profile) so a headless reopen stays signed in even without "Stay
# signed in?" having been accepted.
_COOKIE_FILE = "email_mcp_session_cookies.json"


def save_cookies(context, profile_dir: Path) -> None:
    try:
        cookies = context.cookies()
        if cookies:
            (profile_dir / _COOKIE_FILE).write_text(json.dumps(cookies))
    except Exception:  # noqa: BLE001
        pass


def _visible_names(page, role: str) -> str:
    """Names of the visible elements with an ARIA role, for diagnostics."""
    names = []
    for el in page.get_by_role(role).all()[:80]:
        try:
            if el.is_visible():
                names.append((el.get_attribute("aria-label") or el.inner_text(timeout=500)).strip()[:40])
        except Exception:  # noqa: BLE001 - the page may still be changing
            continue
    return ", ".join(repr(n) for n in names if n) or "none"


def _block_mailbox_writes(route) -> None:
    request = route.request
    url = urlparse(request.url)
    action = request.headers.get("action", "")
    match = re.search(r"(?:^|&)action=(\w+)", url.query)
    writes = (
        request.method in ("PATCH", "DELETE")
        or _WRITE_ACTION.match(action)
        or (match and _WRITE_ACTION.match(match.group(1)))
        or ("graphql" in url.path.lower() and _WRITE_GRAPHQL.search((request.post_data_buffer or b"").decode(errors="ignore")))
    )
    if writes:
        route.abort()
    else:
        route.continue_()


def _yn(cap: str, caps: set[str]) -> str:
    return "yes" if cap in caps else "no"


# --------------------------------------------------------------------------
# Outlook-on-the-web mail scraping.
#
# Tenants that block Graph mail consent still let the user read mail in Outlook
# on the web, which loads the inbox from Microsoft's internal endpoints. We open
# that page in the signed-in session and read the message/conversation JSON it
# fetches. The payload shape is undocumented and varies, so the parser is
# deliberately tolerant: it walks the JSON and picks out anything that looks like
# a mail item (has a subject/sender and a date or id).
# --------------------------------------------------------------------------
_SUBJECT_KEYS = ("Subject", "subject", "ConversationTopic", "conversationTopic", "topic")
_DATE_KEYS = ("ReceivedDateTime", "receivedDateTime", "DateTimeReceived", "LastDeliveryTime",
              "lastDeliveryTime", "DateTimeSent", "SentDateTime", "sentDateTime")
_PREVIEW_KEYS = ("Preview", "preview", "BodyPreview", "bodyPreview")
_SENDER_LIST_KEYS = ("UniqueSenders", "uniqueSenders", "UniqueRecipients")
_SENDER_OBJ_KEYS = ("From", "from", "Sender", "sender")
_ID_KEYS = ("ConversationId", "conversationId", "ItemId", "itemId", "id", "Id", "InstanceKey", "immutableId")
# Full message body (present when a message is opened, not in the inbox list).
_BODY_KEYS = ("UniqueBody", "uniqueBody", "NormalizedBody", "normalizedBody", "Body", "body")


def _html_to_text(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h[1-6]>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _body_text(d: dict) -> str:
    for k in _BODY_KEYS:
        v = d.get(k)
        content = ctype = None
        if isinstance(v, dict):
            content = v.get("Value") or v.get("content") or v.get("value") or v.get("Content")
            ctype = str(v.get("BodyType") or v.get("contentType") or v.get("ContentType") or "").lower()
        elif isinstance(v, str):
            content = v
        if content:
            looks_html = ("htm" in (ctype or "")) or (ctype in ("1", "html")) or ("<" in content[:400] and ">" in content[:400])
            return _html_to_text(content) if looks_html else content.strip()
    return ""


def _first(d: dict, keys) -> object:
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def _sender(d: dict) -> str:
    lst = _first(d, _SENDER_LIST_KEYS)
    if isinstance(lst, list) and lst:
        return "; ".join(str(x) for x in lst[:3] if x)
    obj = _first(d, _SENDER_OBJ_KEYS)
    if isinstance(obj, dict):
        mb = obj.get("Mailbox") or obj.get("emailAddress") or obj.get("EmailAddress") or obj
        if isinstance(mb, dict):
            name = mb.get("Name") or mb.get("name")
            addr = mb.get("Address") or mb.get("address") or mb.get("EmailAddress")
            if name and addr and name != addr:
                return f"{name} <{addr}>"
            return str(name or addr or "")
    return str(obj) if isinstance(obj, str) else ""


def _is_read(d: dict):
    for k in ("ReadFlag", "IsRead", "isRead", "read"):
        if k in d and isinstance(d[k], bool):
            return d[k]
    for k in ("UnreadCount", "unreadCount", "UnreadItemCount"):
        if isinstance(d.get(k), int):
            return d[k] == 0
    return None


def _item_id(d: dict) -> str | None:
    v = _first(d, _ID_KEYS)
    if isinstance(v, dict):
        return str(v.get("Id") or v.get("id") or v.get("ConversationId") or next(iter(v.values()), ""))[:256] or None
    return str(v)[:256] if v is not None else None


def _item_ids(d: dict) -> list[str]:
    """Ids of the individual messages in a conversation (or of the message itself)."""
    listed = _first(d, ("ItemIds", "itemIds"))
    values = listed if isinstance(listed, list) else [_first(d, ("ItemId", "itemId"))]
    ids = [(v.get("Id") or v.get("id")) if isinstance(v, dict) else v for v in values]
    return [i for i in ids if isinstance(i, str) and i]


def _as_message(d: dict) -> dict | None:
    subject = _first(d, _SUBJECT_KEYS)
    sender = _sender(d)
    date = _first(d, _DATE_KEYS)
    mid = _item_id(d)
    # Require something nameable plus an anchor (date or id) to avoid noise.
    if (subject is None and not sender) or (date is None and mid is None):
        return None
    read = _is_read(d)
    return {
        "id": mid or "",
        "thread_id": str(_first(d, ("ConversationId", "conversationId")) or "") or None,
        "from": sender,
        "to": "",
        "subject": str(subject or "(no subject)"),
        "date": str(date or ""),
        "snippet": str(_first(d, _PREVIEW_KEYS) or "").strip(),
        "unread": (not read) if read is not None else None,
        "item_ids": _item_ids(d),
        "body": _body_text(d),
    }


def parse_messages(payload) -> list[dict]:
    """Walk an arbitrary JSON payload and return mail items found within it."""
    out: list[dict] = []
    seen: set[str] = set()

    def walk(obj) -> None:
        if isinstance(obj, dict):
            m = _as_message(obj)
            if m:
                key = m["id"] or f'{m["from"]}|{m["subject"]}|{m["date"]}'
                if key not in seen:
                    seen.add(key)
                    out.append(m)
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(payload)
    return out
