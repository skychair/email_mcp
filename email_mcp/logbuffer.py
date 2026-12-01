"""Logging setup: an in-memory ring buffer for the TUI log panel plus a log file."""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path


@dataclass
class LogRecord:
    time: float
    level: int
    name: str
    message: str


class BufferHandler(logging.Handler):
    def __init__(self, capacity: int = 2000):
        super().__init__()
        self.records: deque[LogRecord] = deque(maxlen=capacity)
        self.version = 0
        self._vlock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += f" ({record.exc_info[1]!r})"
            self.records.append(LogRecord(record.created, record.levelno, record.name, msg))
            with self._vlock:
                self.version += 1
        except Exception:  # noqa: BLE001
            self.handleError(record)

    def clear(self) -> None:
        self.records.clear()
        with self._vlock:
            self.version += 1


def setup_logging(level: str, log_file: Path, console: bool) -> BufferHandler:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    buffer = BufferHandler()
    root.addHandler(buffer)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root.addHandler(fh)
    if console:
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
        root.addHandler(sh)
    for noisy in ("httpx", "httpcore", "uvicorn.access", "mcp.server.lowlevel.server"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return buffer
