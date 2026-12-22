from email.message import EmailMessage

import httpx
import pytest

from email_mcp.accounts import Account, AccountManager
from email_mcp.browser import GraphTokenBroker
from email_mcp.config import Settings
from email_mcp.mcp_server import EmailTools
from email_mcp.poller import Poller
from tests.test_archive import FakeBroker, _msg, _setup


def test_sent_mail_goes_to_its_own_directory_without_inbox_mail(tmp_path):
    inbox = [_msg("C1", item_ids=["IN1"])]
    # The Sent Items page also loaded the inbox, and mail that has only just arrived.
    sent = [_msg("C1", item_ids=["IN1", "OUT1"]), _msg("C2", item_ids=["OUT2"]), _msg("C3", item_ids=["IN2"])]
    broker = FakeBroker(inbox + [_msg("C3", item_ids=["IN2"])], sent=sent)
    _, acct, arch = _setup(tmp_path, broker)
    arch.archive(acct, inbox)
    assert arch.archive_sent(acct, inbox) == 2
    assert broker.batches == [["IN1"], ["OUT1", "OUT2"]]
    root = tmp_path / "archive" / "Sim"
    assert len(list(root.glob("*.eml"))) == 1 and len(list((root / "Sent").glob("*.eml"))) == 2
    assert arch.archive_sent(acct, inbox) == 0 and len(broker.batches) == 2


def test_sent_failure_is_logged_once_and_keeps_inbox_working(tmp_path, caplog):
    _, acct, arch = _setup(tmp_path, FakeBroker())

    def boom():
        raise RuntimeError("no Sent Items")

    assert not arch._attempt(acct, "sent mail", boom) and not arch._attempt(acct, "sent mail", boom)
    assert caplog.text.count("no Sent Items") == 1
    assert arch._attempt(acct, "inbox", lambda: None)


def test_oauth_account_lists_sent_items_folder(tmp_path):
    def handler(request):
        assert request.url.path.endswith("/mailFolders/sentitems/messages")
        return httpx.Response(200, json={"value": [{"id": "S1", "receivedDateTime": "2026-12-01T10:00:00Z"}]})

    mgr = AccountManager(Settings(data_dir=tmp_path), http=httpx.Client(transport=httpx.MockTransport(handler)))
    acct = Account("a", "m365", "SS", tokens={"access_token": "t", "expires_at": 9e12})
    assert [m["id"] for m in mgr.sent_items(acct)] == ["S1"]


PAGE = """<!doctype html><div role=tree><div role=treeitem onclick="sent()">Sent Items 3</div></div><script>
const get = f => fetch('/data/' + f);
get('inbox'); if (location.pathname.endsWith('/sentitems') && !%s) get('sent');
if (%s) history.replaceState(0, '', '/mail/');
function sent() { history.pushState(0, '', '/mail/sentitems'); get('sent') }
</script>"""


@pytest.mark.parametrize("redirects", [False, True])
def test_scrape_sent_in_browser(tmp_path, redirects):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            flag = str(redirects).lower()
            ctype, body = "text/html", PAGE % (flag, flag)
            if self.path.startswith("/data/"):
                name = self.path.rsplit("/", 1)[1]
                ctype, body = "application/json", json.dumps(
                    {"ConversationId": {"Id": name}, "ConversationTopic": name, "ItemIds": [{"Id": f"id-{name}"}],
                     "LastDeliveryTime": "2026-12-01T10:00:00Z"})
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        broker = GraphTokenBroker(Settings(data_dir=tmp_path))
        broker.inbox_url, broker.scrape_hosts = f"http://127.0.0.1:{server.server_port}/mail/", ("127.0.0.1",)
        (tmp_path / "browser-profiles" / "a1").mkdir(parents=True)
        got = broker.scrape_sent(Account("a1", "m365", "Sim", auth_mode="browser"))
        assert "id-sent" in [i for m in got for i in m["item_ids"]]
    finally:
        server.shutdown()


@pytest.fixture
def tools(tmp_path):
    mgr = AccountManager(Settings(data_dir=tmp_path / "d", archive_dir=tmp_path / "a"), http=httpx.Client())
    for i, label in (("1", "Sim"), ("2", "ZM")):
        mgr._accounts[i] = Account(i, "m365", label, f"me@{label}.com", auth_mode="browser")

    def put(where, key, day, subject, body):
        m = EmailMessage()
        m["From"], m["To"], m["Subject"], m["Date"] = "a@x.com", "bob@x.com", subject, f"{day:02d} Dec 2026 10:00:00 +0000"
        m.set_content(body)
        path = tmp_path / "a" / where / f"2026-12-{day:02d}_100000_s_{key}.eml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(m.as_bytes())

    put("Sim", "k1", 1, "Invoice", "please pay")
    put("Sim/Sent", "k2", 2, "Re: Invoice", "paid in FULL today")
    put("ZM/Sent", "k3", 3, "Quote", "invoice attached")
    return EmailTools(mgr, Poller(mgr, 3600))


def _ids(tools, account=None, folder="all", query=None, since=None, until=None, limit=20):
    res = tools.search_archive(account, folder, query, since, until, limit)
    assert res["errors"] == []
    return [m["id"] for m in res["messages"]]


def test_search_archive(tools):
    assert _ids(tools) == ["k3", "k2", "k1"]
    assert _ids(tools, folder="sent") == ["k3", "k2"]
    assert _ids(tools, folder="inbox") == ["k1"]
    assert _ids(tools, query="invoice full") == ["k2"]
    assert _ids(tools, account="ZM", query="invoice") == ["k3"]
    assert _ids(tools, since="2026-12-02", until="2026-12-02") == ["k2"]
    assert _ids(tools, limit=1) == ["k3"]
    assert "sent" in tools.search_archive(None, "drafts", None, None, None, 5)["errors"][0]["error"]


def test_get_archived_message(tools):
    m = tools.get_archived_message("Sim", "k2", 4)
    assert m["body"] == "paid" and m["body_truncated"] and m["folder"] == "sent" and m["account"] == "Sim"
    assert not any(k.startswith("_") for k in m)
    with pytest.raises(ValueError):
        tools.get_archived_message("ZM", "k2", 100)  # another account's message


def test_archive_tools_explain_when_off(tmp_path):
    mgr = AccountManager(Settings(data_dir=tmp_path), http=httpx.Client())
    with pytest.raises(ValueError, match="EMAIL_ARCHIVE_DIR"):
        EmailTools(mgr, Poller(mgr, 3600)).search_archive(None, "sent", None, None, None, 5)
