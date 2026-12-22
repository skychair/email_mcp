"""Account storage, token refresh and re-authentication."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from email_mcp import oauth
from email_mcp.config import Settings
from email_mcp.providers import ApiError, Provider, get_provider

log = logging.getLogger(__name__)

STATE_OK = "ok"
STATE_NEEDS_REAUTH = "needs_reauth"
STATE_AUTHENTICATING = "authenticating"
STATE_ERROR = "error"


@dataclass
class Account:
    id: str
    provider: str
    label: str
    email: str = ""
    tokens: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    # "oauth" = normal OAuth tokens; "browser" = runs off the signed-in browser
    # session only (no OAuth consent, for tenants that block app consent).
    auth_mode: str = "oauth"
    # Runtime-only state (needs_reauth is persisted so it survives restarts).
    state: str = STATE_OK
    state_detail: str = ""
    unread: int | None = None
    last_check: float | None = None

    @property
    def browser_session(self) -> bool:
        return self.auth_mode == "browser"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "provider": self.provider,
            "label": self.label,
            "email": self.email,
            "tokens": self.tokens,
            "auth_mode": self.auth_mode,
            "created_at": self.created_at,
            "needs_reauth": self.state == STATE_NEEDS_REAUTH,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Account":
        acct = cls(
            id=d["id"],
            provider=d["provider"],
            label=d.get("label") or d["id"],
            email=d.get("email", ""),
            tokens=d.get("tokens", {}),
            auth_mode=d.get("auth_mode", "oauth"),
            created_at=d.get("created_at", time.time()),
        )
        if d.get("needs_reauth"):
            acct.state = STATE_NEEDS_REAUTH
            acct.state_detail = "re-authentication required"
        return acct

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "provider": self.provider,
            "email": self.email,
            "auth_mode": self.auth_mode,
            "state": self.state,
            "state_detail": self.state_detail,
            "unread": self.unread,
            "last_check": self.last_check,
        }

    @property
    def display(self) -> str:
        return f"{self.label} [{self.provider}] {self.email}".strip()


class AccountApi:
    """Authenticated HTTP helper bound to one account (refreshes on 401)."""

    def __init__(self, manager: "AccountManager", account: Account, token: str | None = None):
        self.manager = manager
        self.account = account
        # When set, use this bearer token directly (e.g. one captured from the
        # browser session) instead of the account's stored OAuth token.
        self._token = token

    def _bearer(self, force_refresh: bool = False) -> str:
        if self._token is not None:
            if force_refresh:
                raise ApiError(401, f"{self.account.label}: browser-session token rejected; re-authenticate the account")
            return self._token
        return self.manager.access_token(self.account, force_refresh=force_refresh)

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        for attempt in range(2):
            token = self._bearer(force_refresh=attempt > 0)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", **kwargs.get("headers", {})}
            req = {k: v for k, v in kwargs.items() if k != "headers"}
            try:
                resp = self.manager.http.request(method, url, headers=headers, **req)
            except httpx.HTTPError as exc:
                raise ApiError(0, f"network error: {exc}") from exc
            if resp.status_code == 401 and attempt == 0:
                continue
            if resp.status_code >= 400:
                try:
                    err = resp.json().get("error", {})
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                except ValueError:
                    msg = resp.text[:300]
                raise ApiError(resp.status_code, msg or resp.reason_phrase)
            if resp.status_code == 204 or not resp.content:
                return {}
            try:
                return resp.json()
            except ValueError:
                return {}
        raise ApiError(401, "unauthorized")

    def get(self, url: str, **kw: Any) -> Any:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> Any:
        return self.request("POST", url, **kw)

    def patch(self, url: str, **kw: Any) -> Any:
        return self.request("PATCH", url, **kw)

    def content(self, url: str, max_bytes: int | None = None) -> bytes:
        """Download raw bytes (e.g. a file's /content endpoint), following redirects.

        httpx strips the Authorization header on the cross-host redirect to the
        storage backend, which is exactly what the pre-signed download URL wants.
        """
        token = self._bearer()
        try:
            resp = self.manager.http.get(
                url, headers={"Authorization": f"Bearer {token}"}, follow_redirects=True
            )
        except httpx.HTTPError as exc:
            raise ApiError(0, f"network error: {exc}") from exc
        if resp.status_code >= 400:
            raise ApiError(resp.status_code, resp.text[:300] or resp.reason_phrase)
        data = resp.content
        if max_bytes is not None and len(data) > max_bytes:
            return data[:max_bytes]
        return data


class AccountManager:
    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.settings = settings
        self.http = http or httpx.Client(timeout=30.0)
        self._lock = threading.RLock()
        self._refresh_locks: dict[str, threading.Lock] = {}
        self._auth_lock = threading.Lock()
        self._accounts: dict[str, Account] = {}
        self._reauth_listeners: list[Callable[[Account], None]] = []
        self._change_listeners: list[Callable[[], None]] = []
        self._broker: Any = None
        self._prefs: dict[str, Any] = {}
        self.load()

    # ----------------------------------------------------------- persistence
    def load(self) -> None:
        path = self.settings.accounts_file
        if not path.exists():
            return
        data = json.loads(path.read_text())
        with self._lock:
            self._accounts = {d["id"]: Account.from_dict(d) for d in data.get("accounts", [])}
            self._prefs = dict(data.get("prefs", {}))
        log.info("Loaded %d account(s) from %s", len(self._accounts), path)

    def get_pref(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._prefs.get(key, default)

    def set_pref(self, key: str, value: Any) -> None:
        with self._lock:
            if self._prefs.get(key) == value:
                return
            self._prefs[key] = value
        self.save()

    def save(self) -> None:
        path = self.settings.accounts_file
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        with self._lock:
            payload = {"version": 1, "accounts": [a.to_dict() for a in self._accounts.values()],
                       "prefs": self._prefs}
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".accounts-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(payload, fh, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    # --------------------------------------------------------------- events
    def on_reauth_needed(self, cb: Callable[[Account], None]) -> None:
        self._reauth_listeners.append(cb)

    def on_change(self, cb: Callable[[], None]) -> None:
        self._change_listeners.append(cb)

    def _changed(self) -> None:
        for cb in self._change_listeners:
            try:
                cb()
            except Exception:  # noqa: BLE001
                log.exception("change listener failed")

    def _flag_reauth(self, account: Account, reason: str) -> None:
        first = account.state != STATE_NEEDS_REAUTH
        account.state = STATE_NEEDS_REAUTH
        account.state_detail = reason
        self.save()
        if first:
            log.warning("Account %s needs re-authentication: %s", account.display, reason)
            for cb in self._reauth_listeners:
                try:
                    cb(account)
                except Exception:  # noqa: BLE001
                    log.exception("reauth listener failed")
            self._changed()

    # -------------------------------------------------------------- queries
    def list(self) -> list[Account]:
        with self._lock:
            return sorted(self._accounts.values(), key=lambda a: (a.provider, a.created_at))

    def get(self, ref: str) -> Account:
        """Resolve an account by id, label or email (case-insensitive)."""
        ref_l = ref.strip().lower()
        with self._lock:
            if ref in self._accounts:
                return self._accounts[ref]
            matches = [a for a in self._accounts.values() if ref_l in (a.label.lower(), a.email.lower())]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            known = ", ".join(f"{a.label} ({a.email or a.id})" for a in self.list()) or "none"
            raise ValueError(f"No account matches {ref!r}. Known accounts: {known}")
        raise ValueError(f"{ref!r} is ambiguous; use the account id ({', '.join(a.id for a in matches)})")

    def select(self, ref: str | None) -> list[Account]:
        return [self.get(ref)] if ref else self.list()

    def provider(self, account: Account) -> Provider:
        return get_provider(account.provider)

    def _browser_token(self, account: Account, capability: str = "any") -> str:
        from email_mcp.browser import BrowserAuthError

        try:
            return self.broker.get_token(account, capability)
        except BrowserAuthError as exc:
            # A missing capability (e.g. this session's token has no mail scope)
            # is not a reason to force re-auth; only a dead session is.
            if account.id in self._accounts and "does not include" not in str(exc):
                self._flag_reauth(account, str(exc))
            raise oauth.ReauthRequired(str(exc)) from exc

    def api(self, account: Account, capability: str = "any") -> AccountApi:
        # Browser-session accounts have no OAuth tokens; mail, calendar and files
        # each run on a Graph token captured from the browser for that capability.
        if account.browser_session:
            return AccountApi(self, account, token=self._browser_token(account, capability))
        return AccountApi(self, account)

    @property
    def broker(self):
        """Lazily-created browser token broker (for no-admin access)."""
        if self._broker is None:
            from email_mcp.browser import GraphTokenBroker

            self._broker = GraphTokenBroker(self.settings)
        return self._broker

    def file_api(self, account: Account) -> AccountApi:
        """An API client for file access.

        Browser-session accounts already use a browser token for everything.
        For OAuth accounts, use the OAuth token when the user opted into Graph
        file scopes (MS_EXTRA_SCOPES); otherwise capture a Graph token from the
        browser session so no admin consent / extra scopes are needed.
        """
        if account.browser_session or not self.settings.ms_extra_scopes:
            return AccountApi(self, account, token=self._browser_token(account, "files"))
        return AccountApi(self, account)

    # --------------------------------------------------------------- mail
    def mail_scraped(self, account: Account) -> bool:
        """True when mail is read by scraping Outlook (browser account, no Graph mail)."""
        return account.browser_session

    def mail_summaries(self, account: Account, unread_only: bool, limit: int, query: str | None) -> list[dict]:
        if self.mail_scraped(account):
            if query:
                raise ValueError(f"{account.label}: mail search isn't available on a browser-session account")
            return [{k: v for k, v in m.items() if k != "item_ids"}
                    for m in self.broker.scrape_inbox(account, unread_only, limit)]
        return self.provider(account).list_messages(self.api(account, "mail"), unread_only, limit, query)

    def inbox_items(self, account: Account, limit: int = 100) -> list[dict]:
        """Inbox listing for the archiver: like mail_summaries, but scraped
        conversations keep ``item_ids``, the ids of their individual messages."""
        if self.mail_scraped(account):
            return self.broker.scrape_inbox(account, unread_only=False, limit=limit)
        return self.provider(account).list_messages(self.api(account, "mail"), False, limit, None)

    def sent_items(self, account: Account, limit: int = 100) -> list[dict]:
        """Sent Items listing for the archiver. A scraped one may include inbox mail."""
        if self.mail_scraped(account):
            # No tighter limit: inbox mail in the listing could push sent mail out.
            return self.broker.scrape_sent(account, limit=1000)
        return self.provider(account).list_sent(self.api(account, "mail"), limit)

    def mail_unread_count(self, account: Account, recent: list[dict] | None = None) -> int:
        if self.mail_scraped(account):
            msgs = recent if recent is not None else self.broker.scrape_inbox(account, unread_only=True, limit=50)
            return sum(1 for m in msgs if m.get("unread") in (True, None))
        return self.provider(account).unread_count(self.api(account, "mail"))

    def mail_message(self, account: Account, message_id: str, max_chars: int) -> dict:
        if self.mail_scraped(account):
            summary = next(
                (m for m in self.broker.scrape_inbox(account, unread_only=False, limit=100)
                 if m.get("id") == message_id), None)
            if summary is None:
                raise ValueError(f"message {message_id} not found in the Outlook inbox view")
            item_ids = summary.pop("item_ids", [])
            try:
                return {**summary, **self._downloaded_message(account, item_ids, max_chars)}
            except Exception as exc:  # noqa: BLE001
                log.warning("Full body fetch failed for %s: %s", account.label, exc)
            # Never another message's text: the preview belongs to this listing.
            return {**summary, "body": summary.get("snippet", ""), "body_truncated": False,
                    "note": "Could not read the full body from Outlook; this is the preview only."}
        return self.provider(account).get_message(self.api(account, "mail"), message_id, max_chars)

    def _downloaded_message(self, account: Account, item_ids: list[str], max_chars: int) -> dict:
        """The newest of the given messages, read from Outlook's EML downloads.

        A scraped listing entry can stand for a thread; like its preview, the
        result is the latest message. Downloads go by exact message id and do not
        mark anything read.
        """
        from email_mcp import eml

        messages: list = []
        errors: list[str] = []
        # Outlook lists a thread's messages newest first; the dates settle it.
        items = [{"key": str(i), "item_id": item_id} for i, item_id in enumerate(item_ids[:5])]
        if not items:
            raise ValueError("Outlook gave no message id")
        with tempfile.TemporaryDirectory(prefix="email_mcp-") as tmp:
            self.broker.download_messages(
                account, items, Path(tmp),
                lambda item, path: messages.append(eml.parse(path.read_bytes())),
                lambda item, error: errors.append(error))
        if errors:  # the missing one might be the newest
            raise ValueError(errors[0])
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        # max() keeps the first of equals, i.e. Outlook's own order without dates.
        result = eml.content(max(messages, key=lambda m: eml.message_date(m) or oldest), max_chars)
        if len(item_ids) > 1:
            result["note"] = f"latest of {len(item_ids)} inbox messages in this thread"
        return result

    def require_mail_write(self, account: Account) -> None:
        if self.mail_scraped(account):
            raise ValueError(
                f"{account.label} is a browser-session account (read-only mail); "
                "sending, replying and marking read aren't available. Use an OAuth account for that."
            )

    # --------------------------------------------------------------- tokens
    def _refresh_lock(self, account_id: str) -> threading.Lock:
        with self._lock:
            return self._refresh_locks.setdefault(account_id, threading.Lock())

    def access_token(self, account: Account, force_refresh: bool = False) -> str:
        if account.browser_session:
            # Browser-session accounts have no OAuth token; callers should use
            # manager.api(), which supplies a browser-captured token.
            return self._browser_token(account)
        if account.state == STATE_NEEDS_REAUTH:
            raise oauth.ReauthRequired(
                f"Account {account.label} ({account.email}) needs re-authentication. "
                "Use 'Re-authenticate account' in the email_mcp app."
            )
        with self._refresh_lock(account.id):
            tok = account.tokens
            if not force_refresh and tok.get("access_token") and tok.get("expires_at", 0) - 60 > time.time():
                return tok["access_token"]
            refresh = tok.get("refresh_token")
            if not refresh:
                self._flag_reauth(account, "no refresh token stored")
                raise oauth.ReauthRequired(f"Account {account.label} needs re-authentication")
            cfg = self.provider(account).oauth_config(self.settings)
            try:
                new = oauth.refresh_tokens(self.http, cfg, refresh)
            except oauth.ReauthRequired as exc:
                self._flag_reauth(account, str(exc))
                raise
            account.tokens = {**tok, **new}
            if account.state == STATE_ERROR:
                account.state, account.state_detail = STATE_OK, ""
            self.save()
            log.debug("Refreshed access token for %s", account.display)
            return account.tokens["access_token"]

    # ------------------------------------------------------- interactive auth
    def _login(self, provider: Provider, profile_id: str, login_hint: str | None) -> dict:
        cfg = provider.oauth_config(self.settings)
        if not self._auth_lock.acquire(blocking=False):
            raise oauth.OAuthError("Another login is already in progress; finish or close that browser first")
        try:
            # Chromium allows one process per profile; wait for background use to end.
            with self.broker.account_lock(profile_id):
                return oauth.interactive_login(
                    self.http,
                    cfg,
                    self.settings.profiles_dir / profile_id,
                    channel=self.settings.browser_channel,
                    timeout=self.settings.auth_timeout,
                    login_hint=login_hint,
                )
        finally:
            self._auth_lock.release()

    def _identify(self, account: Account, acct_id: str) -> str:
        """Determine the account's email, preferring the token's claims."""
        if account.browser_session:
            email = self.broker.session_email(acct_id)
            if email:
                return email
        try:
            return self.provider(account).identity(self.api(account))
        except Exception as exc:  # noqa: BLE001
            if account.browser_session:
                log.warning("Could not read email for %s from Graph: %s", account.label, exc)
                return ""
            raise

    def _browser_login(self, acct_id: str, label: str) -> None:
        """Interactive sign-in for a browser-session account (captures a token)."""
        if not self._auth_lock.acquire(blocking=False):
            raise oauth.OAuthError("Another login is already in progress; finish or close that browser first")
        try:
            self.broker.login_interactive(self.settings.profiles_dir / acct_id, self.settings.auth_timeout, label)
        finally:
            self._auth_lock.release()

    def add_account(self, provider_key: str, label: str, auth_mode: str = "oauth") -> Account:
        provider = get_provider(provider_key)
        if auth_mode == "browser" and not provider.supports_files:
            raise ValueError(f"{provider.display_name} does not support browser-session sign-in")
        acct_id = uuid.uuid4().hex[:8]
        label = self._unique_label(label.strip() or f"{provider_key}-{acct_id}")
        try:
            if auth_mode == "browser":
                self._browser_login(acct_id, label)
                tokens: dict[str, Any] = {}
            else:
                tokens = self._login(provider, acct_id, None)
            account = Account(id=acct_id, provider=provider_key, label=label, tokens=tokens, auth_mode=auth_mode)
            account.email = self._identify(account, acct_id)
        except BaseException:
            self.broker.invalidate(acct_id)
            shutil.rmtree(self.settings.profiles_dir / acct_id, ignore_errors=True)
            raise
        with self._lock:
            dup = next(
                (a for a in self._accounts.values()
                 if a.provider == provider_key and a.email and a.email.lower() == account.email.lower()),
                None,
            )
            if dup:
                shutil.rmtree(self.settings.profiles_dir / acct_id, ignore_errors=True)
                self.broker.invalidate(acct_id)
                dup.tokens, dup.auth_mode = tokens, auth_mode
                dup.state, dup.state_detail = STATE_OK, ""
                self.save()
                log.warning("%s is already configured as '%s'; refreshed it instead", account.email, dup.label)
                self._changed()
                return dup
            self._accounts[acct_id] = account
        self.save()
        log.info("Added account %s (%s sign-in)", account.display, auth_mode)
        self._changed()
        return account

    def reauthenticate(self, ref: str) -> Account:
        account = self.get(ref)
        provider = self.provider(account)
        previous = account.state
        account.state, account.state_detail = STATE_AUTHENTICATING, "waiting for browser login"
        self._changed()
        try:
            if account.browser_session:
                self.broker.invalidate(account.id)
                self._browser_login(account.id, account.label)
                tokens: dict[str, Any] = {}
                email = self._identify(account, account.id)
            else:
                tokens = self._login(provider, account.id, account.email or None)
                probe = Account(id=account.id, provider=account.provider, label=account.label, tokens=tokens)
                email = provider.identity(self.api(probe))
        except BaseException as exc:
            account.state = previous if previous != STATE_AUTHENTICATING else STATE_NEEDS_REAUTH
            account.state_detail = f"re-auth failed: {exc}"
            self._changed()
            raise
        if account.email and email and email.lower() != account.email.lower():
            log.warning("Re-auth for %s logged in as %s; account email updated", account.email, email)
        account.email = email or account.email
        account.tokens = tokens
        account.state, account.state_detail = STATE_OK, ""
        self.save()
        log.info("Re-authenticated %s", account.display)
        self._changed()
        return account

    def remove(self, ref: str) -> Account:
        account = self.get(ref)
        with self._lock:
            self._accounts.pop(account.id, None)
        self.save()
        self.broker.invalidate(account.id)
        shutil.rmtree(self.settings.profiles_dir / account.id, ignore_errors=True)
        log.info("Removed account %s", account.display)
        self._changed()
        return account

    def _unique_label(self, label: str) -> str:
        existing = {a.label.lower() for a in self.list()}
        candidate, n = label, 2
        while candidate.lower() in existing:
            candidate = f"{label}-{n}"
            n += 1
        return candidate
