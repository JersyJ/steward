import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from steward.db import LocalDB, default_db_path
from steward.profile import STATE_ENV
from steward.watch import core

LOCK_WAIT = 180
NOTICE_LIMIT = 20
NOTICE_LINES = 12
NOTICE_ID_CHARS = 16
PROBLEM_NOTICE = "problem"
RECOVERED_NOTICE = "recovered"
OPEN_COMMAND = "steward watch open"


@dataclass
class Notice:
    """A summary or problem line for the inbox notices strip."""

    id: str
    at: str
    kind: str
    text: str


def local_db() -> LocalDB:
    """Open the active steward's local SQLite WAL store."""
    try:
        return LocalDB(default_db_path())
    except sqlite3.DatabaseError as exc:
        raise core.BadState(f"{default_db_path()} cannot be opened ({exc}); repair or remove it") from exc


def write_atomic(path: Path, text: str) -> None:
    """Write a file atomically with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def state_lock(wait: bool) -> Generator[bool]:
    """Acquire the SQLite single-check lease so overlapping checks skip cleanly."""
    db = local_db()
    deadline = time.monotonic() + (LOCK_WAIT if wait else 0)
    acquired = False
    while True:
        if db.acquire_watch_lease():
            acquired = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(1)
    try:
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError, sqlite3.Error):
                db.release_watch_lease()


def make_notice(moment: datetime, kind: str, lines: list[str]) -> Notice:
    """Build a notice capped at NOTICE_LINES with a content-addressed id."""
    more = len(lines) - NOTICE_LINES
    shown = lines[:NOTICE_LINES] + ([f"+{more} more: {OPEN_COMMAND}"] if more > 0 else [])
    at, text = moment.isoformat(), "\n".join(shown)
    digest = hashlib.sha256(f"{at}|{kind}|{text}".encode()).hexdigest()[:NOTICE_ID_CHARS]
    return Notice(digest, at, kind, text)


def teams_drafts() -> dict:
    """Read m365's local Teams drafts file, returning {} if missing or invalid."""
    try:
        drafts = json.loads(core.PROGRAMS.teams_drafts.read_text())
    except OSError, ValueError:
        return {}
    return drafts if isinstance(drafts, dict) else {}


def away() -> bool:
    """True while an away period runs; clears an expired one."""
    db = local_db()
    raw = db.away_until()
    if not raw:
        return False
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if core.now() < until:
        return True
    db.set_away_until(None)
    return False


__all__ = [
    "LOCK_WAIT",
    "NOTICE_ID_CHARS",
    "NOTICE_LIMIT",
    "NOTICE_LINES",
    "OPEN_COMMAND",
    "PROBLEM_NOTICE",
    "RECOVERED_NOTICE",
    "STATE_ENV",
    "Notice",
    "away",
    "local_db",
    "make_notice",
    "state_lock",
    "teams_drafts",
    "write_atomic",
]
