import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from email_mcp.accounts import Account, AccountManager
from email_mcp.archive import MAX_ATTEMPTS, Archiver, account_dirname, eml_filename, wanted_items
from email_mcp.browser import BrowserAuthError, GraphTokenBroker, parse_messages
from email_mcp.config import Settings
from email_mcp.poller import Poller

EML = b"From: Jen <jen@x.com>\r\nDate: Tue, 01 Dec 2026 10:00:00 +0000\r\nSubject: Lunch / today?\r\n\r\nhi\r\n"


def _msg(ident, **kw):
    return {"id": ident, "thread_id": ident, "from": "Jen", "to": "", "subject": "Lunch",
            "date": "2026-12-01T10:00:00Z", "snippet": "", "unread": True, **kw}


class FakeBroker:
    def __init__(self, inbox=(), fail=(), sent=()):
        self.inbox, self.fail, self.batches, self.sent = list(inbox), set(fail), [], list(sent)

    def scrape_sent(self, account, limit=100):
        return [dict(m) for m in self.sent]

    def scrape_inbox(self, account, unread_only=False, limit=25):
        return [dict(m) for m in self.inbox if m["unread"] or not unread_only][:limit]

    def download_messages(self, account, items, directory, on_file, on_error, should_stop):
        self.batches.append([i["item_id"] for i in items])
        for item in items:
            if item["item_id"] in self.fail:
                on_error(item, "boom")
                continue
            tmp = directory / f".{item['key']}.part"
            tmp.write_bytes(EML)
            on_file(item, tmp)


def _setup(tmp_path, broker, label="Sim"):
    mgr = AccountManager(Settings(data_dir=tmp_path / "data"), http=httpx.Client())
    mgr._broker = broker
    acct = Account("a1", "m365", label, "x@sim.com", auth_mode="browser")
    mgr._accounts["a1"] = acct
    return mgr, acct, Archiver(mgr, tmp_path / "archive")


def test_archive_dir_setting(tmp_path):
    assert Settings.from_env({}).archive_dir is None
    assert Settings.from_env({"EMAIL_ARCHIVE_DIR": str(tmp_path)}).archive_dir == tmp_path


def test_account_dirname_stays_inside_root():
    names = [account_dirname(Account(i, "m365", label)) for i, label in
             (("1", "Work mail"), ("2", "a/b"), ("3", "a:b"), ("4", ".."), ("5", "../x"))]
    assert names[0] == "Work mail"
    assert len(set(names)) == 5
    assert all("/" not in n and n not in ("", ".", "..") for n in names)


def test_wanted_items_covers_each_message_of_a_conversation():
    conv = _msg("C1", item_ids=["I1", "I2"])
    assert [i["item_id"] for i in wanted_items([conv]).values()] == ["I1", "I2"]
    assert [i["item_id"] for i in wanted_items([_msg("G1")]).values()] == ["G1"]  # Graph listing
    assert wanted_items([_msg("C1", item_ids=[])]) == {}
    assert wanted_items([_msg("X", date="")]) == {}


def test_parse_messages_item_ids():
    msgs = parse_messages({"ConversationId": {"Id": "C1"}, "ConversationTopic": "Hi",
                           "LastDeliveryTime": "2026-12-01T10:00:00Z", "ItemIds": [{"Id": "I1"}, {"Id": "I2"}]})
    assert msgs[0]["id"] == "C1" and msgs[0]["item_ids"] == ["I1", "I2"]


def test_archive_saves_once_and_continues_after_failures(tmp_path):
    broker = FakeBroker(fail=["I2"])
    _, acct, arch = _setup(tmp_path, broker)
    inbox = [_msg("C1", item_ids=["I1", "I2", "I3"])]
    assert arch.archive(acct, inbox) == 2
    files = sorted((tmp_path / "archive" / "Sim").iterdir())
    assert len(files) == 2 and all(f.read_bytes() == EML for f in files)
    assert files[0].name.startswith("2026-12-01_100000_Lunch_today_")
    assert files[0].stat().st_mode & 0o777 == 0o600
    for _ in range(5):
        assert arch.archive(acct, inbox) == 0
    assert broker.batches[1:] == [["I2"]] * (MAX_ATTEMPTS - 1)


def test_eml_filename_rejects_non_email_and_limits_length(tmp_path):
    f = tmp_path / "x"
    f.write_bytes(b"<html>sign in</html>")
    with pytest.raises(ValueError):
        eml_filename(f, "k")
    f.write_bytes("Subject: ".encode() + "é".encode() * 400 + b"\r\n\r\n")
    name = eml_filename(f, "k")
    assert len(name.encode()) < 200 and name.endswith("_k.eml")
    assert re.match(r"20\d\d-\d\d-\d\d_\d{6}_", name)  # no Date header: still timestamped


def test_eml_filenames_of_one_thread_do_not_overlap(tmp_path):
    f = tmp_path / "x"
    names = []
    for key, date in (("k1", "Tue, 01 Dec 2026 10:00:00 +0000"), ("k2", "Tue, 01 Dec 2026 06:30:00 -0500"),
                      ("k3", "Tue, 01 Dec 2026 06:30:00 -0500")):
        f.write_text(f"Subject: Lunch\r\nDate: {date}\r\n\r\n")
        names.append(eml_filename(f, key))
    assert names == ["2026-12-01_100000_Lunch_k1.eml", "2026-12-01_113000_Lunch_k2.eml",
                     "2026-12-01_113000_Lunch_k3.eml"]


def test_poller_archives_read_and_unread_without_leaking_item_ids(tmp_path):
    broker = FakeBroker([_msg("C1", item_ids=["I1"]), _msg("C2", item_ids=["I2"], unread=False)])
    mgr, acct, arch = _setup(tmp_path, broker)
    poller = Poller(mgr, 3600, arch)
    arch.start()
    try:
        poller.check()
        broker.inbox.append(_msg("C3", item_ids=["I3"]))
        new = poller.check()
        assert [m["id"] for m in new] == ["C3"] and "item_ids" not in new[0]
        for _ in range(100):
            if len(list((tmp_path / "archive" / "Sim").glob("*.eml"))) == 3:
                break
            threading.Event().wait(0.05)
    finally:
        arch.stop()
        arch.join(2)
    assert sorted(i for b in broker.batches for i in b) == ["I1", "I2", "I3"]
    assert acct.unread == 2
    assert all("item_ids" not in m for m in mgr.mail_summaries(acct, False, 25, None))


# Row 1 has no Download option; row 2 would download its own message, "row2".
PAGE = """<!doctype html><div id=list></div><div id=menus></div><script>
fetch('/owa/service.svc?action=MarkAsRead', {method:'POST'}).catch(()=>{});
fetch('/owa/service.svc', {method:'POST', headers:{action:'UpdateItem'}}).catch(()=>{});
fetch('/gql/graphql', {method:'POST', body:'{"query":"mutation X { y }"}'}).catch(()=>{});
fetch('/owa/service.svc?action=GetItem', {method:'POST'});
setTimeout(() => { list.innerHTML = '<div role=option data-convid=a>one</div><div role=option data-convid=b>two</div>';
  list.children[0].oncontextmenu = () => { menus.innerHTML = '<div role=menuitem>Print</div>'; return false };
  list.children[1].oncontextmenu = () => { menus.innerHTML =
    '<div role=menuitem onclick="sub()">&#xe896; Download</div>'; return false } }, 400);
function sub() { menus.innerHTML +=
  '<div role=menuitem onclick="dl()">Download as EML</div><div role=menuitem>Download as MSG</div>' }
async function dl() { menus.innerHTML = '';
  const r = await fetch('/owa/service.svc/s/DownloadMessage?id=row2&outputFormat=Eml');
  const a = document.createElement('a'); a.download = 'm.eml';
  a.href = URL.createObjectURL(await r.blob()); a.click() }
document.onkeydown = e => { if (e.key == 'Escape') menus.innerHTML = '' }
</script>"""


@pytest.fixture
def outlook():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            hits.append(self.path)
            if "DownloadMessage" in self.path:
                ident = parse_qs(urlparse(self.path).query)["id"][0]
                body = b"<html>error</html>" if ident == "broken" else EML + ident.encode()
                self._send(body, "text/html" if "x=" in self.path else "application/octet-stream")
            else:
                self._send(PAGE.encode(), "text/html")

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            hits.append(f"POST {self.path} {self.headers.get('action', '')}".strip())
            self._send(b"{}", "application/json")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()


def _real_broker(tmp_path, base):
    broker = GraphTokenBroker(Settings(data_dir=tmp_path / "data"))
    broker.inbox_url = base + "/mail/"
    (tmp_path / "data" / "browser-profiles" / "a1").mkdir(parents=True)
    return broker


def test_download_as_eml_in_browser(tmp_path, outlook):
    base, hits = outlook
    _, acct, arch = _setup(tmp_path, _real_broker(tmp_path, base))
    # A thread, one message Outlook can't deliver, and a Graph-style id.
    inbox = [_msg("C1", item_ids=["new", "broken", "old"]), _msg("AA-b_c=")]
    assert arch.archive(acct, inbox) == 3
    files = list((tmp_path / "archive" / "Sim").iterdir())  # no .part left behind
    # Each file is the message asked for, not the one whose row was clicked.
    assert sorted(f.read_bytes() for f in files) == [EML + i for i in (b"AA/b+c=", b"new", b"old")]
    # Reads go through; nothing that changes the mailbox reaches the server.
    assert [h for h in hits if h.startswith("POST")] == ["POST /owa/service.svc?action=GetItem"]


def test_signed_out_session_does_not_count_against_messages(tmp_path, outlook, monkeypatch):
    base, _ = outlook
    broker = _real_broker(tmp_path, base + "/owa/service.svc/s/DownloadMessage?id=broken&x=")  # no inbox here
    monkeypatch.setattr("email_mcp.browser.LOGIN_HOSTS", ("127.0.0.1",))
    original = broker._open_inbox
    monkeypatch.setattr(broker, "_open_inbox", lambda *a: original(*a, timeout=2))
    _, acct, arch = _setup(tmp_path, broker)
    with pytest.raises(BrowserAuthError):
        arch.archive(acct, [_msg("I1"), _msg("I2")])
    assert arch._attempts == {}
