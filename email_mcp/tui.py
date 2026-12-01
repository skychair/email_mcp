"""Curses interface: status panel, actions panel and log panel."""

from __future__ import annotations

import curses
import logging
import os
import queue
import textwrap
import threading
import time
from datetime import datetime
from typing import Callable

from email_mcp.accounts import (
    STATE_AUTHENTICATING,
    STATE_ERROR,
    STATE_NEEDS_REAUTH,
    STATE_OK,
    Account,
    AccountManager,
)
from email_mcp.config import Settings
from email_mcp.logbuffer import BufferHandler
from email_mcp.mcp_server import McpServerThread
from email_mcp.poller import Poller
from email_mcp.providers import PROVIDERS

log = logging.getLogger(__name__)

# Make Esc responsive in dialogs (default delay is 1s).
os.environ.setdefault("ESCDELAY", "25")

C_OK, C_WARN, C_ERR, C_TITLE, C_DIM, C_SEL = range(1, 7)
ESC = 27


def _ago(ts: float | None) -> str:
    if not ts:
        return "never"
    secs = int(time.time() - ts)
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    return f"{secs // 3600}h ago"


class App:
    def __init__(
        self,
        settings: Settings,
        manager: AccountManager,
        poller: Poller,
        mcp: McpServerThread,
        logs: BufferHandler,
    ):
        self.settings = settings
        self.manager = manager
        self.poller = poller
        self.mcp = mcp
        self.logs = logs
        self.events: queue.Queue[tuple[str, Account]] = queue.Queue()
        self.selected = 0
        self.log_scroll = 0
        self.running = True
        self.busy: set[str] = set()
        self.reauthing: set[str] = set()
        self._pending_reauth: dict[str, Account] = {}
        self._pending_since = 0.0
        self.actions: list[tuple[str, str, Callable[[], None]]] = [
            ("a", "Add account", self.action_add),
            ("r", "Re-authenticate account", self.action_reauth),
            ("d", "Remove account", self.action_remove),
            ("c", "Check mail now", self.action_check),
            ("p", "Pause / resume polling", self.action_toggle_poll),
            ("i", "Set poll interval", self.action_interval),
            ("m", "MCP connection info", self.action_mcp_info),
            ("l", "Clear log", self.action_clear_log),
            ("q", "Quit", self.action_quit),
        ]
        manager.on_reauth_needed(lambda acct: self.events.put(("reauth", acct)))

    # ------------------------------------------------------------------ main
    def run(self) -> None:
        curses.wrapper(self._main)

    def _main(self, stdscr: "curses.window") -> None:
        self.scr = stdscr
        curses.curs_set(0)
        stdscr.keypad(True)
        stdscr.timeout(250)
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(C_OK, curses.COLOR_GREEN, -1)
            curses.init_pair(C_WARN, curses.COLOR_YELLOW, -1)
            curses.init_pair(C_ERR, curses.COLOR_RED, -1)
            curses.init_pair(C_TITLE, curses.COLOR_CYAN, -1)
            curses.init_pair(C_DIM, curses.COLOR_BLUE, -1)
            curses.init_pair(C_SEL, curses.COLOR_BLACK, curses.COLOR_CYAN)
        log.info("email_mcp started. MCP server at %s", self.settings.mcp_url)
        # Accounts that were already flagged when the app last exited.
        for acct in self.manager.list():
            if acct.state == STATE_NEEDS_REAUTH:
                self.events.put(("reauth", acct))
        while self.running:
            self.draw()
            self._handle_events()
            ch = stdscr.getch()
            if ch != -1:
                self.handle_key(ch)

    def _handle_events(self) -> None:
        """Batch every pending re-auth request into a single prompt."""
        while True:
            try:
                kind, acct = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "reauth":
                self._pending_reauth[acct.id] = acct
                self._pending_since = time.time()
        # Debounce: several accounts often fail together (e.g. at startup).
        if not self._pending_reauth or time.time() - self._pending_since < 1.0:
            return
        accts = [
            a for a in self._pending_reauth.values()
            if a.state == STATE_NEEDS_REAUTH and a.id not in self.reauthing
        ]
        self._pending_reauth.clear()
        if not accts:
            return
        listing = "\n".join(f"  - {a.label} ({a.email or a.provider}): {a.state_detail[:70]}" for a in accts)
        noun = "This account needs" if len(accts) == 1 else f"These {len(accts)} accounts need"
        if self.confirm(
            "Re-authentication required",
            f"{noun} you to log in again:\n{listing}\n\nOpen the login browser now? (one window at a time)",
        ):
            self._start_reauth(*accts)
        else:
            log.info("Re-auth postponed for %s; use 'Re-authenticate account' (r) later",
                     ", ".join(a.label for a in accts))

    def handle_key(self, ch: int) -> None:
        if ch in (curses.KEY_UP, ord("k")):
            self.selected = (self.selected - 1) % len(self.actions)
        elif ch in (curses.KEY_DOWN, ord("j")):
            self.selected = (self.selected + 1) % len(self.actions)
        elif ch in (curses.KEY_ENTER, 10, 13):
            self.actions[self.selected][2]()
        elif ch == curses.KEY_PPAGE:
            self.log_scroll += 10
        elif ch == curses.KEY_NPAGE:
            self.log_scroll = max(0, self.log_scroll - 10)
        elif ch == curses.KEY_END:
            self.log_scroll = 0
        elif ch == curses.KEY_RESIZE:
            curses.update_lines_cols()
        else:
            for i, (key, _, fn) in enumerate(self.actions):
                if ch in (ord(key), ord(key.upper())):
                    self.selected = i
                    fn()
                    break

    # --------------------------------------------------------------- drawing
    def put(self, y: int, x: int, text: str, attr: int = 0, width: int | None = None) -> None:
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        maxlen = (w - x) if width is None else min(width, w - x)
        if y == h - 1:
            maxlen -= 1  # writing the bottom-right cell raises
        if maxlen <= 0:
            return
        try:
            self.scr.addnstr(y, x, text, maxlen, attr)
        except curses.error:
            pass

    def box(self, y: int, x: int, h: int, w: int, title: str, active: bool = False) -> None:
        if h < 2 or w < 2:
            return
        try:
            win = self.scr.derwin(h, w, y, x)
            win.attrset(curses.color_pair(C_TITLE) if active else 0)
            win.box()
            win.attrset(0)
        except curses.error:
            return
        self.put(y, x + 2, f" {title} ", curses.color_pair(C_TITLE) | curses.A_BOLD)

    def draw(self) -> None:
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 12 or w < 60:
            self.put(0, 0, "Terminal too small (need 60x12)")
            scr.refresh()
            return
        accounts = self.manager.list()
        status_h = min(max(6, len(accounts) + 5), h // 2)
        self.draw_status(0, 0, status_h, w, accounts)
        actions_w = 32
        body_h = h - status_h - 1
        self.draw_actions(status_h, 0, body_h, actions_w)
        self.draw_log(status_h, actions_w, body_h, w - actions_w)
        help_text = " ↑/↓ select · Enter run · hotkeys in [ ] · PgUp/PgDn scroll log · End = latest "
        self.put(h - 1, 0, help_text.ljust(w), curses.color_pair(C_DIM))
        scr.refresh()

    def draw_status(self, y: int, x: int, h: int, w: int, accounts: list[Account]) -> None:
        self.box(y, x, h, w, "Status")
        if self.mcp.running:
            mcp = (f"MCP: {self.settings.mcp_url}", curses.color_pair(C_OK))
        elif self.mcp.error:
            mcp = (f"MCP: ERROR {self.mcp.error}", curses.color_pair(C_ERR))
        else:
            mcp = ("MCP: starting…", curses.color_pair(C_WARN))
        self.put(y + 1, x + 2, mcp[0], mcp[1] | curses.A_BOLD)
        if self.poller.paused:
            poll = "Polling: PAUSED"
        else:
            nxt = max(0, int(self.poller.next_check - time.time()))
            poll = f"Polling every {self.poller.interval}s · next in {nxt}s"
        auth = " · auth token on" if self.settings.mcp_auth_token else ""
        self.put(y + 1, x + 2 + len(mcp[0]) + 3, poll + auth)

        header = f"{'Label':<18} {'Type':<7} {'Email':<34} {'State':<15} {'Unread':>6}  Last check"
        self.put(y + 2, x + 2, header, curses.A_UNDERLINE, w - 4)
        if not accounts:
            self.put(y + 3, x + 2, "No accounts yet - press [a] to add one.", curses.color_pair(C_WARN))
        rows = h - 4
        for i, a in enumerate(accounts[:rows]):
            state = a.state
            attr = {
                STATE_OK: curses.color_pair(C_OK),
                STATE_NEEDS_REAUTH: curses.color_pair(C_ERR) | curses.A_BOLD,
                STATE_AUTHENTICATING: curses.color_pair(C_WARN),
                STATE_ERROR: curses.color_pair(C_ERR),
            }.get(state, 0)
            unread = "-" if a.unread is None else str(a.unread)
            ptype = f"{a.provider}·b" if a.browser_session else a.provider
            line = f"{a.label[:18]:<18} {ptype:<7} {(a.email or '?')[:34]:<34} "
            self.put(y + 3 + i, x + 2, line, 0, w - 4)
            self.put(y + 3 + i, x + 2 + len(line), f"{state:<15}", attr)
            tail = f" {unread:>6}  {_ago(a.last_check)}"
            if a.state_detail and state != STATE_OK:
                tail += f"  ({a.state_detail})"
            self.put(y + 3 + i, x + 2 + len(line) + 15, tail, 0, w - 4 - len(line) - 15)
        if len(accounts) > rows:
            self.put(y + h - 1, x + w - 20, f" +{len(accounts) - rows} more ")

    def draw_actions(self, y: int, x: int, h: int, w: int) -> None:
        self.box(y, x, h, w, "Actions", active=True)
        for i, (key, label, _) in enumerate(self.actions):
            if i >= h - 2:
                break
            attr = curses.color_pair(C_SEL) | curses.A_BOLD if i == self.selected else 0
            self.put(y + 1 + i, x + 1, f" [{key}] {label}".ljust(w - 2), attr, w - 2)
        if self.busy:
            self.put(y + h - 2, x + 2, f"busy: {len(self.busy)} task(s)", curses.color_pair(C_WARN), w - 4)

    def draw_log(self, y: int, x: int, h: int, w: int) -> None:
        title = "Log" + (f" (scrolled +{self.log_scroll})" if self.log_scroll else "")
        self.box(y, x, h, w, title)
        inner_w, inner_h = w - 4, h - 2
        lines: list[tuple[str, int]] = []
        for rec in list(self.logs.records):
            stamp = datetime.fromtimestamp(rec.time).strftime("%H:%M:%S")
            attr = 0
            if rec.level >= logging.ERROR:
                attr = curses.color_pair(C_ERR)
            elif rec.level >= logging.WARNING:
                attr = curses.color_pair(C_WARN)
            elif rec.level <= logging.DEBUG:
                attr = curses.color_pair(C_DIM)
            text = f"{stamp} {logging.getLevelName(rec.level)[:4]} {rec.message}"
            wrapped = textwrap.wrap(text, inner_w, subsequent_indent="   ") or [""]
            lines.extend((ln, attr) for ln in wrapped)
        max_scroll = max(0, len(lines) - inner_h)
        self.log_scroll = min(self.log_scroll, max_scroll)
        end = len(lines) - self.log_scroll
        visible = lines[max(0, end - inner_h):end]
        for i, (ln, attr) in enumerate(visible):
            self.put(y + 1 + i, x + 2, ln, attr, inner_w)

    # ---------------------------------------------------------------- modals
    def _modal_frame(self, title: str, lines: list[str], width: int) -> tuple[int, int, int, int]:
        h, w = self.scr.getmaxyx()
        mw = min(max(width, len(title) + 6), w - 4)
        mh = min(len(lines) + 2, h - 2)
        my, mx = (h - mh) // 2, (w - mw) // 2
        for row in range(mh):
            self.put(my + row, mx, " " * mw)
        self.box(my, mx, mh, mw, title, active=True)
        for i, ln in enumerate(lines[: mh - 2]):
            self.put(my + 1 + i, mx + 2, ln, 0, mw - 4)
        return my, mx, mh, mw

    def select(self, title: str, options: list[str]) -> int | None:
        idx = 0
        width = max((len(o) for o in options), default=20) + 10
        while True:
            self.draw()
            my, mx, _, mw = self._modal_frame(title, [""] * len(options) + ["", "Enter = choose · Esc = cancel"], width)
            for i, opt in enumerate(options):
                attr = curses.color_pair(C_SEL) | curses.A_BOLD if i == idx else 0
                self.put(my + 1 + i, mx + 2, f" {opt} ".ljust(mw - 4), attr, mw - 4)
            self.scr.refresh()
            ch = self.scr.getch()
            if ch in (curses.KEY_UP, ord("k")):
                idx = (idx - 1) % len(options)
            elif ch in (curses.KEY_DOWN, ord("j")):
                idx = (idx + 1) % len(options)
            elif ch in (curses.KEY_ENTER, 10, 13):
                return idx
            elif ch in (ESC, ord("q")):
                return None
            elif ord("1") <= ch <= ord("9") and ch - ord("1") < len(options):
                return ch - ord("1")

    def prompt(self, title: str, label: str, default: str = "") -> str | None:
        buf = list(default)
        curses.curs_set(1)
        try:
            while True:
                self.draw()
                text = "".join(buf)
                my, mx, _, mw = self._modal_frame(title, [label, "", "", "Enter = OK · Esc = cancel"], 60)
                field_w = mw - 6
                shown = text[-(field_w - 1):]
                self.put(my + 3, mx + 2, "> " + shown.ljust(field_w - 2), curses.A_UNDERLINE, mw - 4)
                try:
                    self.scr.move(my + 3, mx + 4 + len(shown))
                except curses.error:
                    pass
                self.scr.refresh()
                try:
                    ch = self.scr.get_wch()
                except curses.error:  # timeout with no key pressed
                    continue
                if isinstance(ch, str):
                    code = ord(ch)
                    if code in (10, 13):
                        return text
                    if code == ESC:
                        return None
                    if code in (8, 127):
                        if buf:
                            buf.pop()
                    elif code == 21:  # Ctrl-U
                        buf.clear()
                    elif ch.isprintable():
                        buf.append(ch)
                elif ch in (curses.KEY_ENTER,):
                    return text
                elif ch in (curses.KEY_BACKSPACE,):
                    if buf:
                        buf.pop()
        except curses.error:
            return None
        finally:
            curses.curs_set(0)

    def confirm(self, title: str, message: str) -> bool:
        lines = []
        for para in message.split("\n"):
            lines.extend(textwrap.wrap(para, 64) or [""])
        lines += ["", "[y] Yes   [n] No"]
        while True:
            self.draw()
            self._modal_frame(title, lines, 70)
            self.scr.refresh()
            ch = self.scr.getch()
            if ch in (ord("y"), ord("Y")):
                return True
            if ch in (ord("n"), ord("N"), ESC):
                return False

    def choose_account(self, title: str) -> Account | None:
        accounts = self.manager.list()
        if not accounts:
            log.warning("No accounts configured yet")
            return None
        idx = self.select(title, [f"{a.label} [{a.provider}] {a.email} ({a.state})" for a in accounts])
        return None if idx is None else accounts[idx]

    # ----------------------------------------------------------- background
    def background(self, key: str, fn: Callable[[], None]) -> None:
        if key in self.busy:
            log.warning("%s is already running", key)
            return
        self.busy.add(key)

        def runner() -> None:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                log.error("%s failed: %s", key, exc)
            finally:
                self.busy.discard(key)

        threading.Thread(target=runner, name=key, daemon=True).start()

    # --------------------------------------------------------------- actions
    def action_add(self) -> None:
        providers = list(PROVIDERS.values())
        idx = self.select("Add account: provider", [p.display_name for p in providers])
        if idx is None:
            return
        provider = providers[idx]
        auth_mode = "oauth"
        if provider.supports_files:  # Microsoft 365: offer a sign-in method
            m = self.select(
                "Sign-in method",
                [
                    "OAuth (normal; may need user/admin consent)",
                    "Browser session (no app consent / admin approval)",
                ],
            )
            if m is None:
                return
            auth_mode = "browser" if m == 1 else "oauth"
        if auth_mode == "oauth" and not provider.is_configured(self.settings):
            log.error("%s is not configured. %s", provider.display_name, provider.config_hint())
            return
        count = sum(1 for a in self.manager.list() if a.provider == provider.key)
        label = self.prompt("Add account", "Label for this account (e.g. work, personal):", f"{provider.key}-{count + 1}")
        if label is None:
            return

        def work() -> None:
            acct = self.manager.add_account(provider.key, label, auth_mode)
            self.poller.check(acct.id)

        hint = "sign in to Outlook/Office" if auth_mode == "browser" else "complete the login"
        log.info("Starting %s login for '%s' - %s in the browser window", provider.display_name, label, hint)
        self.background(f"add:{label}", work)

    def _start_reauth(self, *accts: Account) -> None:
        accts = tuple(a for a in accts if a.id not in self.reauthing)
        if not accts:
            log.warning("Re-authentication already in progress")
            return
        self.reauthing.update(a.id for a in accts)

        def work() -> None:
            for acct in accts:
                try:
                    self.manager.reauthenticate(acct.id)
                    self.poller.check(acct.id)
                except Exception as exc:  # noqa: BLE001
                    log.error("Re-auth of %s failed: %s", acct.label, exc)
                finally:
                    self.reauthing.discard(acct.id)

        self.background("reauth:" + ",".join(a.label for a in accts), work)

    def action_reauth(self) -> None:
        acct = self.choose_account("Re-authenticate which account?")
        if acct:
            self._start_reauth(acct)

    def action_remove(self) -> None:
        acct = self.choose_account("Remove which account?")
        if acct and self.confirm("Remove account", f"Remove {acct.display}? Stored tokens will be deleted."):
            self.manager.remove(acct.id)
            self.poller.forget(acct.id)

    def action_check(self) -> None:
        log.info("Manual mail check requested")
        self.poller.trigger()

    def action_toggle_poll(self) -> None:
        self.poller.paused = not self.poller.paused
        log.info("Polling %s", "paused" if self.poller.paused else "resumed")

    def action_interval(self) -> None:
        val = self.prompt("Poll interval", "Seconds between automatic checks (min 30):", str(self.poller.interval))
        if val is None:
            return
        try:
            self.poller.set_interval(int(val))
        except ValueError:
            log.error("Not a number: %r", val)

    def action_mcp_info(self) -> None:
        url = self.settings.mcp_url
        log.info("MCP endpoint (streamable HTTP): %s", url)
        if self.settings.mcp_auth_token:
            log.info(
                'Add to Claude Code: claude mcp add --transport http email-mcp %s --header "Authorization: Bearer $MCP_AUTH_TOKEN"',
                url,
            )
        else:
            log.info("Add to Claude Code: claude mcp add --transport http email-mcp %s", url)

    def action_clear_log(self) -> None:
        self.logs.clear()
        self.log_scroll = 0

    def action_quit(self) -> None:
        if not self.busy or self.confirm("Quit", "Background tasks are still running. Quit anyway?"):
            self.running = False
