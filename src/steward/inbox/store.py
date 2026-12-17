import json
import secrets
import sqlite3
from collections.abc import Collection, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from steward.inbox.accounts import Accounts, ReloadingAccounts, StewardAccount
from steward.inbox.models import (
    ALERT_KIND,
    ENDED,
    PLANNED_KINDS,
    SNOOZE_SPANS,
    TEXT_KINDS,
    TEXT_LIMIT,
    Action,
    ItemIn,
    NoticeIn,
    NoticeKind,
    Plan,
    PlanAction,
    Press,
    PressState,
    PushKeys,
    PushSubscription,
    Result,
    actions_for,
)
from steward.inbox.views import (
    ALREADY_RAN,
    Group,
    ItemView,
    KeptLine,
    NoticeView,
)

SECONDS_PER_DAY = 86_400

BUSY_TIMEOUT = 10.0
"""Seconds a write waits for another one to finish."""

PRESS_ID_BYTES = 8
"""Random bytes of a press id, written as 16 hex characters."""

GENERATION_BYTES = 16
"""Random bytes of a session generation, unique per user."""

STATE_SCHEMA_VERSION = 1
MIRROR_SCHEMA_VERSION = 1

PLAN_WAIT = 600
"""Seconds a new item whose kind gets a plan waits for it before a push notification goes out anyway."""

ANNOUNCED_DAYS = 30
"""Days an announced item id stays known per steward, so a snoozed item returning is not re-announced."""

SUBSCRIPTION_LIMIT = 10
"""Push subscriptions kept per user; a new one beyond this replaces that user's oldest."""

NOTE_LIMIT = 2000
"""Characters of a note to the steward."""

EXPIRED = "The laptop did not pick this up in time. Press again."
LOST = "The laptop did not report back. Press again."
LOST_YES = (
    "The laptop did not report back. Lines may have gone out; the laptop runs a plan only once, and the item "
    "shows what ran after its next reconnect."
)
NO_PLAN = "This item has no plan with an action to run."
PLAN_CHANGED = "The plan changed since this page showed it. Look at the new plan and press Yes again."
NO_LINES = "Every line of the plan is removed. Keep at least one, or tell the steward what to do."
UNKNOWN_LINES = "The pressed lines do not match the plan. Reload the item and press Yes again."
EMPTY_TEXT = "A line has no text. Write it or remove the line."
LONG_TEXT = f"A text can have at most {TEXT_LIMIT} characters."
EMPTY_NOTE = "Write a note for the steward first."
LONG_NOTE = f"A note to the steward can have at most {NOTE_LIMIT} characters."

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_sessions (
    user_id TEXT PRIMARY KEY,
    session_generation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    endpoint TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    subscribed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subs_user ON subscriptions(user_id, subscribed_at);
"""

MIRROR_SCHEMA = """
CREATE TABLE IF NOT EXISTS steward_status (
    steward_id TEXT PRIMARY KEY,
    connected INTEGER NOT NULL DEFAULT 0,
    last_seen REAL,
    disconnected_at REAL,
    offline_notified INTEGER NOT NULL DEFAULT 0,
    last_check TEXT
);
CREATE TABLE IF NOT EXISTS items (
    steward_id TEXT NOT NULL,
    id TEXT NOT NULL,
    position INTEGER NOT NULL,
    number INTEGER NOT NULL,
    item_group TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    facts TEXT NOT NULL,
    refs TEXT NOT NULL,
    received TEXT NOT NULL,
    continue_command TEXT NOT NULL,
    plan TEXT NOT NULL,
    working INTEGER NOT NULL,
    work_result TEXT NOT NULL,
    PRIMARY KEY (steward_id, id)
);
CREATE TABLE IF NOT EXISTS presses (
    steward_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    press_id TEXT NOT NULL,
    action TEXT NOT NULL,
    span TEXT,
    state TEXT NOT NULL,
    pressed_at REAL NOT NULL,
    claimed_at REAL,
    claimed_by TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    plan_id TEXT NOT NULL DEFAULT '',
    actions TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    ran_plan_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (steward_id, item_id),
    FOREIGN KEY (steward_id, item_id) REFERENCES items(steward_id, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS notices (
    steward_id TEXT NOT NULL,
    id TEXT NOT NULL,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    received TEXT NOT NULL,
    dismissed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (steward_id, id)
);
CREATE TABLE IF NOT EXISTS announced (
    steward_id TEXT NOT NULL,
    id TEXT NOT NULL,
    announced_at REAL NOT NULL,
    PRIMARY KEY (steward_id, id)
);
CREATE TABLE IF NOT EXISTS awaiting (
    steward_id TEXT NOT NULL,
    id TEXT NOT NULL,
    since REAL NOT NULL,
    PRIMARY KEY (steward_id, id)
);
CREATE TABLE IF NOT EXISTS steward_meta (
    steward_id TEXT PRIMARY KEY,
    announcing INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True)
class HelloOutcome:
    """Result of processing a steward's `hello` snapshot frame on connect/reconnect."""

    presses: list[Press]
    arrived: list[ItemIn]
    acked: list[str]


@dataclass(frozen=True)
class StewardStatus:
    """Live connection and Steward Watch check state for one steward."""

    steward_id: str
    slug: str
    label: str
    connected: bool
    last_seen: float | None
    disconnected_at: float | None
    last_check: datetime | None


class Refused(Exception):
    """A Yes or a note the store does not queue; the message tells the operator why and what to do."""


class Store:
    """Split SQLite store for the multi-owner inbox.

    - `state_db` (durable, backed up): ONLY per-user session generations and Web Push subscriptions —
      zero work message content.
    - `mirror_db` (ephemeral / unbacked-up): steward connection status, open items, presses, notices, and
      push dedup state, strictly scoped by `steward_id` and rebuilt when each steward connects over WebSocket.
    """

    def __init__(self, state_db: Path, mirror_db: Path, accounts: Accounts | ReloadingAccounts) -> None:
        """Bind both SQLite files and the read-only accounts registry; call `create` once at startup."""
        self.state_db = state_db
        self.mirror_db = mirror_db
        self.accounts = accounts

    @staticmethod
    def _open(path: Path) -> sqlite3.Connection:
        connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT, isolation_level=None)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        return connection

    @contextmanager
    def _read(self, path: Path) -> Generator[sqlite3.Connection]:
        connection = self._open(path)
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _write(self, path: Path) -> Generator[sqlite3.Connection]:
        connection = self._open(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")
        finally:
            connection.close()

    def create(self) -> None:
        """Create folders and schemas for both SQLite files and initialize per-user session generations."""
        for db_path in (self.state_db, self.mirror_db):
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._read(db_path) as conn:
                conn.execute("PRAGMA journal_mode = WAL")
        with self._write(self.state_db) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != STATE_SCHEMA_VERSION:
                for stmt in STATE_SCHEMA.split(";"):
                    if stmt.strip():
                        conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {STATE_SCHEMA_VERSION}")
            for user in self.accounts.users():
                conn.execute(
                    "INSERT OR IGNORE INTO user_sessions VALUES (?, ?)",
                    (user.id, secrets.token_hex(GENERATION_BYTES)),
                )
        with self._write(self.mirror_db) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != MIRROR_SCHEMA_VERSION:
                for table in (
                    "presses",
                    "items",
                    "notices",
                    "announced",
                    "awaiting",
                    "steward_status",
                    "steward_meta",
                ):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                for stmt in MIRROR_SCHEMA.split(";"):
                    if stmt.strip():
                        conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {MIRROR_SCHEMA_VERSION}")
            conn.execute("UPDATE steward_status SET connected = 0")

    # --- WebSocket ingestion (scoped to one `steward_id`) ---

    def hello(
        self,
        steward_id: str,
        worker_id: str,
        items: list[ItemIn],
        notices: list[NoticeIn],
        results: list[Result],
        holding: Collection[str],
        checked: datetime | None,
        now: float,
        press_lifetime: float,
        run_lifetime: float,
    ) -> HelloOutcome:
        """Reconcile a steward's full snapshot on WebSocket connect/reconnect and claim queued presses."""
        with self._write(self.mirror_db) as conn:
            first = (
                conn.execute(
                    "SELECT 1 FROM steward_meta WHERE steward_id = ? AND announcing = 1", (steward_id,)
                ).fetchone()
                is None
            )
            _upsert_status(conn, steward_id, connected=True, now=now, checked=checked)
            _replace_items(conn, steward_id, items)
            _replace_notices(conn, steward_id, notices)
            acked = _apply_results(conn, steward_id, results)
            if worker_id:
                _requeue_for_worker(conn, steward_id, worker_id, holding)
            _expire_presses(conn, now, press_lifetime, run_lifetime, steward_id=steward_id)
            arrived = _announce(conn, steward_id, now, quiet=first, steward=self._steward(steward_id))
            presses = _claim(conn, steward_id, now, worker_id)
            return HelloOutcome(presses=presses, arrived=arrived, acked=acked)

    def items_sync(
        self,
        steward_id: str,
        items: list[ItemIn],
        notices: list[NoticeIn] | None,
        checked: datetime | None,
        now: float,
        press_lifetime: float,
        run_lifetime: float,
    ) -> list[ItemIn]:
        """Replace one steward's open item snapshot (and optionally notices/checked); return arrived items."""
        with self._write(self.mirror_db) as conn:
            first = (
                conn.execute(
                    "SELECT 1 FROM steward_meta WHERE steward_id = ? AND announcing = 1", (steward_id,)
                ).fetchone()
                is None
            )
            _upsert_status(conn, steward_id, connected=True, now=now, checked=checked)
            _replace_items(conn, steward_id, items)
            if notices is not None:
                _replace_notices(conn, steward_id, notices)
            _expire_presses(conn, now, press_lifetime, run_lifetime, steward_id=steward_id)
            return _announce(conn, steward_id, now, quiet=first, steward=self._steward(steward_id))

    def item_upsert(self, steward_id: str, item: ItemIn, now: float) -> list[ItemIn]:
        """Update one item (e.g. plan ready or work status changed); return newly pushable items."""
        with self._write(self.mirror_db) as conn:
            conn.execute(
                """UPDATE items SET number = ?, item_group = ?, kind = ?, title = ?, facts = ?, refs = ?,
                received = ?, continue_command = ?, plan = ?, working = ?, work_result = ?
                WHERE steward_id = ? AND id = ?""",
                (
                    item.number,
                    item.group,
                    item.kind,
                    item.title,
                    json.dumps(item.facts),
                    json.dumps(item.refs),
                    item.received,
                    item.continue_command,
                    item.plan.model_dump_json() if item.plan else "",
                    int(item.working),
                    item.work_result,
                    steward_id,
                    item.id,
                ),
            )
            conn.execute("UPDATE steward_status SET last_seen = ? WHERE steward_id = ?", (now, steward_id))
            first = (
                conn.execute(
                    "SELECT 1 FROM steward_meta WHERE steward_id = ? AND announcing = 1", (steward_id,)
                ).fetchone()
                is None
            )
            return _announce(conn, steward_id, now, quiet=first, steward=self._steward(steward_id))

    def notices_sync(self, steward_id: str, notices: list[NoticeIn], now: float) -> None:
        """Replace one steward's notices while preserving dismissed marks."""
        with self._write(self.mirror_db) as conn:
            _replace_notices(conn, steward_id, notices)
            conn.execute("UPDATE steward_status SET last_seen = ? WHERE steward_id = ?", (now, steward_id))

    def apply_result(self, steward_id: str, result: Result, now: float) -> str:
        """Apply one finished press result from a steward and return its `press_id` for ack."""
        with self._write(self.mirror_db) as conn:
            _apply_results(conn, steward_id, [result])
            conn.execute("UPDATE steward_status SET last_seen = ? WHERE steward_id = ?", (now, steward_id))
            return result.press_id

    def claim_presses(
        self, steward_id: str, worker_id: str, now: float, press_lifetime: float, run_lifetime: float
    ) -> list[Press]:
        """Claim all QUEUED presses for `steward_id` after expiring stale ones."""
        with self._write(self.mirror_db) as conn:
            _expire_presses(conn, now, press_lifetime, run_lifetime, steward_id=steward_id)
            return _claim(conn, steward_id, now, worker_id)

    def mark_disconnected(self, steward_id: str, now: float) -> None:
        """Mark a steward's WebSocket disconnected and record when it went offline."""
        with self._write(self.mirror_db) as conn:
            conn.execute(
                """INSERT INTO steward_status
                (steward_id, connected, last_seen, disconnected_at, offline_notified)
                VALUES (?, 0, ?, ?, 0)
                ON CONFLICT(steward_id) DO UPDATE SET connected = 0,
                disconnected_at = COALESCE(steward_status.disconnected_at, excluded.disconnected_at),
                offline_notified = 0""",
                (steward_id, now, now),
            )

    def mark_seen(self, steward_id: str, now: float) -> None:
        """Update `last_seen` on heartbeat/ping."""
        with self._write(self.mirror_db) as conn:
            conn.execute("UPDATE steward_status SET last_seen = ? WHERE steward_id = ?", (now, steward_id))

    def due_offline_alerts(self, now: float, offline_seconds: float) -> list[StewardStatus]:
        """Disconnected stewards past `offline_seconds` not yet alerted; marks them notified atomically."""
        if offline_seconds <= 0:
            return []
        with self._write(self.mirror_db) as conn:
            rows = conn.execute(
                """SELECT steward_id, connected, last_seen, disconnected_at, last_check
                FROM steward_status
                WHERE connected = 0 AND offline_notified = 0
                AND disconnected_at IS NOT NULL AND disconnected_at <= ?""",
                (now - offline_seconds,),
            ).fetchall()
            due: list[StewardStatus] = []
            for steward_id, connected, last_seen, disconnected_at, last_check in rows:
                steward = self.accounts.steward_by_id(steward_id)
                if steward is None:
                    continue
                conn.execute(
                    "UPDATE steward_status SET offline_notified = 1 WHERE steward_id = ?", (steward_id,)
                )
                due.append(
                    StewardStatus(
                        steward_id=steward_id,
                        slug=steward.slug,
                        label=steward.label,
                        connected=bool(connected),
                        last_seen=last_seen,
                        disconnected_at=disconnected_at,
                        last_check=datetime.fromisoformat(last_check) if last_check else None,
                    )
                )
            return due

    def expire_presses(self, now: float, press_lifetime: float, run_lifetime: float) -> None:
        """Expire queued/running presses across all stewards."""
        with self._write(self.mirror_db) as conn:
            _expire_presses(conn, now, press_lifetime, run_lifetime)

    # --- Browser actions & reads (strictly scoped by `user_id`) ---

    def press(
        self,
        steward_id: str,
        item_id: str,
        action: Action,
        now: float,
        span: str | None = None,
        *,
        plan_id: str | None = None,
        lines: list[KeptLine] | None = None,
        note: str | None = None,
    ) -> bool:
        """Queue a press for `(steward_id, item_id)`; False when missing, disallowed, or busy."""
        if span is not None and (action is not Action.SNOOZE or span not in SNOOZE_SPANS):
            return False
        if (action is not Action.YES and (plan_id is not None or lines)) or (
            action is not Action.INSTRUCT and note is not None
        ):
            return False
        with self._write(self.mirror_db) as conn:
            row = conn.execute(
                "SELECT kind, plan FROM items WHERE steward_id = ? AND id = ?", (steward_id, item_id)
            ).fetchone()
            if row is None or action not in actions_for(row[0]):
                return False
            plan = Plan.model_validate_json(row[1]) if row[1] else None
            pressed_plan, actions, kept_note = "", "", ""
            if action is Action.YES:
                pressed = _pressed(plan, plan_id, lines or [])
                ran = conn.execute(
                    "SELECT ran_plan_id FROM presses WHERE steward_id = ? AND item_id = ?",
                    (steward_id, item_id),
                ).fetchone()
                pressed_plan = plan_id or ""
                if ran == (pressed_plan,) or (plan is not None and plan.outcomes):
                    raise Refused(ALREADY_RAN)
                actions = json.dumps([line.model_dump(mode="json") for line in pressed])
            elif action is Action.INSTRUCT:
                kept_note = _note(note or "")
                pressed_plan = plan.plan_id if plan else ""
            cursor = conn.execute(
                """INSERT INTO presses
                (steward_id, item_id, press_id, action, span, state, pressed_at, plan_id, actions, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(steward_id, item_id) DO UPDATE SET press_id = excluded.press_id,
                action = excluded.action, span = excluded.span, state = excluded.state,
                pressed_at = excluded.pressed_at, claimed_at = NULL, claimed_by = '', result = '',
                plan_id = excluded.plan_id, actions = excluded.actions, note = excluded.note
                WHERE presses.state IN (?, ?)""",
                (
                    steward_id,
                    item_id,
                    secrets.token_hex(PRESS_ID_BYTES),
                    action,
                    span,
                    PressState.QUEUED,
                    now,
                    pressed_plan,
                    actions,
                    kept_note,
                    *sorted(ENDED),
                ),
            )
            return cursor.rowcount == 1

    def items(self, user_id: str, steward_slug: str | None = None) -> list[ItemView]:
        """Open items across `user_id`'s stewards (or one steward when `steward_slug` is set)."""
        stewards = self._user_stewards(user_id, steward_slug)
        if not stewards:
            return []
        steward_map = {t.id: t for t in stewards}
        placeholders = ",".join("?" * len(stewards))
        with self._read(self.mirror_db) as conn:
            return _views(
                conn,
                f"WHERE items.steward_id IN ({placeholders})",
                tuple(steward_map),
                steward_map,
            )

    def item(self, steward_id: str, item_id: str) -> ItemView | None:
        """One open item for `(steward_id, item_id)`, or None."""
        steward = self.accounts.steward_by_id(steward_id)
        if steward is None:
            return None
        with self._read(self.mirror_db) as conn:
            views = _views(
                conn,
                "WHERE items.steward_id = ? AND items.id = ?",
                (steward_id, item_id),
                {steward_id: steward},
            )
        return views[0] if views else None

    def notices(self, user_id: str, steward_slug: str | None = None) -> list[NoticeView]:
        """Undismissed notices across `user_id`'s stewards (or one steward when `steward_slug` is set)."""
        stewards = self._user_stewards(user_id, steward_slug)
        if not stewards:
            return []
        steward_map = {t.id: t for t in stewards}
        placeholders = ",".join("?" * len(stewards))
        with self._read(self.mirror_db) as conn:
            rows = conn.execute(
                f"""SELECT steward_id, id, kind, text, received FROM notices
                WHERE steward_id IN ({placeholders}) AND dismissed = 0 ORDER BY steward_id, position""",
                tuple(steward_map),
            ).fetchall()
        return [
            NoticeView(
                steward_id=tid,
                steward_slug=steward_map[tid].slug,
                steward_label=steward_map[tid].label,
                id=nid,
                kind=NoticeKind(kind),
                text=text,
                received=received,
            )
            for tid, nid, kind, text, received in rows
        ]

    def dismiss(self, user_id: str, notice_refs: list[tuple[str, str]]) -> None:
        """Dismiss `(steward_slug, notice_id)` notices belonging to `user_id`."""
        pairs: list[tuple[str, str]] = []
        for slug, notice_id in notice_refs:
            steward = self.accounts.steward(user_id, slug)
            if steward is not None:
                pairs.append((steward.id, notice_id))
        if not pairs:
            return
        with self._write(self.mirror_db) as conn:
            conn.executemany("UPDATE notices SET dismissed = 1 WHERE steward_id = ? AND id = ?", pairs)

    def steward_statuses(self, user_id: str) -> list[StewardStatus]:
        """Live connection & last-check status for every steward owned by `user_id`, in profile order."""
        user = self.accounts.user(user_id)
        if user is None:
            return []
        with self._read(self.mirror_db) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    f"""SELECT steward_id, connected, last_seen, disconnected_at, last_check
                    FROM steward_status WHERE steward_id IN ({",".join("?" * len(user.stewards))})""",
                    user.steward_ids,
                )
            }
        statuses: list[StewardStatus] = []
        for steward in user.stewards:
            state = rows.get(steward.id)
            if state is None:
                statuses.append(
                    StewardStatus(steward.id, steward.slug, steward.label, False, None, None, None)
                )
            else:
                connected, last_seen, disconnected_at, last_check = state
                statuses.append(
                    StewardStatus(
                        steward_id=steward.id,
                        slug=steward.slug,
                        label=steward.label,
                        connected=bool(connected),
                        last_seen=last_seen,
                        disconnected_at=disconnected_at,
                        last_check=datetime.fromisoformat(last_check) if last_check else None,
                    )
                )
        return statuses

    # --- Durable user state (`state.db`, backed up — zero message content) ---

    def session_generation(self, user_id: str) -> str:
        """Current session generation for `user_id`, lazily created for newly hot-reloaded users."""
        with self._read(self.state_db) as conn:
            row = conn.execute(
                "SELECT session_generation FROM user_sessions WHERE user_id = ?", (user_id,)
            ).fetchone()
        if row is not None:
            return row[0]
        if self.accounts.user(user_id) is None:
            return ""
        gen = secrets.token_hex(GENERATION_BYTES)
        with self._write(self.state_db) as conn:
            conn.execute("INSERT OR IGNORE INTO user_sessions VALUES (?, ?)", (user_id, gen))
            row = conn.execute(
                "SELECT session_generation FROM user_sessions WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row[0] if row is not None else ""

    def end_sessions(self, user_id: str) -> None:
        """Sign `user_id` out on every device without affecting other users."""
        with self._write(self.state_db) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_sessions VALUES (?, ?)",
                (user_id, secrets.token_hex(GENERATION_BYTES)),
            )

    def subscribe(self, user_id: str, subscription: PushSubscription, now: float) -> None:
        """Store or renew one browser push subscription for `user_id`; evicts oldest past limit."""
        with self._write(self.state_db) as conn:
            conn.execute(
                """INSERT INTO subscriptions (endpoint, user_id, p256dh, auth, subscribed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET user_id = excluded.user_id,
                p256dh = excluded.p256dh, auth = excluded.auth, subscribed_at = excluded.subscribed_at""",
                (subscription.endpoint, user_id, subscription.keys.p256dh, subscription.keys.auth, now),
            )
            conn.execute(
                """DELETE FROM subscriptions WHERE user_id = ? AND endpoint NOT IN
                (SELECT endpoint FROM subscriptions WHERE user_id = ? ORDER BY subscribed_at DESC LIMIT ?)""",
                (user_id, user_id, SUBSCRIPTION_LIMIT),
            )

    def unsubscribe(self, endpoint: str, user_id: str | None = None) -> None:
        """Forget a push subscription (scoped to `user_id` when called from a browser route)."""
        with self._write(self.state_db) as conn:
            if user_id is not None:
                conn.execute(
                    "DELETE FROM subscriptions WHERE endpoint = ? AND user_id = ?", (endpoint, user_id)
                )
            else:
                conn.execute("DELETE FROM subscriptions WHERE endpoint = ?", (endpoint,))

    def subscriptions(self, user_id: str) -> list[PushSubscription]:
        """Push subscriptions belonging to `user_id`, oldest first."""
        with self._read(self.state_db) as conn:
            rows = conn.execute(
                "SELECT endpoint, p256dh, auth FROM subscriptions WHERE user_id = ? ORDER BY subscribed_at",
                (user_id,),
            ).fetchall()
        return [
            PushSubscription(endpoint=endpoint, keys=PushKeys(p256dh=p256dh, auth=auth))
            for endpoint, p256dh, auth in rows
        ]

    def _steward(self, steward_id: str) -> StewardAccount:
        steward = self.accounts.steward_by_id(steward_id)
        assert steward is not None, f"Unknown steward_id {steward_id!r}"
        return steward

    def _user_stewards(self, user_id: str, steward_slug: str | None) -> tuple[StewardAccount, ...]:
        user = self.accounts.user(user_id)
        if user is None:
            return ()
        if steward_slug:
            steward = self.accounts.steward(user_id, steward_slug)
            return (steward,) if steward is not None else ()
        return user.stewards


# --- Internal SQL helpers ---


def _upsert_status(
    conn: sqlite3.Connection, steward_id: str, *, connected: bool, now: float, checked: datetime | None
) -> None:
    checked_iso = checked.isoformat() if checked is not None else None
    conn.execute(
        """INSERT INTO steward_status
        (steward_id, connected, last_seen, disconnected_at, offline_notified, last_check)
        VALUES (?, ?, ?, NULL, 0, ?)
        ON CONFLICT(steward_id) DO UPDATE SET connected = excluded.connected,
        last_seen = excluded.last_seen, disconnected_at = NULL, offline_notified = 0,
        last_check = COALESCE(excluded.last_check, steward_status.last_check)""",
        (steward_id, int(connected), now, checked_iso),
    )


def _replace_items(conn: sqlite3.Connection, steward_id: str, items: list[ItemIn]) -> None:
    keep = [item.id for item in items]
    if keep:
        conn.execute(
            f"DELETE FROM items WHERE steward_id = ? AND id NOT IN ({','.join('?' * len(keep))})",
            [steward_id, *keep],
        )
    else:
        conn.execute("DELETE FROM items WHERE steward_id = ?", (steward_id,))
    conn.executemany(
        """INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(steward_id, id) DO UPDATE SET position = excluded.position, number = excluded.number,
        item_group = excluded.item_group, kind = excluded.kind, title = excluded.title,
        facts = excluded.facts, refs = excluded.refs, received = excluded.received,
        continue_command = excluded.continue_command, plan = excluded.plan,
        working = excluded.working, work_result = excluded.work_result""",
        [_item_row(steward_id, position, item) for position, item in enumerate(items)],
    )


def _replace_notices(conn: sqlite3.Connection, steward_id: str, notices: list[NoticeIn]) -> None:
    keep = [notice.id for notice in notices]
    if keep:
        conn.execute(
            f"DELETE FROM notices WHERE steward_id = ? AND id NOT IN ({','.join('?' * len(keep))})",
            [steward_id, *keep],
        )
    else:
        conn.execute("DELETE FROM notices WHERE steward_id = ?", (steward_id,))
    conn.executemany(
        """INSERT INTO notices (steward_id, id, position, kind, text, received) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(steward_id, id) DO UPDATE SET position = excluded.position, kind = excluded.kind,
        text = excluded.text, received = excluded.received""",
        [
            (steward_id, notice.id, position, notice.kind, notice.text, notice.received)
            for position, notice in enumerate(notices)
        ],
    )


def _apply_results(conn: sqlite3.Connection, steward_id: str, results: list[Result]) -> list[str]:
    if not results:
        return []
    conn.executemany(
        """UPDATE presses SET state = ?, result = ?,
        ran_plan_id = CASE WHEN ? AND (action = ? OR (action = ? AND
        (SELECT kind FROM items
         WHERE items.steward_id = presses.steward_id AND items.id = presses.item_id) = ?))
        THEN plan_id ELSE ran_plan_id END
        WHERE steward_id = ? AND item_id = ? AND press_id = ? AND state = ?""",
        [
            (
                _ended(result),
                result.text,
                result.ok or bool(result.outcomes),
                Action.YES,
                Action.INSTRUCT,
                ALERT_KIND,
                steward_id,
                result.item_id,
                result.press_id,
                PressState.RUNNING,
            )
            for result in results
        ],
    )
    _ran(conn, steward_id, results)
    return [result.press_id for result in results]


def _requeue_for_worker(
    conn: sqlite3.Connection, steward_id: str, worker_id: str, holding: Collection[str]
) -> None:
    """Requeue RUNNING presses previously claimed by the SAME worker run that it no longer holds."""
    conn.execute(
        """UPDATE presses SET state = ?, claimed_at = NULL, claimed_by = ''
        WHERE steward_id = ? AND state = ? AND claimed_by = ?
        AND press_id NOT IN (SELECT value FROM json_each(?))""",
        (PressState.QUEUED, steward_id, PressState.RUNNING, worker_id, json.dumps(list(holding))),
    )


def _expire_presses(
    conn: sqlite3.Connection,
    now: float,
    press_lifetime: float,
    run_lifetime: float,
    *,
    steward_id: str | None = None,
) -> None:
    scope = "AND steward_id = ?" if steward_id is not None else ""
    extra = (steward_id,) if steward_id is not None else ()
    conn.execute(
        f"UPDATE presses SET state = ?, result = ? WHERE state = ? AND pressed_at < ? {scope}",
        (PressState.FAILED, EXPIRED, PressState.QUEUED, now - press_lifetime, *extra),
    )
    conn.execute(
        f"""UPDATE presses SET state = ?, result = CASE WHEN action = ? THEN ? ELSE ? END
        WHERE state = ? AND claimed_at < ? {scope}""",
        (PressState.FAILED, Action.YES, LOST_YES, LOST, PressState.RUNNING, now - run_lifetime, *extra),
    )


def _claim(conn: sqlite3.Connection, steward_id: str, now: float, worker_id: str) -> list[Press]:
    claimed = conn.execute(
        """UPDATE presses SET state = ?, claimed_at = ?, claimed_by = ?
        WHERE steward_id = ? AND state = ?
        RETURNING item_id, press_id, action, span, plan_id, actions, note""",
        (PressState.RUNNING, now, worker_id, steward_id, PressState.QUEUED),
    ).fetchall()
    return [
        Press(
            item_id=item,
            press_id=press,
            action=Action(action),
            span=span,
            plan_id=plan_id if action == Action.YES else None,
            actions=json.loads(actions) if actions else None,
            note=note or None,
        )
        for item, press, action, span, plan_id, actions, note in claimed
    ]


def _announce(
    conn: sqlite3.Connection, steward_id: str, now: float, *, quiet: bool, steward: StewardAccount
) -> list[ItemIn]:
    conn.execute(
        """DELETE FROM announced WHERE steward_id = ? AND announced_at < ?
        AND id NOT IN (SELECT id FROM items WHERE steward_id = ?)""",
        (steward_id, now - ANNOUNCED_DAYS * SECONDS_PER_DAY, steward_id),
    )
    conn.execute(
        "DELETE FROM awaiting WHERE steward_id = ? AND id NOT IN (SELECT id FROM items WHERE steward_id = ?)",
        (steward_id, steward_id),
    )
    known = {row[0] for row in conn.execute("SELECT id FROM announced WHERE steward_id = ?", (steward_id,))}
    fresh = [
        view.item
        for view in _views(conn, "WHERE items.steward_id = ?", (steward_id,), {steward_id: steward})
        if view.group is Group.NEEDS and view.item.id not in known
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO awaiting VALUES (?, ?, ?)", [(steward_id, item.id, now) for item in fresh]
    )
    since = dict(
        conn.execute("SELECT id, since FROM awaiting WHERE steward_id = ?", (steward_id,)).fetchall()
    )
    arrived = [
        item
        for item in fresh
        if quiet
        or item.plan is not None
        or item.kind not in PLANNED_KINDS
        or now - since[item.id] >= PLAN_WAIT
    ]
    conn.executemany(
        "INSERT INTO announced VALUES (?, ?, ?)", [(steward_id, item.id, now) for item in arrived]
    )
    conn.executemany(
        "DELETE FROM awaiting WHERE steward_id = ? AND id = ?", [(steward_id, item.id) for item in arrived]
    )
    conn.execute("INSERT OR REPLACE INTO steward_meta VALUES (?, 1)", (steward_id,))
    return [] if quiet else arrived


def _views(
    conn: sqlite3.Connection, where: str, parameters: tuple, steward_map: dict[str, StewardAccount]
) -> list[ItemView]:
    rows = conn.execute(
        f"""SELECT items.steward_id, items.id, number, item_group, kind, title, facts, refs, received,
        continue_command, plan, working, work_result, presses.action, presses.state,
        COALESCE(presses.result, ''), COALESCE(presses.press_id, ''), COALESCE(presses.plan_id, ''),
        COALESCE(presses.note, ''), COALESCE(presses.ran_plan_id, '')
        FROM items LEFT JOIN presses
        ON presses.steward_id = items.steward_id AND presses.item_id = items.id
        {where} ORDER BY items.steward_id, position""",
        parameters,
    ).fetchall()
    return [_view(row, steward_map) for row in rows]


def _lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _pressed(plan: Plan | None, plan_id: str | None, lines: list[KeptLine]) -> list[PlanAction]:
    if plan is None or not plan.actions:
        raise Refused(NO_PLAN)
    if plan_id != plan.plan_id:
        raise Refused(PLAN_CHANGED)
    if not lines:
        raise Refused(NO_LINES)
    indexes = [kept.index for kept in lines]
    if len(set(indexes)) != len(indexes) or not all(0 <= index < len(plan.actions) for index in indexes):
        raise Refused(UNKNOWN_LINES)
    pressed = []
    for kept in sorted(lines, key=lambda kept: kept.index):
        line = plan.actions[kept.index]
        if line.kind not in TEXT_KINDS:
            pressed.append(line)
            continue
        text = line.text if _lines(kept.text) == _lines(line.text) else _lines(kept.text)
        if not text.strip():
            raise Refused(EMPTY_TEXT)
        if len(text) > TEXT_LIMIT:
            raise Refused(LONG_TEXT)
        pressed.append(
            PlanAction.model_validate(line.model_dump() | {"text": text, "edited": text != line.text})
        )
    return pressed


def _note(note: str) -> str:
    text = _lines(note).strip()
    if not text:
        raise Refused(EMPTY_NOTE)
    if len(text) > NOTE_LIMIT:
        raise Refused(LONG_NOTE)
    return text


def _ran(conn: sqlite3.Connection, steward_id: str, results: list[Result]) -> None:
    conn.executemany(
        """UPDATE items SET plan = json_set(plan, '$.outcomes', json(?))
        WHERE steward_id = ? AND id = ? AND plan != '' AND json_extract(plan, '$.plan_id') =
        (SELECT plan_id FROM presses WHERE steward_id = ? AND item_id = ? AND press_id = ? AND action = ?)""",
        [
            (
                json.dumps([outcome.value for outcome in result.outcomes]),
                steward_id,
                result.item_id,
                steward_id,
                result.item_id,
                result.press_id,
                Action.YES,
            )
            for result in results
            if result.outcomes
        ],
    )


def _ended(result: Result) -> PressState:
    return PressState.DONE if result.ok else PressState.FAILED


def _item_row(steward_id: str, position: int, item: ItemIn) -> tuple:
    return (
        steward_id,
        item.id,
        position,
        item.number,
        item.group,
        item.kind,
        item.title,
        json.dumps(item.facts),
        json.dumps(item.refs),
        item.received,
        item.continue_command,
        item.plan.model_dump_json() if item.plan else "",
        int(item.working),
        item.work_result,
    )


def _view(row: tuple, steward_map: dict[str, StewardAccount]) -> ItemView:
    (
        steward_id,
        item_id,
        number,
        group,
        kind,
        title,
        facts,
        refs,
        received,
        command,
        plan,
        working,
        work_result,
        *press,
    ) = row
    action, state, result, press_id, press_plan_id, note, ran_plan_id = press
    steward = steward_map[steward_id]
    item = ItemIn(
        id=item_id,
        number=number,
        group=group,
        kind=kind,
        title=title,
        facts=json.loads(facts),
        refs=json.loads(refs),
        received=received,
        continue_command=command,
        plan=Plan.model_validate_json(plan) if plan else None,
        working=bool(working),
        work_result=work_result,
    )
    return ItemView(
        item=item,
        press_action=Action(action) if action else None,
        press_state=PressState(state) if state else None,
        result=result,
        steward_id=steward_id,
        steward_slug=steward.slug,
        steward_label=steward.label,
        press_id=press_id,
        press_plan_id=press_plan_id,
        press_note=note,
        ran_plan_id=ran_plan_id,
    )
