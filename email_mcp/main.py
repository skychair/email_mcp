"""Entry point: ``python -m email_mcp``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time

from email_mcp.config import ConfigError, load_settings


def in_virtualenv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix) or bool(os.environ.get("VIRTUAL_ENV"))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="email_mcp", description="Multi-account email/calendar TUI with an MCP server")
    p.add_argument("--exports", help="path to the exports file (default: ./exports in the repo)")
    p.add_argument("--headless", action="store_true", help="run only the MCP server and poller, no curses UI")
    p.add_argument("--log-level", help="override LOG_LEVEL (DEBUG, INFO, WARNING, ...)")
    p.add_argument("--allow-system-python", action="store_true", help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not in_virtualenv() and not args.allow_system_python:
        print(
            "email_mcp must be run from a Python virtual environment.\n"
            "  python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt\n"
            "See README.md for details.",
            file=sys.stderr,
        )
        return 2
    try:
        settings = load_settings(args.exports)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if args.log_level:
        settings.log_level = args.log_level.upper()

    # Imported late so the venv check above gives a clean error if deps are missing.
    from email_mcp.accounts import AccountManager
    from email_mcp.archive import Archiver
    from email_mcp.logbuffer import setup_logging
    from email_mcp.mcp_server import McpServerThread
    from email_mcp.poller import Poller

    logs = setup_logging(settings.log_level, settings.log_file, console=args.headless)
    log = logging.getLogger("email_mcp")
    manager = AccountManager(settings)
    # A saved runtime override wins over the exports default; CLI/env can force it.
    saved_interval = manager.get_pref("poll_interval")
    interval = settings.poll_interval if "POLL_INTERVAL_SECONDS" in os.environ else (saved_interval or settings.poll_interval)
    archiver = Archiver(manager, settings.archive_dir) if settings.archive_dir else None
    poller = Poller(manager, max(30, int(interval)), archiver)
    mcp = McpServerThread(settings, manager, poller)
    mcp.start()
    if archiver:
        archiver.start()
    poller.start()

    if settings.ms_shared_client:
        log.info("Microsoft 365: using the built-in public client (no app registration). "
                 "Set MS_CLIENT_ID in exports to use your own app instead.")

    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        log.warning("No DISPLAY/WAYLAND_DISPLAY set: the login browser window cannot open on this machine")

    try:
        if args.headless:
            log.info("Headless mode: MCP server at %s (Ctrl-C to stop)", settings.mcp_url)
            manager.on_reauth_needed(
                lambda a: log.warning("Run the TUI to re-authenticate %s (%s)", a.label, a.email)
            )
            while mcp.is_alive():
                time.sleep(1)
            return 1 if mcp.error else 0
        from email_mcp.tui import App

        App(settings, manager, poller, mcp, logs).run()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        poller.stop()
        if archiver:
            archiver.stop()
        mcp.stop()
        mcp.join(timeout=5)
        for t in threading.enumerate():
            if t.name == "poller":
                t.join(timeout=2)
        if archiver:
            archiver.join(timeout=5)
