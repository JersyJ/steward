import json
import os
import sqlite3
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from steward.inbox.models import LineOutcome, Plan, PlanAction, Result
from steward.profile import get_profile

DB_FILENAME = "steward.db"
SCHEMA_VERSION = 1
BUSY_TIMEOUT_S = 5.0
FILE_MODE = 0o600
DIR_MODE = 0o700
LEASE_TTL_S = 300.0

HOUR = 3600.0
DAY = 24 * HOUR

META_KEYS = frozenset({"away_until", "heartbeat", "crash_msg"})
"""watch_kv keys managed outside Steward Watch's main check state dict."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_kv (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watch_sources (
    name TEXT PRIMARY KEY,
    last_ok TEXT NOT NULL DEFAULT '',
    failing_error TEXT NOT NULL DEFAULT '',
    failing_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS watch_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    owner_pid INTEGER NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_keys (
    key TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    batch_at TEXT NOT NULL,
    first_at TEXT NOT NULL,
    day_date TEXT NOT NULL DEFAULT '',
    day_number INTEGER,
    is_open INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL,
    item_group TEXT NOT NULL,
    title TEXT NOT NULL,
    refs_json TEXT NOT NULL,
    facts_json TEXT NOT NULL,
    details_json TEXT NOT NULL,
    keys_json TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    answered_at TEXT NOT NULL DEFAULT '',
    snooze_until TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_items_open ON items(is_open, day_number);
CREATE TABLE IF NOT EXISTS notices (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notices_created ON notices(created_at DESC);
CREATE TABLE IF NOT EXISTS plans (
    item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS yes_runs (
    plan_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    outcomes_json TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    report TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_yes_runs_item ON yes_runs(item_id, started_at);
CREATE TABLE IF NOT EXISTS work_runs (
    message_ref TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    acknowledgement TEXT NOT NULL DEFAULT 'unsure',
    state TEXT NOT NULL DEFAULT 'running',
    result TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_runs_item ON work_runs(item_id);
CREATE TABLE IF NOT EXISTS sessions (
    runner TEXT NOT NULL,
    item_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (runner, item_id)
);
CREATE TABLE IF NOT EXISTS sent_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sent_at TEXT NOT NULL,
    item_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    edited INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    normalized_text TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sent_log_teams ON sent_log(kind, normalized_text);
CREATE INDEX IF NOT EXISTS idx_sent_log_time ON sent_log(sent_at);
CREATE TABLE IF NOT EXISTS model_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket TEXT NOT NULL,
    started_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_model_runs_bucket ON model_runs(bucket, started_at);
CREATE TABLE IF NOT EXISTS probes (
    runner TEXT NOT NULL,
    mode TEXT NOT NULL,
    version TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    PRIMARY KEY (runner, mode)
);
CREATE TABLE IF NOT EXISTS outbox (
    press_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    ok INTEGER NOT NULL,
    text TEXT NOT NULL,
    outcomes_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class YesRecord:
    """A plan Yes started on, stored atomically by `plan_id`."""

    plan_id: str
    item_id: str
    outcomes: list[LineOutcome]
    actions: list[PlanAction]
    report: str = ""
    session: str = ""


@dataclass(frozen=True)
class WorkRow:
    """An @ai work run record, stored atomically by `message_ref`."""

    message_ref: str
    item_id: str
    session: str
    folder: str
    acknowledgement: LineOutcome
    state: str
    result: str


@dataclass(frozen=True)
class ProbeEntry:
    """A passed safety probe record for one runner and mode."""

    version: str
    fingerprint: str


def default_db_path() -> Path:
    """Path to the active profile's local SQLite database."""
    return get_profile().steward.resolved_state_dir / DB_FILENAME


class LocalDB:
    """Unified SQLite WAL store for one steward on the laptop.

    Replaces the split JSON, log and lock files previously spread across `~/.local/state/steward-watch` and
    `~/.local/state/steward`. All multi-table updates run inside explicit `BEGIN IMMEDIATE` transactions so
    concurrent CLI commands (`steward watch`, `steward continue`, `steward run`) never observe torn state.
    """

    def __init__(self, path: Path) -> None:
        """Bind to `path` and ensure the schema is initialized."""
        self.path = path
        self._ensure_schema()

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
        connection = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_S, isolation_level=None)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        return connection

    def _ensure_schema(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
        created = not self.path.exists()
        connection = self._open()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version != SCHEMA_VERSION:
                    for statement in SCHEMA.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()
        if created:
            self.path.chmod(FILE_MODE)

    @contextmanager
    def read(self) -> Generator[sqlite3.Connection]:
        """Snapshot-consistent read connection."""
        connection = self._open()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def write(self) -> Generator[sqlite3.Connection]:
        """Exclusive write transaction (`BEGIN IMMEDIATE`)."""
        connection = self._open()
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

    # --- Watch state (watch_kv, watch_sources, watch_lease, seen_keys, items, notices) ---

    def acquire_watch_lease(self, *, pid: int | None = None, ttl: float = LEASE_TTL_S) -> bool:
        """Atomically acquire the single-check SQLite lease (reclaims expired or dead-PID leases)."""
        owner = pid if pid is not None else os.getpid()
        now = time.time()
        with self.write() as conn:
            row = conn.execute("SELECT owner_pid, expires_at FROM watch_lease WHERE id = 1").fetchone()
            if row is not None:
                held_pid, expires_at = int(row[0]), float(row[1])
                if expires_at > now and _pid_alive(held_pid):
                    return False
            conn.execute(
                "INSERT OR REPLACE INTO watch_lease (id, owner_pid, expires_at) VALUES (1, ?, ?)",
                (owner, now + ttl),
            )
            return True

    def release_watch_lease(self, *, pid: int | None = None) -> None:
        """Release the watch lease if owned by `pid`."""
        owner = pid if pid is not None else os.getpid()
        with self.write() as conn:
            conn.execute("DELETE FROM watch_lease WHERE id = 1 AND owner_pid = ?", (owner,))

    def load_watch_state(self) -> dict:
        """Assemble Steward Watch's state dict (`watch_kv`, `watch_sources`, `seen_keys`, and `day`)."""
        with self.read() as conn:
            kv = {
                k: json.loads(v)
                for k, v in conn.execute("SELECT key, value_json FROM watch_kv")
                if k not in META_KEYS
            }
            last_ok: dict[str, str] = {}
            failing: dict[str, dict[str, str]] = {}
            for name, ok_at, err, err_at in conn.execute(
                "SELECT name, last_ok, failing_error, failing_at FROM watch_sources"
            ):
                if ok_at:
                    last_ok[name] = ok_at
                if err or err_at:
                    failing[name] = {"error": err, "at": err_at}
            if last_ok:
                kv["last_ok"] = last_ok
            if failing:
                kv["failing"] = failing
            seen = dict(conn.execute("SELECT key, seen_at FROM seen_keys").fetchall())
            day_date = kv.pop("day_date", None)
            day_next = kv.pop("day_next", None)
            if day_date is not None:
                nums = {
                    str(num): item_id
                    for item_id, num in conn.execute(
                        "SELECT id, day_number FROM items WHERE day_date = ? AND day_number IS NOT NULL "
                        "ORDER BY day_number",
                        (day_date,),
                    )
                }
                kv["day"] = {"date": day_date, "next": day_next or (len(nums) + 1), "nums": nums}
            if seen:
                kv["seen"] = seen
            return kv

    def save_watch_kv(self, key: str, value: object | None) -> None:
        """Set or delete one key in `watch_kv`."""
        with self.write() as conn:
            if value is None:
                conn.execute("DELETE FROM watch_kv WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO watch_kv VALUES (?, ?)",
                    (key, json.dumps(value, ensure_ascii=False)),
                )

    def get_watch_kv(self, key: str, default: object = None) -> object:
        """Read one key from `watch_kv`, or `default` when absent."""
        with self.read() as conn:
            row = conn.execute("SELECT value_json FROM watch_kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def save_watch_day(self, day: dict) -> None:
        """Persist today's day numbering (`day_date`, `day_next`, and `items.day_number`)."""
        with self.write() as conn:
            _write_day(conn, day)

    def save_watch_check(
        self,
        saved: dict,
        new_entries: list[dict],
        open_ids: set[str] | None,
        notices: list[dict],
        notice_limit: int,
        keep_sent_after: datetime,
        heartbeat: str,
    ) -> None:
        """Commit an entire Steward Watch check atomically in one write transaction.

        Updates `watch_kv`, `watch_sources`, `seen_keys`, new/pruned `items`, `is_open` flags, `notices`,
        and `heartbeat` together so readers never observe a half-written check.
        """
        with self.write() as conn:
            kv = {
                k: v
                for k, v in saved.items()
                if k not in ("seen", "day", "last_ok", "failing") and k not in META_KEYS
            }
            kv["heartbeat"] = heartbeat
            conn.execute("DELETE FROM watch_kv WHERE key NOT IN ('away_until')")
            conn.executemany(
                "INSERT OR REPLACE INTO watch_kv VALUES (?, ?)",
                [(k, json.dumps(v, ensure_ascii=False)) for k, v in kv.items()],
            )
            last_ok = saved.get("last_ok") or {}
            failing = saved.get("failing") or {}
            source_names = sorted(set(last_ok) | set(failing))
            conn.execute("DELETE FROM watch_sources")
            if source_names:
                conn.executemany(
                    "INSERT INTO watch_sources (name, last_ok, failing_error, failing_at) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        (
                            name,
                            str(last_ok.get(name, "")),
                            str((failing.get(name) or {}).get("error", "")),
                            str((failing.get(name) or {}).get("at", "")),
                        )
                        for name in source_names
                    ],
                )
            seen = saved.get("seen", {})
            conn.execute("DELETE FROM seen_keys")
            if seen:
                conn.executemany("INSERT INTO seen_keys VALUES (?, ?)", list(seen.items()))
            if new_entries:
                back = saved.get("snooze_back", {})
                snoozed = {
                    row[0]
                    for row in conn.execute("SELECT id FROM items WHERE answer = 'snoozed'")
                    if row[0] not in back
                }
                for entry in new_entries:
                    conn.execute(
                        """INSERT OR REPLACE INTO items
                        (id, batch_at, first_at, day_date, day_number, is_open, kind, item_group, title,
                         refs_json, facts_json, details_json, keys_json, answer, answered_at, snooze_until)
                        VALUES (?, ?, ?, '', ?, 1, ?, ?, ?, ?, ?, ?, ?, '', '', '')""",
                        (
                            entry["id"],
                            entry["batch"],
                            entry.get("first") or entry["batch"],
                            entry.get("n"),
                            entry["kind"],
                            entry["group"],
                            entry["title"],
                            json.dumps(entry.get("refs", []), ensure_ascii=False),
                            json.dumps(entry.get("facts", []), ensure_ascii=False),
                            json.dumps(entry.get("details", []), ensure_ascii=False),
                            json.dumps(entry.get("keys", []), ensure_ascii=False),
                        ),
                    )
                keep_ids = {e["id"] for e in new_entries} | snoozed
                old_ids = [
                    row[0]
                    for row in conn.execute("SELECT id, batch_at FROM items")
                    if row[0] not in keep_ids and datetime.fromisoformat(row[1]) <= keep_sent_after
                ]
                if old_ids:
                    conn.executemany("DELETE FROM items WHERE id = ?", [(i,) for i in old_ids])
            day = saved.get("day")
            if isinstance(day, dict):
                _write_day(conn, day)
            if open_ids is not None:
                conn.execute("UPDATE items SET is_open = 0")
                if open_ids:
                    conn.executemany("UPDATE items SET is_open = 1 WHERE id = ?", [(i,) for i in open_ids])
            if notices:
                _insert_notices(conn, notices, notice_limit)

    def load_sent(self) -> list[dict]:
        """All saved Steward Watch items in batch order, in the standard entry dict shape."""
        with self.read() as conn:
            rows = conn.execute(
                """SELECT id, batch_at, first_at, day_number, kind, item_group, title,
                refs_json, facts_json, details_json, keys_json
                FROM items ORDER BY batch_at, day_number"""
            ).fetchall()
        return [_entry_from_row(row) for row in rows]

    def load_open_items(self) -> list[tuple[dict, int]]:
        """Today's open, unanswered items ordered by day number, read in one snapshot."""
        with self.read() as conn:
            day_row = conn.execute("SELECT value_json FROM watch_kv WHERE key = 'day_date'").fetchone()
            if day_row is None:
                return []
            day_date = json.loads(day_row[0])
            rows = conn.execute(
                """SELECT id, batch_at, first_at, day_number, kind, item_group, title,
                refs_json, facts_json, details_json, keys_json
                FROM items
                WHERE day_date = ? AND day_number IS NOT NULL AND is_open = 1 AND answer = ''
                ORDER BY day_number""",
                (day_date,),
            ).fetchall()
        return [(_entry_from_row(row), int(row[3])) for row in rows]

    def known_item_ids(self) -> set[str]:
        """All item ids currently retained in `items`."""
        with self.read() as conn:
            return {row[0] for row in conn.execute("SELECT id FROM items")}

    def load_answers(self) -> dict[str, dict]:
        """Answered/snoozed items keyed by item id."""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT id, answer, answered_at, snooze_until FROM items WHERE answer != ''"
            ).fetchall()
        out: dict[str, dict] = {}
        for item_id, answer, answered_at, snooze_until in rows:
            entry: dict[str, str] = {"answer": answer, "at": answered_at}
            if snooze_until:
                entry["until"] = snooze_until
            out[item_id] = entry
        return out

    def record_answers(
        self, ids: list[str], answer: str, at: str, snooze_until: str = ""
    ) -> tuple[list[str], list[dict]]:
        """Record an answer/snooze for `ids`. Returns `(unknown_ids, all_sent_entries)`."""
        with self.write() as conn:
            existing = {row[0] for row in conn.execute("SELECT id FROM items")}
            unknown = [item_id for item_id in ids if item_id not in existing]
            if unknown or not ids:
                return unknown, []
            conn.executemany(
                "UPDATE items SET answer = ?, answered_at = ?, snooze_until = ?, is_open = 0 WHERE id = ?",
                [(answer, at, snooze_until, item_id) for item_id in ids],
            )
            rows = conn.execute(
                """SELECT id, batch_at, first_at, day_number, kind, item_group, title,
                refs_json, facts_json, details_json, keys_json FROM items"""
            ).fetchall()
            return [], [_entry_from_row(row) for row in rows]

    def add_notices(self, notices: list[dict], limit: int) -> None:
        """Insert notices and retain the newest `limit`."""
        if not notices:
            return
        with self.write() as conn:
            _insert_notices(conn, notices, limit)

    def load_notices(self) -> list[dict]:
        """All saved notices, newest first."""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT id, created_at, kind, text FROM notices ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        return [{"id": nid, "at": at, "kind": kind, "text": text} for nid, at, kind, text in rows]

    def heartbeat(self) -> str | None:
        """ISO timestamp of Steward Watch's last finished check, or None."""
        value = self.get_watch_kv("heartbeat")
        return value if isinstance(value, str) else None

    def set_heartbeat(self, moment_iso: str) -> None:
        """Update only the heartbeat timestamp."""
        self.save_watch_kv("heartbeat", moment_iso)

    def away_until(self) -> str | None:
        """ISO timestamp of the active away end, or None."""
        value = self.get_watch_kv("away_until")
        return value if isinstance(value, str) else None

    def set_away_until(self, until_iso: str | None) -> None:
        """Set or clear the away end timestamp."""
        self.save_watch_kv("away_until", until_iso)

    # --- Plans, Yes records, Work runs, Sessions ---

    def plan(self, item_id: str) -> Plan | None:
        """The item's current plan, or None."""
        with self.read() as conn:
            row = conn.execute("SELECT plan_json FROM plans WHERE item_id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        try:
            return Plan.model_validate_json(row[0])
        except ValueError:
            return None

    def set_plan(self, item_id: str, plan: Plan, now: float) -> None:
        """Store or replace the item's current plan."""
        with self.write() as conn:
            conn.execute(
                """INSERT INTO plans (item_id, plan_id, plan_json, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET plan_id = excluded.plan_id,
                plan_json = excluded.plan_json, updated_at = excluded.updated_at""",
                (item_id, plan.plan_id, plan.model_dump_json(), now),
            )

    def add_plans(self, plans: dict[str, Plan], now: float) -> set[str]:
        """Insert plans only for items that do not have one yet; returns item ids that already had one."""
        if not plans:
            return set()
        with self.write() as conn:
            existing = {
                row[0]
                for row in conn.execute(
                    f"SELECT item_id FROM plans WHERE item_id IN ({','.join('?' * len(plans))})",
                    list(plans),
                )
            }
            fresh = [
                (item_id, plan.plan_id, plan.model_dump_json(), now)
                for item_id, plan in plans.items()
                if item_id not in existing
            ]
            if fresh:
                conn.executemany(
                    "INSERT OR IGNORE INTO plans (item_id, plan_id, plan_json, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    fresh,
                )
            return existing

    def outcomes(self, plan_id: str) -> list[LineOutcome]:
        """Line outcomes of a plan Yes started on, or empty when never run."""
        with self.read() as conn:
            row = conn.execute("SELECT outcomes_json FROM yes_runs WHERE plan_id = ?", (plan_id,)).fetchone()
        if row is None:
            return []
        return [LineOutcome(value) for value in json.loads(row[0])]

    def record_yes(
        self,
        item_id: str,
        plan_id: str,
        outcomes: list[LineOutcome],
        actions: list[PlanAction],
        now: float,
        report: str = "",
        session: str = "",
    ) -> None:
        """Persist or update a Yes run record atomically."""
        with self.write() as conn:
            conn.execute(
                """INSERT INTO yes_runs
                (plan_id, item_id, outcomes_json, actions_json, report, session_id, started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plan_id) DO UPDATE SET outcomes_json = excluded.outcomes_json,
                actions_json = excluded.actions_json, report = excluded.report,
                session_id = excluded.session_id""",
                (
                    plan_id,
                    item_id,
                    json.dumps([o.value for o in outcomes]),
                    json.dumps([a.model_dump(mode="json") for a in actions]),
                    report,
                    session,
                    now,
                ),
            )

    def yes_report(self, plan_id: str) -> str:
        """Latest alert investigation report for `plan_id`, or ''."""
        with self.read() as conn:
            row = conn.execute("SELECT report FROM yes_runs WHERE plan_id = ?", (plan_id,)).fetchone()
        return row[0] if row else ""

    def alert_session(self, item_id: str) -> str:
        """Session id of the newest alert investigation for `item_id`, or ''."""
        with self.read() as conn:
            row = conn.execute(
                "SELECT session_id FROM yes_runs WHERE item_id = ? AND session_id != '' "
                "ORDER BY started_at DESC LIMIT 1",
                (item_id,),
            ).fetchone()
        return row[0] if row else ""

    def yes_records(self, item_id: str) -> list[YesRecord]:
        """All Yes records for `item_id`, oldest first."""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT plan_id, item_id, outcomes_json, actions_json, report, session_id "
                "FROM yes_runs WHERE item_id = ? ORDER BY started_at",
                (item_id,),
            ).fetchall()
        return [
            YesRecord(
                plan_id=plan_id,
                item_id=iid,
                outcomes=[LineOutcome(o) for o in json.loads(outcomes_json)],
                actions=[PlanAction.model_validate(a) for a in json.loads(actions_json)],
                report=report,
                session=session_id,
            )
            for plan_id, iid, outcomes_json, actions_json, report, session_id in rows
        ]

    def work_record(self, message_ref: str) -> WorkRow | None:
        """The @ai work run record for `message_ref`, or None."""
        with self.read() as conn:
            row = conn.execute(
                "SELECT message_ref, item_id, session_id, folder, acknowledgement, state, result "
                "FROM work_runs WHERE message_ref = ?",
                (message_ref,),
            ).fetchone()
        if row is None:
            return None
        return WorkRow(
            message_ref=row[0],
            item_id=row[1],
            session=row[2],
            folder=row[3],
            acknowledgement=LineOutcome(row[4]),
            state=row[5],
            result=row[6],
        )

    def set_work(self, record: WorkRow, now: float) -> None:
        """Insert or update an @ai work run record atomically."""
        with self.write() as conn:
            conn.execute(
                """INSERT INTO work_runs
                (message_ref, item_id, session_id, folder, acknowledgement, state, result, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_ref) DO UPDATE SET item_id = excluded.item_id,
                session_id = excluded.session_id, folder = excluded.folder,
                acknowledgement = excluded.acknowledgement, state = excluded.state,
                result = excluded.result, updated_at = excluded.updated_at""",
                (
                    record.message_ref,
                    record.item_id,
                    record.session,
                    record.folder,
                    record.acknowledgement.value,
                    record.state,
                    record.result,
                    now,
                ),
            )

    def claim_work(self, record: WorkRow, now: float) -> bool:
        """Atomically insert a new work run if `message_ref` has never been taken on."""
        with self.write() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO work_runs
                (message_ref, item_id, session_id, folder, acknowledgement, state, result, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.message_ref,
                    record.item_id,
                    record.session,
                    record.folder,
                    record.acknowledgement.value,
                    record.state,
                    record.result,
                    now,
                ),
            )
            return cur.rowcount == 1

    def lose_running_work(self, lost_message: str, now: float) -> int:
        """Mark any work run left in `running` state from a crashed process as `failed`."""
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE work_runs SET state = 'failed', result = ?, updated_at = ? WHERE state = 'running'",
                (lost_message, now),
            )
            return cur.rowcount

    def work_folders(self, item_ids: Iterable[str]) -> set[Path]:
        """Folders of work runs belonging to `item_ids`."""
        ids = list(item_ids)
        if not ids:
            return set()
        with self.read() as conn:
            rows = conn.execute(
                f"SELECT folder FROM work_runs WHERE item_id IN ({','.join('?' * len(ids))})", ids
            ).fetchall()
        return {Path(row[0]) for row in rows}

    def start_session(self, runner: str, item_id: str, now: float) -> None:
        """Record that a CLI session exists for `(runner, item_id)`."""
        with self.write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sessions (runner, item_id, created_at) VALUES (?, ?, ?)",
                (runner, item_id, now),
            )

    def has_session(self, runner: str, item_id: str) -> bool:
        """Whether a CLI session already exists for `(runner, item_id)`."""
        with self.read() as conn:
            row = conn.execute(
                "SELECT 1 FROM sessions WHERE runner = ? AND item_id = ?", (runner, item_id)
            ).fetchone()
        return row is not None

    def keep_only_items(self, item_ids: set[str]) -> None:
        """Prune sessions, yes_runs and work_runs for items Steward Watch no longer retains."""
        with self.write() as conn:
            if not item_ids:
                conn.execute("DELETE FROM sessions")
                conn.execute("DELETE FROM yes_runs")
                conn.execute("DELETE FROM work_runs")
                return
            placeholders = ",".join("?" * len(item_ids))
            params = list(item_ids)
            conn.execute(f"DELETE FROM sessions WHERE item_id NOT IN ({placeholders})", params)
            conn.execute(f"DELETE FROM yes_runs WHERE item_id NOT IN ({placeholders})", params)
            conn.execute(f"DELETE FROM work_runs WHERE item_id NOT IN ({placeholders})", params)

    # --- Rate limits (model_runs) ---

    def take_run(self, bucket: str, now: float, per_hour: int, per_day: int) -> str | None:
        """Atomically check hourly/daily limits for `bucket` and record a run; refusal reason or None."""
        with self.write() as conn:
            conn.execute("DELETE FROM model_runs WHERE bucket = ? AND started_at <= ?", (bucket, now - DAY))
            day_count = conn.execute(
                "SELECT COUNT(*) FROM model_runs WHERE bucket = ?", (bucket,)
            ).fetchone()[0]
            hour_count = conn.execute(
                "SELECT COUNT(*) FROM model_runs WHERE bucket = ? AND started_at > ?",
                (bucket, now - HOUR),
            ).fetchone()[0]
            if hour_count >= per_hour:
                return f"The laptop already started {hour_count} runs in the last hour. Try again later."
            if day_count >= per_day:
                return f"The laptop already started {day_count} runs today. Try again tomorrow."
            conn.execute("INSERT INTO model_runs (bucket, started_at) VALUES (?, ?)", (bucket, now))
            return None

    # --- Audit & Teams self-post log (sent_log) ---

    def log_sent(
        self,
        *,
        sent_at: str,
        kind: str,
        text: str,
        normalized_text: str = "",
        item_id: str = "",
        ref: str = "",
        target: str = "",
        edited: bool = False,
        outcome: str = "",
    ) -> None:
        """Append one outgoing send or pre-send marker to `sent_log`."""
        with self.write() as conn:
            conn.execute(
                """INSERT INTO sent_log
                (sent_at, item_id, kind, ref, target, edited, outcome, text, normalized_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (sent_at, item_id, kind, ref, target, int(edited), outcome, text, normalized_text),
            )

    def teams_sent_texts(self) -> frozenset[str]:
        """Normalized texts of all Teams posts sent (or about to be sent) by the steward."""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT DISTINCT normalized_text FROM sent_log "
                "WHERE kind IN ('teams_pre', 'teams_send') AND normalized_text != ''"
            ).fetchall()
        return frozenset(row[0] for row in rows)

    def sent_log_entries(self) -> list[dict]:
        """All logged outgoing sends (excluding pre-send markers), oldest first."""
        with self.read() as conn:
            rows = conn.execute(
                """SELECT sent_at, item_id, kind, ref, target, edited, outcome, text
                FROM sent_log WHERE kind != 'teams_pre' ORDER BY id"""
            ).fetchall()
        return [
            {
                "time": sent_at,
                "item": item_id,
                "kind": kind,
                "ref": ref,
                "target": target,
                "edited": bool(edited),
                "ok": outcome == LineOutcome.DONE.value,
                "outcome": outcome,
                "text": text,
            }
            for sent_at, item_id, kind, ref, target, edited, outcome, text in rows
        ]

    def prune_sent_log(self, before: datetime) -> int:
        """Delete `sent_log` rows older than `before`; returns number deleted."""
        with self.write() as conn:
            rows = conn.execute("SELECT id, sent_at FROM sent_log").fetchall()
            drop = []
            for row_id, sent_at in rows:
                try:
                    written = datetime.fromisoformat(sent_at)
                except ValueError:
                    continue
                if written.tzinfo is not None and written < before:
                    drop.append((row_id,))
            if not drop:
                return 0
            conn.executemany("DELETE FROM sent_log WHERE id = ?", drop)
            return len(drop)

    # --- Safety probes (probes) ---

    def save_probe(self, runner: str, mode: str, version: str, fingerprint: str, *, passed: bool) -> None:
        """Record a passed probe, or delete the entry when a probe fails."""
        with self.write() as conn:
            if passed:
                conn.execute(
                    "INSERT OR REPLACE INTO probes (runner, mode, version, fingerprint) VALUES (?, ?, ?, ?)",
                    (runner, mode, version, fingerprint),
                )
            else:
                conn.execute("DELETE FROM probes WHERE runner = ? AND mode = ?", (runner, mode))

    def get_probe(self, runner: str, mode: str) -> ProbeEntry | None:
        """Stored probe entry for `(runner, mode)`, or None."""
        with self.read() as conn:
            row = conn.execute(
                "SELECT version, fingerprint FROM probes WHERE runner = ? AND mode = ?", (runner, mode)
            ).fetchone()
        return ProbeEntry(row[0], row[1]) if row else None

    # --- Press result outbox (outbox) ---

    def enqueue_result(self, result: Result, now: float) -> None:
        """Persist a finished press result until the inbox acknowledges it."""
        with self.write() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO outbox (press_id, item_id, ok, text, outcomes_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    result.press_id,
                    result.item_id,
                    int(result.ok),
                    result.text,
                    json.dumps([o.value for o in result.outcomes]),
                    now,
                ),
            )

    def pending_results(self) -> list[Result]:
        """Unacknowledged press results, oldest first."""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT press_id, item_id, ok, text, outcomes_json FROM outbox ORDER BY created_at"
            ).fetchall()
        return [
            Result(
                item_id=item_id,
                press_id=press_id,
                ok=bool(ok),
                text=text,
                outcomes=[LineOutcome(o) for o in json.loads(outcomes_json)],
            )
            for press_id, item_id, ok, text, outcomes_json in rows
        ]

    def ack_results(self, press_ids: Iterable[str]) -> None:
        """Delete press results acknowledged by the inbox."""
        ids = [(pid,) for pid in press_ids]
        if not ids:
            return
        with self.write() as conn:
            conn.executemany("DELETE FROM outbox WHERE press_id = ?", ids)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _entry_from_row(row: tuple) -> dict:
    (
        item_id,
        batch_at,
        first_at,
        day_number,
        kind,
        item_group,
        title,
        refs_json,
        facts_json,
        details_json,
        keys_json,
    ) = row
    entry: dict = {
        "id": item_id,
        "batch": batch_at,
        "first": first_at,
        "kind": kind,
        "group": item_group,
        "title": title,
        "refs": json.loads(refs_json),
        "facts": json.loads(facts_json),
        "details": json.loads(details_json),
        "keys": json.loads(keys_json),
    }
    if day_number is not None:
        entry["n"] = int(day_number)
    return entry


def _write_day(conn: sqlite3.Connection, day: dict) -> None:
    date = day["date"]
    conn.execute("INSERT OR REPLACE INTO watch_kv VALUES ('day_date', ?)", (json.dumps(date),))
    conn.execute("INSERT OR REPLACE INTO watch_kv VALUES ('day_next', ?)", (json.dumps(day["next"]),))
    conn.execute("UPDATE items SET day_date = '', day_number = NULL WHERE day_date = ?", (date,))
    for num_str, item_id in day.get("nums", {}).items():
        conn.execute(
            "UPDATE items SET day_date = ?, day_number = ? WHERE id = ?",
            (date, int(num_str), item_id),
        )


def _insert_notices(conn: sqlite3.Connection, notices: list[dict], limit: int) -> None:
    for notice in reversed(notices):
        conn.execute(
            "INSERT OR REPLACE INTO notices (id, created_at, kind, text) VALUES (?, ?, ?, ?)",
            (notice["id"], notice["at"], notice["kind"], notice["text"]),
        )
    conn.execute(
        """DELETE FROM notices WHERE id NOT IN (
            SELECT id FROM notices ORDER BY created_at DESC, rowid DESC LIMIT ?
        )""",
        (limit,),
    )
