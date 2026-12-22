"""OAuth 2.0 authorization-code + PKCE flow driven through a Playwright browser.

The user logs in inside a real (headed) Chromium window. Playwright intercepts
the navigation to the loopback ``redirect_uri`` so no local HTTP server is
needed; the authorization code is captured from that URL and exchanged for
access/refresh tokens.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

log = logging.getLogger(__name__)

DONE_HTML = """<!doctype html><html><head><title>email_mcp</title></head>
<body style="font-family:sans-serif;margin:3em">
<h2>Authentication complete</h2><p>You can close this window and return to email_mcp.</p>
</body></html>"""


class OAuthError(Exception):
    """A (possibly transient) OAuth failure."""


class ReauthRequired(OAuthError):
    """The refresh token is gone/invalid; the user must log in again."""


class AuthCancelled(OAuthError):
    """The interactive login was closed, timed out or denied."""


@dataclass
class OAuthConfig:
    provider: str
    authorize_url: str
    token_url: str
    client_id: str
    scopes: list[str]
    redirect_uri: str
    client_secret: str = ""
    extra_auth_params: dict[str, str] = field(default_factory=dict)
    send_scope_on_refresh: bool = False


def pkce_pair() -> tuple[str, str]:
    """Return a (code_verifier, code_challenge) pair using S256."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(cfg: OAuthConfig, state: str, challenge: str, login_hint: str | None = None) -> str:
    params = {
        "client_id": cfg.client_id,
        "response_type": "code",
        "redirect_uri": cfg.redirect_uri,
        "scope": " ".join(cfg.scopes),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        **cfg.extra_auth_params,
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{cfg.authorize_url}?{urlencode(params)}"


def parse_redirect(url: str, expected_state: str) -> str:
    """Extract the authorization code from the captured redirect URL."""
    qs = parse_qs(urlparse(url).query)
    if "error" in qs:
        desc = qs.get("error_description", [""])[0]
        raise AuthCancelled(f"{qs['error'][0]}: {desc}".strip(": "))
    if qs.get("state", [""])[0] != expected_state:
        raise OAuthError("OAuth state mismatch; aborting login")
    code = qs.get("code", [""])[0]
    if not code:
        raise OAuthError("No authorization code in redirect")
    return code


def is_redirect_url(url: str, redirect_uri: str) -> bool:
    """True if ``url`` is the loopback redirect carrying an OAuth result.

    Matched leniently (host + port + a code/error query) so it works whether or
    not the provider keeps the exact path/trailing slash we sent, and whether
    the host is ``localhost`` or ``127.0.0.1``.
    """
    if not url or url.startswith(("about:", "chrome:", "data:")):
        return False
    try:
        got, want = urlparse(url), urlparse(redirect_uri)
    except ValueError:
        return False
    if got.hostname not in ("localhost", "127.0.0.1", "[::1]", "::1"):
        return False
    if (got.port or 80) != (want.port or 80):
        return False
    qs = parse_qs(got.query)
    return "code" in qs or "error" in qs


def capture_auth_code(
    auth_url: str,
    redirect_uri: str,
    state: str,
    profile_dir: Path,
    channel: str = "",
    timeout: int = 300,
    save_session: bool = False,
) -> str:
    """Open a headed browser at ``auth_url`` and wait for the loopback redirect.

    The authorization code is read from the browser's address bar once it
    navigates to the loopback ``redirect_uri``. Nothing listens on that port, so
    we also intercept the request to show a friendly "you can close this" page
    instead of a connection error, but capture never depends on that working.

    ``save_session`` keeps the login's session cookies, which Chromium itself drops
    on exit, so Outlook on the web can be opened in this profile later.
    """
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    profile_dir.mkdir(parents=True, exist_ok=True)
    captured: dict[str, str] = {}

    def on_redirect(route) -> None:
        captured.setdefault("url", route.request.url)
        try:
            route.fulfill(status=200, content_type="text/html", body=DONE_HTML)
        except PlaywrightError:
            pass

    def scan_pages(context) -> None:
        for pg in list(context.pages):
            try:
                url = pg.url
            except PlaywrightError:
                continue
            if is_redirect_url(url, redirect_uri):
                captured.setdefault("url", url)
                return

    with sync_playwright() as pw:
        launch_kwargs = dict(
            headless=False,
            # Google refuses sign-in from browsers flagged as automated.
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
            no_viewport=True,
        )
        if channel:
            launch_kwargs["channel"] = channel
        context = pw.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
        try:
            context.route(lambda url: is_redirect_url(url, redirect_uri), on_redirect)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(auth_url)
            deadline = time.monotonic() + timeout
            while "url" not in captured:
                scan_pages(context)
                if "url" in captured:
                    break
                if time.monotonic() > deadline:
                    raise AuthCancelled(f"login timed out after {timeout}s")
                if not context.pages:
                    raise AuthCancelled("browser window was closed before login completed")
                try:
                    context.pages[0].wait_for_timeout(250)
                except PlaywrightError:
                    scan_pages(context)
                    if "url" in captured:
                        break
                    if not context.pages:
                        raise AuthCancelled("browser window was closed before login completed")
            # If interception missed (the page shows a connection/auth error),
            # replace it with the success page before closing.
            for pg in list(context.pages):
                try:
                    if is_redirect_url(pg.url, redirect_uri):
                        pg.set_content(DONE_HTML)
                        break
                except PlaywrightError:
                    continue
            try:
                context.pages[0].wait_for_timeout(600)
            except Exception:  # noqa: BLE001 - best effort
                pass
            if save_session:
                from email_mcp.browser import save_cookies

                save_cookies(context, profile_dir)
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001 - already closed
                pass
    return parse_redirect(captured["url"], state)


def _token_request(http: httpx.Client, cfg: OAuthConfig, data: dict[str, str]) -> dict:
    data = {"client_id": cfg.client_id, **data}
    if cfg.client_secret:
        data["client_secret"] = cfg.client_secret
    try:
        resp = http.post(cfg.token_url, data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise OAuthError(f"token endpoint unreachable: {exc}") from exc
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400 or "access_token" not in body:
        err = body.get("error", f"http_{resp.status_code}")
        desc = body.get("error_description", resp.text[:200])
        if err in ("invalid_grant", "interaction_required", "consent_required", "invalid_client") or resp.status_code == 401:
            raise ReauthRequired(f"{err}: {desc}")
        raise OAuthError(f"{err}: {desc}")
    return normalize_tokens(body)


def normalize_tokens(body: dict) -> dict:
    tokens = {k: body[k] for k in ("access_token", "refresh_token", "id_token", "scope", "token_type") if k in body}
    tokens["expires_at"] = time.time() + int(body.get("expires_in", 3600))
    return tokens


def exchange_code(http: httpx.Client, cfg: OAuthConfig, code: str, verifier: str) -> dict:
    return _token_request(
        http,
        cfg,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": cfg.redirect_uri,
            "code_verifier": verifier,
        },
    )


def refresh_tokens(http: httpx.Client, cfg: OAuthConfig, refresh_token: str) -> dict:
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if cfg.send_scope_on_refresh:
        data["scope"] = " ".join(cfg.scopes)
    return _token_request(http, cfg, data)


def interactive_login(
    http: httpx.Client,
    cfg: OAuthConfig,
    profile_dir: Path,
    channel: str = "",
    timeout: int = 300,
    login_hint: str | None = None,
) -> dict:
    """Run the full browser login and return normalized tokens."""
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    url = build_authorize_url(cfg, state, challenge, login_hint)
    log.info("Opening browser for %s login (close the window to cancel)", cfg.provider)
    code = capture_auth_code(url, cfg.redirect_uri, state, profile_dir, channel, timeout,
                             save_session=cfg.provider == "m365")
    log.info("Authorization code captured; exchanging for tokens")
    return exchange_code(http, cfg, code, verifier)
