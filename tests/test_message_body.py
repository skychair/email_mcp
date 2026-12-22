from email.message import EmailMessage

import httpx
import pytest

from email_mcp import eml
from email_mcp.accounts import Account, AccountManager
from email_mcp.config import Settings


def _eml(body, day, subject="Lunch", html=False, attach=False):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "Jen <jen@x.com>", "me@x.com", subject
    m["Date"] = f"{day:02d} Dec 2026 10:00:00 +0000"
    m.set_content(body, subtype="html" if html else "plain")
    if attach:
        m.add_attachment(b"12345", maintype="application", subtype="pdf", filename="a.pdf")
    return m.as_bytes()


class Broker:
    """Two entries with the same subject, one of them a thread."""

    def __init__(self, files):
        self.files = files
        self.asked = []

    def scrape_inbox(self, account, unread_only=False, limit=25):
        row = {"from": "Jen", "to": "", "subject": "Lunch", "date": "2026-12-05T10:00:00Z", "unread": True}
        return [{**row, "id": "C1", "thread_id": "C1", "snippet": "prev one", "item_ids": ["I1"]},
                {**row, "id": "C2", "thread_id": "C2", "snippet": "prev two", "item_ids": ["I2", "I3"]}]

    def download_messages(self, account, items, directory, on_file, on_error, should_stop=None):
        for item in items:
            self.asked.append(item["item_id"])
            if item["item_id"] not in self.files:
                on_error(item, "gone")
                continue
            path = directory / item["key"]
            path.write_bytes(self.files[item["item_id"]])
            on_file(item, path)


@pytest.fixture
def setup(tmp_path):
    mgr = AccountManager(Settings(data_dir=tmp_path), http=httpx.Client())
    acct = mgr._accounts["a1"] = Account("a1", "m365", "Sim", "x@sim.com", auth_mode="browser")
    mgr._broker = Broker({"I1": _eml("other lunch", 1), "I2": _eml("older", 2),
                          "I3": _eml("<p>newest &amp; full</p>", 3, html=True, attach=True)})
    return mgr, acct


def test_same_subject_returns_the_message_asked_for(setup):
    mgr, acct = setup
    m = mgr.mail_message(acct, "C1", 20000)
    assert m["body"] == "other lunch" and mgr._broker.asked == ["I1"]
    assert m["id"] == "C1" and m["unread"] is True and "note" not in m and "item_ids" not in m


def test_thread_returns_latest_message(setup):
    mgr, acct = setup
    m = mgr.mail_message(acct, "C2", 6)
    assert m["body"] == "newest" and m["body_truncated"]
    assert m["attachments"] == [{"filename": "a.pdf", "mime_type": "application/pdf", "size": 5}]
    assert "latest of 2" in m["note"]


def test_failed_download_gives_own_preview_never_other_text(setup):
    mgr, acct = setup
    del mgr._broker.files["I3"]  # the older one still downloads
    m = mgr.mail_message(acct, "C2", 20000)
    assert m["body"] == "prev two" and "preview only" in m["note"] and "item_ids" not in m


def test_unknown_charset_and_non_email():
    raw = b"Subject: x\r\nContent-Type: text/plain; charset=bogus\r\n\r\nhi\r\n"
    assert eml.content(eml.parse(raw), 100)["body"] == "hi"
    with pytest.raises(ValueError):
        eml.parse(b"<html>sign in</html>")
