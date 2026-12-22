import base64
import hashlib
import json
import time

import httpx
import pytest

from email_mcp import oauth
from email_mcp.accounts import STATE_NEEDS_REAUTH, Account, AccountManager
from email_mcp.config import Settings, parse_exports
from email_mcp.providers.google import extract_body
from email_mcp.providers.microsoft import _graph_time


def test_parse_exports(tmp_path):
    f = tmp_path / "exports"
    f.write_text(
        "# comment\n"
        "export GOOGLE_CLIENT_ID=abc.apps.googleusercontent.com\n"
        'export MS_TENANT="common"  # trailing comment\n'
        "MCP_PORT=9000\n"
        "not a line\n"
    )
    env = parse_exports(f)
    assert env == {"GOOGLE_CLIENT_ID": "abc.apps.googleusercontent.com", "MS_TENANT": "common", "MCP_PORT": "9000"}
    s = Settings.from_env(env)
    assert s.mcp_port == 9000 and s.mcp_url == "http://127.0.0.1:9000/mcp"


def test_exports_example_parses():
    from email_mcp.config import PROJECT_ROOT

    env = parse_exports(PROJECT_ROOT / "exports.example")
    Settings.from_env(env)  # must not raise
    assert "MS_CLIENT_ID" in env and "GOOGLE_CLIENT_ID" in env


def test_pkce_and_redirect_parsing():
    verifier, challenge = oauth.pkce_pair()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected and 43 <= len(verifier) <= 128
    assert oauth.parse_redirect("http://localhost:8765/?code=xyz&state=s1", "s1") == "xyz"
    with pytest.raises(oauth.OAuthError):
        oauth.parse_redirect("http://localhost:8765/?code=xyz&state=bad", "s1")
    with pytest.raises(oauth.AuthCancelled):
        oauth.parse_redirect("http://localhost:8765/?error=access_denied&state=s1", "s1")


def test_is_redirect_url():
    r = "http://localhost:8765/"
    assert oauth.is_redirect_url("http://localhost:8765/?code=abc&state=s", r)
    # Provider dropped the trailing slash before the query:
    assert oauth.is_redirect_url("http://localhost:8765?code=abc", r)
    # localhost vs 127.0.0.1 are treated the same:
    assert oauth.is_redirect_url("http://127.0.0.1:8765/?error=access_denied", r)
    # Not the redirect: still on the provider, wrong port, or no result param.
    assert not oauth.is_redirect_url("https://login.microsoftonline.com/common/oauth2?x=1", r)
    assert not oauth.is_redirect_url("http://localhost:9999/?code=abc", r)
    assert not oauth.is_redirect_url("http://localhost:8765/", r)
    assert not oauth.is_redirect_url("about:blank", r)


def _b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def test_gmail_extract_body():
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {"mimeType": "multipart/alternative", "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("hello plain")}},
                {"mimeType": "text/html", "body": {"data": _b64("<p>hello html</p>")}},
            ]},
            {"mimeType": "application/pdf", "filename": "a.pdf", "body": {"size": 10, "attachmentId": "x"}},
        ],
    }
    body, atts = extract_body(payload)
    assert body == "hello plain"
    assert atts == [{"filename": "a.pdf", "mime_type": "application/pdf", "size": 10}]
    body, _ = extract_body({"mimeType": "text/html", "body": {"data": _b64("<b>Hi</b><br>there &amp; you")}})
    assert body == "Hi\nthere & you"


def test_graph_time():
    assert _graph_time({"dateTime": "2026-12-01T10:00:00.0000000", "timeZone": "UTC"}) == "2026-12-01T10:00:00Z"


def test_extract_text_and_docx():
    import io
    import zipfile

    from email_mcp.providers.base import extract_text

    body, handled = extract_text("notes.txt", "text/plain", b"hello world")
    assert handled and body == "hello world"
    body, handled = extract_text("page.html", "text/html", b"<p>Hi</p><br>there")
    assert handled and body == "Hi\n\nthere"
    body, handled = extract_text("photo.png", "image/png", b"\x89PNG")
    assert not handled and body == ""

    buf = io.BytesIO()
    doc = ('<?xml version="1.0"?><w:document xmlns:w="x"><w:body>'
           "<w:p><w:r><w:t>First line</w:t></w:r></w:p>"
           "<w:p><w:r><w:t>Second &amp; last</w:t></w:r></w:p>"
           "</w:body></w:document>")
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", doc)
    body, handled = extract_text("report.docx", "", buf.getvalue())
    assert handled and body == "First line\nSecond & last"


def test_drive_item_prefers_remote():
    from email_mcp.providers.microsoft import _drive_item

    plain = _drive_item({"id": "1", "name": "a.txt", "size": 5, "file": {"mimeType": "text/plain"},
                         "parentReference": {"driveId": "d1"}})
    assert plain == {"id": "1", "name": "a.txt", "type": "file", "size": 5, "child_count": None,
                     "mime_type": "text/plain", "modified": None, "web_url": None,
                     "drive_id": "d1", "shared": False}
    folder = _drive_item({"id": "2", "name": "Docs", "folder": {"childCount": 3}})
    assert folder["type"] == "folder" and folder["child_count"] == 3
    shared = _drive_item({"id": "local", "name": "x", "remoteItem": {
        "id": "real", "name": "shared.docx", "file": {"mimeType": "application/msword"},
        "parentReference": {"driveId": "owner-drive"}}})
    assert shared["id"] == "real" and shared["drive_id"] == "owner-drive" and shared["shared"] is True


def _settings(tmp_path):
    return Settings(data_dir=tmp_path, ms_client_id="cid", google_client_id="g", google_client_secret="s")


def test_store_roundtrip_and_resolution(tmp_path):
    mgr = AccountManager(_settings(tmp_path))
    a = Account(id="a1", provider="m365", label="work", email="me@corp.com", tokens={"refresh_token": "r"})
    b = Account(id="b2", provider="m365", label="work2", email="me@other.com")
    c = Account(id="c3", provider="google", label="home", email="me@gmail.com")
    for acct in (a, b, c):
        mgr._accounts[acct.id] = acct
    mgr.save()
    assert oct(mgr.settings.accounts_file.stat().st_mode & 0o777) == "0o600"
    mgr2 = AccountManager(_settings(tmp_path))
    assert {x.id for x in mgr2.list()} == {"a1", "b2", "c3"}
    assert mgr2.get("WORK").id == "a1"
    assert mgr2.get("me@gmail.com").id == "c3"
    assert mgr2.get("b2").label == "work2"
    with pytest.raises(ValueError):
        mgr2.get("nope")
    assert mgr2._unique_label("work") == "work-2"


def test_refresh_failure_flags_reauth(tmp_path):
    def handler(request):
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "expired"})

    mgr = AccountManager(_settings(tmp_path), http=httpx.Client(transport=httpx.MockTransport(handler)))
    acct = Account(id="a1", provider="m365", label="work", tokens={"refresh_token": "r", "expires_at": 0})
    mgr._accounts["a1"] = acct
    flagged = []
    mgr.on_reauth_needed(flagged.append)
    with pytest.raises(oauth.ReauthRequired):
        mgr.access_token(acct)
    assert acct.state == STATE_NEEDS_REAUTH and flagged == [acct]
    saved = json.loads(mgr.settings.accounts_file.read_text())
    assert saved["accounts"][0]["needs_reauth"] is True
    with pytest.raises(oauth.ReauthRequired):  # no second notification
        mgr.access_token(acct)
    assert len(flagged) == 1


def test_refresh_success_and_api_retry(tmp_path):
    calls = {"token": 0, "api": 0}

    def handler(request):
        if "oauth2" in request.url.path:
            calls["token"] += 1
            return httpx.Response(200, json={"access_token": f"t{calls['token']}", "expires_in": 3600})
        calls["api"] += 1
        if request.headers["authorization"] == "Bearer t1":
            return httpx.Response(401, json={"error": {"message": "expired"}})
        return httpx.Response(200, json={"unreadItemCount": 4})

    mgr = AccountManager(_settings(tmp_path), http=httpx.Client(transport=httpx.MockTransport(handler)))
    acct = Account(id="a1", provider="m365", label="work", tokens={"refresh_token": "r", "expires_at": 0})
    mgr._accounts["a1"] = acct
    assert mgr.provider(acct).unread_count(mgr.api(acct)) == 4
    assert calls == {"token": 2, "api": 2}
    assert acct.tokens["refresh_token"] == "r" and acct.tokens["expires_at"] > time.time()


def test_placeholder_google_not_configured_microsoft_uses_public_client():
    from email_mcp.config import MS_PUBLIC_CLIENT_ID, PROJECT_ROOT
    from email_mcp.providers import get_provider

    example = Settings.from_env(parse_exports(PROJECT_ROOT / "exports.example"))
    # Google placeholder -> not configured; Microsoft falls back to the public client.
    assert not get_provider("google").is_configured(example)
    assert example.ms_shared_client and example.ms_client_id == MS_PUBLIC_CLIENT_ID
    assert get_provider("m365").is_configured(example)
    cfg = get_provider("m365").oauth_config(example)
    assert cfg.client_id == MS_PUBLIC_CLIENT_ID and cfg.client_secret == ""


def test_base_scopes_exclude_admin_gated_file_scopes():
    from email_mcp.providers.microsoft import SCOPES

    assert "Files.Read.All" not in SCOPES and "Sites.Read.All" not in SCOPES
    assert "Mail.ReadWrite" in SCOPES and "Calendars.ReadWrite" in SCOPES


def test_ms_extra_scopes_added_to_login_and_pick_file_api(tmp_path):
    from email_mcp.accounts import Account, AccountManager
    from email_mcp.providers import get_provider

    # No extra scopes: login stays minimal, file access uses the browser broker.
    s = Settings.from_env({"MS_CLIENT_ID": "cid"})
    assert s.ms_extra_scopes == ()
    cfg = get_provider("m365").oauth_config(s)
    assert "Files.Read.All" not in cfg.scopes

    # Opted in: scopes are requested at login and file_api uses the OAuth token.
    s2 = Settings.from_env({"MS_CLIENT_ID": "cid", "MS_EXTRA_SCOPES": "Files.Read.All, Sites.Read.All",
                            "EMAIL_MCP_DATA_DIR": str(tmp_path)})
    assert s2.ms_extra_scopes == ("Files.Read.All", "Sites.Read.All")
    assert "Sites.Read.All" in get_provider("m365").oauth_config(s2).scopes
    mgr = AccountManager(s2, http=httpx.Client())
    acct = Account("a1", "m365", "work", "w@x.com")
    mgr._accounts["a1"] = acct
    assert mgr.file_api(acct)._token is None  # OAuth token, not the browser broker


def test_browser_session_account(tmp_path):
    import pytest as _pytest

    def handler(req):
        if req.url.path.endswith("/me"):
            assert req.headers["authorization"] == "Bearer browsertok"
            return httpx.Response(200, json={"mail": "nickg@simetric.com"})
        return httpx.Response(404, json={"error": {"message": "unmocked"}})

    class FakeBroker:
        def __init__(self):
            self.logged = []
        def login_interactive(self, profile_dir, timeout, label="account"):
            self.logged.append(label)
            profile_dir.mkdir(parents=True, exist_ok=True)
        def get_token(self, account, capability="any"):
            return "browsertok"
        def session_email(self, account_id):
            return ""  # force fallback to Graph /me in this test
        def invalidate(self, account_id):
            pass

    s = Settings(data_dir=tmp_path, ms_client_id="x")
    mgr = AccountManager(s, http=httpx.Client(transport=httpx.MockTransport(handler)))
    mgr._broker = FakeBroker()

    # Google has no browser-session mode.
    with _pytest.raises(ValueError):
        mgr.add_account("google", "g", auth_mode="browser")

    acct = mgr.add_account("m365", "Sim", auth_mode="browser")
    assert acct.browser_session and acct.email == "nickg@simetric.com" and acct.tokens == {}
    assert mgr._broker.logged == ["Sim"]

    # auth_mode persists and api/access_token run on the browser token, not OAuth.
    mgr2 = AccountManager(s, http=httpx.Client(transport=httpx.MockTransport(handler)))
    mgr2._broker = FakeBroker()
    a2 = mgr2.get("Sim")
    assert a2.browser_session
    assert mgr2.api(a2)._token == "browsertok"
    assert mgr2.access_token(a2) == "browsertok"
    assert mgr2.provider(a2).unread_count  # sanity: provider resolves


def test_browser_session_expiry_flags_reauth(tmp_path):
    from email_mcp import oauth as _oauth
    from email_mcp.browser import BrowserAuthError

    class DeadBroker:
        def get_token(self, account, capability="any"):
            raise BrowserAuthError("session expired")
        def invalidate(self, account_id):
            pass

    mgr = AccountManager(Settings(data_dir=tmp_path), http=httpx.Client())
    mgr._broker = DeadBroker()
    acct = Account("a1", "m365", "Sim", "x@y.com", auth_mode="browser")
    mgr._accounts["a1"] = acct
    flagged = []
    mgr.on_reauth_needed(flagged.append)
    with pytest.raises(_oauth.ReauthRequired):
        mgr.api(acct)
    assert acct.state == STATE_NEEDS_REAUTH and flagged == [acct]


def test_broker_token_pool_selects_by_capability(tmp_path):
    import base64 as _b64
    import json as _json
    import time as _time

    from email_mcp.browser import GraphTokenBroker, _Token

    def mk(scopes):
        p = _b64.urlsafe_b64encode(_json.dumps({"exp": int(_time.time()) + 3600, "scp": scopes}).encode())
        return "h." + p.decode().rstrip("=") + ".s"

    files_t = mk("Files.ReadWrite.All Sites.ReadWrite.All Calendars.Read")
    mail_t = mk("Mail.ReadWrite Mail.Send Calendars.Read")
    broker = GraphTokenBroker(Settings(data_dir=tmp_path))
    broker._add("a1", [_Token(files_t), _Token(mail_t)])

    class Acct:
        id = "a1"
        label = "x"

    # Pool already has suitable tokens, so no browser is launched.
    assert broker.get_token(Acct(), "files") == files_t
    assert broker.get_token(Acct(), "mail") == mail_t
    assert broker.get_token(Acct(), "mail_send") == mail_t
    assert broker.get_token(Acct(), "files") in (files_t,)
    # Calendars.Read grants calendar read but not calendar_write.
    assert broker.capabilities("a1") == {"mail", "mail_send", "calendar", "files"}

    # A capability with no matching scope and no usable profile surfaces an error
    # rather than silently returning a wrong-scoped token.
    broker2 = GraphTokenBroker(Settings(data_dir=tmp_path))
    broker2._add("a2", [_Token(files_t)])

    class Acct2:
        id = "a2"
        label = "y"

    with pytest.raises(Exception):
        broker2.get_token(Acct2(), "mail")


def test_browser_mail_routes_to_scraper(tmp_path):
    from email_mcp.accounts import Account, AccountManager

    class FakeBroker:
        def __init__(self):
            self.full = None  # set to return a full body
        def get_token(self, account, capability="any"):
            return "t"
        def invalidate(self, account_id):
            pass
        def scrape_inbox(self, account, unread_only=False, limit=25):
            msgs = [
                {"id": "C1", "from": "Jen", "subject": "Hi", "date": "2026-12-01T10:00:00Z",
                 "snippet": "yo", "unread": True, "to": "", "thread_id": None},
                {"id": "C2", "from": "Bob", "subject": "Old", "date": "2026-11-01T10:00:00Z",
                 "snippet": "x", "unread": False, "to": "", "thread_id": None},
            ]
            return [m for m in msgs if (m["unread"] or not unread_only)][:limit]
        def scrape_message(self, account, summary, max_chars=20000):
            return self.full

    mgr = AccountManager(Settings(data_dir=tmp_path), http=httpx.Client())
    mgr._broker = FakeBroker()
    acct = Account("a1", "m365", "Sim", "x@sim.com", auth_mode="browser")
    mgr._accounts["a1"] = acct

    assert [m["subject"] for m in mgr.mail_summaries(acct, False, 25, None)] == ["Hi", "Old"]
    assert [m["subject"] for m in mgr.mail_summaries(acct, True, 25, None)] == ["Hi"]
    assert mgr.mail_unread_count(acct) == 1

    # Full body unavailable -> preview fallback with a note.
    gm = mgr.mail_message(acct, "C1", 20000)
    assert gm["body"] == "yo" and "preview only" in gm["note"]

    # Full body available -> returned, no fallback note.
    mgr._broker.full = {"body": "Full message text here", "body_truncated": False}
    gm2 = mgr.mail_message(acct, "C1", 20000)
    assert gm2["body"] == "Full message text here" and "note" not in gm2 and gm2["subject"] == "Hi"
    with pytest.raises(ValueError):  # search not supported when scraping
        mgr.mail_summaries(acct, False, 25, "term")
    with pytest.raises(ValueError):  # read-only
        mgr.require_mail_write(acct)
    assert not mgr.mail_scraped(Account("b", "m365", "O", "o@x.com"))  # OAuth account


def test_poll_interval_persists(tmp_path):
    from email_mcp.accounts import AccountManager
    from email_mcp.poller import Poller

    s = Settings(data_dir=tmp_path)
    mgr = AccountManager(s, http=httpx.Client())
    Poller(mgr, 300).set_interval(120)
    assert mgr.get_pref("poll_interval") == 120

    reloaded = AccountManager(s, http=httpx.Client())  # reads accounts.json fresh
    assert reloaded.get_pref("poll_interval") == 120
    assert reloaded.get_pref("missing", 7) == 7


def test_set_interval_reschedules_without_checking(tmp_path):
    import time as _time

    from email_mcp.accounts import AccountManager
    from email_mcp.poller import Poller

    mgr = AccountManager(Settings(data_dir=tmp_path), http=httpx.Client())
    poller = Poller(mgr, interval=1000)
    checks = {"n": 0}
    real = poller.check
    poller.check = lambda ref=None: (checks.__setitem__("n", checks["n"] + 1), real(ref))[1]
    poller.start()
    try:
        _time.sleep(0.5)  # startup does one check, then sleeps for `interval`
        assert checks["n"] == 1

        poller.set_interval(60)  # must reschedule promptly, not run a check
        _time.sleep(0.4)
        assert checks["n"] == 1
        assert poller.next_check <= _time.time() + 61

        poller.trigger()  # explicit check-now still runs a check
        _time.sleep(0.4)
        assert checks["n"] == 2
    finally:
        poller.stop()


def test_poller_detects_new_mail(tmp_path):
    from email_mcp.accounts import Account, AccountManager
    from email_mcp.poller import Poller

    batches = [
        [{"id": "", "from": "Jen", "subject": "Hi", "date": "2026-12-01T10:00:00Z", "snippet": "", "unread": True}],
        [{"id": "", "from": "Jen", "subject": "Hi", "date": "2026-12-01T10:00:00Z", "snippet": "", "unread": True},
         {"id": "", "from": "Bob", "subject": "New!", "date": "2026-12-01T11:00:00Z", "snippet": "", "unread": True}],
    ]
    calls = {"n": 0}

    class FakeBroker:
        def get_token(self, account, capability="any"):
            return "t"
        def session_email(self, account_id):
            return ""
        def invalidate(self, account_id):
            pass
        def scrape_inbox(self, account, unread_only=False, limit=25):
            b = batches[min(calls["n"], len(batches) - 1)]
            calls["n"] += 1
            return list(b)

    mgr = AccountManager(Settings(data_dir=tmp_path), http=httpx.Client())
    mgr._broker = FakeBroker()
    acct = Account("a1", "m365", "Sim", "x@sim.com", auth_mode="browser")
    mgr._accounts["a1"] = acct
    poller = Poller(mgr, 3600)

    assert poller.check("a1") == []  # first check only seeds
    new = poller.check("a1")
    # The second batch's new message is reported even though every id is empty.
    assert [m["subject"] for m in new] == ["New!"]
    assert acct.unread == 2


def test_parse_messages_owa_shapes():
    from email_mcp.browser import parse_messages

    # EWS / FindConversation-style (Outlook on the web).
    ews = {"Body": {"Conversations": [
        {"ConversationId": {"Id": "AAQk123"}, "ConversationTopic": "Lunch?",
         "UniqueSenders": ["Jen David"], "LastDeliveryTime": "2026-12-01T10:00:00Z",
         "Preview": "Are you free", "ReadFlag": False},
        {"ConversationId": {"Id": "AAQk999"}, "ConversationTopic": "Invoice",
         "UniqueSenders": ["Accounts"], "LastDeliveryTime": "2026-11-30T09:00:00Z",
         "Preview": "See attached", "ReadFlag": True},
    ]}}
    msgs = parse_messages(ews)
    assert {m["subject"] for m in msgs} == {"Lunch?", "Invoice"}
    lunch = next(m for m in msgs if m["subject"] == "Lunch?")
    assert lunch["id"] == "AAQk123" and lunch["from"] == "Jen David" and lunch["unread"] is True
    assert lunch["snippet"] == "Are you free"
    assert next(m for m in msgs if m["subject"] == "Invoice")["unread"] is False

    # Graph-ish message shape nested arbitrarily.
    graphish = {"value": [{"id": "m1", "subject": "Hi", "receivedDateTime": "2026-12-01T12:00:00Z",
                           "from": {"emailAddress": {"name": "Bob", "address": "bob@x.com"}},
                           "bodyPreview": "yo", "isRead": False}]}
    g = parse_messages(graphish)
    assert len(g) == 1 and g[0]["from"] == "Bob <bob@x.com>" and g[0]["unread"] is True

    # Noise (no subject/sender, or no date/id) is ignored.
    assert parse_messages({"foo": 1, "items": [{"color": "red"}, {"Subject": "x"}]}) == []


def test_parse_message_full_body():
    from email_mcp.browser import parse_messages

    # An opened message (GetConversationItems-style) carries a full HTML body.
    opened = {"Items": [{
        "ItemId": {"Id": "AAQk123"}, "Subject": "TeleSense sensors",
        "From": {"Mailbox": {"Name": "Shalin Parmar", "Address": "shalin@upl.com"}},
        "DateTimeReceived": "2026-12-01T13:35:00Z",
        "Body": {"BodyType": "HTML",
                 "Value": "<div>Hi Nick,</div><div>Please add detail.</div><p>Thanks &amp; regards</p>"},
    }]}
    msgs = parse_messages(opened)
    assert len(msgs) == 1
    assert msgs[0]["body"] == "Hi Nick,\nPlease add detail.\nThanks & regards"

    # Graph-style body shape.
    g = parse_messages({"id": "m1", "subject": "x", "receivedDateTime": "2026-12-01T00:00:00Z",
                        "from": {"emailAddress": {"name": "A", "address": "a@b.com"}},
                        "body": {"contentType": "text", "content": "plain line"}})
    assert g[0]["body"] == "plain line"


def test_jwt_helpers():
    import base64 as b64
    import json as _json

    from email_mcp.browser import jwt_expiry, jwt_scopes

    payload = b64.urlsafe_b64encode(_json.dumps({"exp": 1893456000, "scp": "Files.Read.All Sites.Read.All"}).encode())
    token = "h." + payload.decode().rstrip("=") + ".sig"
    assert jwt_expiry(token) == 1893456000.0
    assert jwt_scopes(token) == ["Files.Read.All", "Sites.Read.All"]
    assert jwt_expiry("not-a-jwt") is None and jwt_scopes("not-a-jwt") == []


def test_explicit_ms_client_id_overrides_public_client():
    s = Settings.from_env({"MS_CLIENT_ID": "3f1c2a9e-1111-2222-3333-444455556666"})
    assert not s.ms_shared_client and s.ms_client_id == "3f1c2a9e-1111-2222-3333-444455556666"
    g = Settings.from_env({"GOOGLE_CLIENT_ID": "x.apps.googleusercontent.com", "GOOGLE_CLIENT_SECRET": "GOCSPX-real"})
    from email_mcp.providers import get_provider

    assert get_provider("google").is_configured(g)
