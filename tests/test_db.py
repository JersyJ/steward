import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

from conftest import at
from steward.db import DAY, HOUR, LocalDB, WorkRow
from steward.inbox.models import ActionKind, LineOutcome, Plan, PlanAction, Result


def entry(number: int, *, kind: str = "mailbox", batch: str = "2026-12-15T09:30:00+01:00") -> dict:
    return {
        "id": f"{batch[:16]}#{number}",
        "n": number,
        "batch": batch,
        "first": batch,
        "kind": kind,
        "group": "Mail",
        "title": f"Item {number}",
        "refs": [f"m:{number}"],
        "facts": [f"fact {number}"],
        "details": [],
        "keys": [f"m:{number}"],
    }


def make_plan(plan_id: str = "a" * 16) -> Plan:
    return Plan(
        plan_id=plan_id,
        about="Summary",
        actions=[PlanAction(kind=ActionKind.MAIL_REPLY, ref="m:1", text="Reply")],
    )


def test_db_created_with_private_permissions_and_wal(tmp_path: Path):
    db_path = tmp_path / "state" / "steward.db"
    db = LocalDB(db_path)
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    with db.read() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_watch_check_commits_atomically_and_filters_open_items(tmp_path: Path):
    db = LocalDB(tmp_path / "steward.db")
    e1, e2 = entry(1), entry(2)
    day = {"date": "2026-12-15", "next": 3, "nums": {"1": e1["id"], "2": e2["id"]}}
    db.save_watch_check(
        saved={"morning": "2026-12-15", "seen": {"m:1": "2026-12-15T09:30:00+01:00"}, "day": day},
        new_entries=[e1, e2],
        open_ids={e1["id"], e2["id"]},
        notices=[{"id": "0" * 16, "at": "2026-12-15T09:30:00+01:00", "kind": "morning", "text": "Hi"}],
        notice_limit=20,
        keep_sent_after=at(2026, 12, 8),
        heartbeat="2026-12-15T09:30:00+01:00",
    )
    assert [num for _, num in db.load_open_items()] == [1, 2]
    assert db.heartbeat() == "2026-12-15T09:30:00+01:00"
    assert len(db.load_notices()) == 1

    unknown, _ = db.record_answers([e1["id"]], "done", "2026-12-15T09:35:00+01:00")
    assert unknown == []
    assert [item["id"] for item, _ in db.load_open_items()] == [e2["id"]]


def test_concurrent_sessions_and_plans_do_not_clobber_each_other(tmp_path: Path):
    db = LocalDB(tmp_path / "steward.db")
    e1 = entry(1)
    db.save_watch_check(
        saved={"day": {"date": "2026-12-15", "next": 2, "nums": {"1": e1["id"]}}},
        new_entries=[e1],
        open_ids={e1["id"]},
        notices=[],
        notice_limit=20,
        keep_sent_after=at(2026, 12, 8),
        heartbeat="2026-12-15T09:30:00+01:00",
    )
    p1 = make_plan("1" * 16)
    p2 = make_plan("2" * 16)
    db.set_plan(e1["id"], p1, now=100.0)
    # Second reader/process (e.g. `steward continue`) records a session without touching plans
    db2 = LocalDB(tmp_path / "steward.db")
    db2.start_session("copilot", e1["id"], now=101.0)
    assert db.has_session("copilot", e1["id"])
    # add_plans does not overwrite an existing revised plan
    already = db.add_plans({e1["id"]: p2}, now=102.0)
    assert already == {e1["id"]}
    stored = db.plan(e1["id"])
    assert stored is not None and stored.plan_id == p1.plan_id


def test_yes_and_work_claims_are_atomic(tmp_path: Path):
    db = LocalDB(tmp_path / "steward.db")
    action = PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:A", text="hi")
    db.record_yes("2026-12-15T09:30#1", "a" * 16, [LineOutcome.DONE], [action], now=100.0, session="sess-1")
    assert db.outcomes("a" * 16) == [LineOutcome.DONE]
    assert db.alert_session("2026-12-15T09:30#1") == "sess-1"

    row = WorkRow(
        "p:MSG1", "2026-12-15T09:30#1", "ws-1", "/tmp/work/p-MSG1", LineOutcome.UNSURE, "running", ""
    )
    assert db.claim_work(row, now=100.0) is True
    assert db.claim_work(row, now=101.0) is False
    assert db.lose_running_work("lost", now=102.0) == 1
    lost = db.work_record("p:MSG1")
    assert lost is not None and (lost.state, lost.result) == ("failed", "lost")


def test_rate_limits_enforce_hourly_and_daily_windows(tmp_path: Path):
    db = LocalDB(tmp_path / "steward.db")
    now = 1_800_000_000.0
    assert db.take_run("run", now, per_hour=2, per_day=3) is None
    assert db.take_run("run", now + 10, per_hour=2, per_day=3) is None
    assert db.take_run("run", now + 20, per_hour=2, per_day=3) is not None
    # Planning bucket is independent
    assert db.take_run("plan", now + 20, per_hour=1, per_day=5) is None
    # After an hour, one more fits under daily cap (3), fourth hits daily cap
    assert db.take_run("run", now + HOUR + 1, per_hour=2, per_day=3) is None
    assert db.take_run("run", now + HOUR + 2, per_hour=2, per_day=3) is not None
    # After a full day, old runs age out
    assert db.take_run("run", now + DAY + HOUR + 5, per_hour=2, per_day=3) is None


def test_sent_log_teams_lookup_and_pruning(tmp_path: Path):
    db = LocalDB(tmp_path / "steward.db")
    old = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    recent = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    db.log_sent(sent_at=old.isoformat(), kind="teams_pre", text="Old", normalized_text="old")
    db.log_sent(
        sent_at=recent.isoformat(),
        kind="teams_send",
        text="Recent",
        normalized_text="recent",
        outcome="done",
    )
    db.log_sent(sent_at=recent.isoformat(), kind="mail_reply", text="Mail", normalized_text="mail")
    assert db.teams_sent_texts() == {"old", "recent"}
    assert db.prune_sent_log(recent - timedelta(days=90)) == 1
    assert db.teams_sent_texts() == {"recent"}


def test_outbox_enqueue_and_ack(tmp_path: Path):
    db = LocalDB(tmp_path / "steward.db")
    r1 = Result(item_id="2026-12-15T09:30#1", press_id="1" * 16, ok=True, text="done")
    r2 = Result(
        item_id="2026-12-15T09:30#2",
        press_id="2" * 16,
        ok=False,
        text="fail",
        outcomes=[LineOutcome.FAILED],
    )
    db.enqueue_result(r1, now=10.0)
    db.enqueue_result(r2, now=20.0)
    assert db.pending_results() == [r1, r2]
    db.ack_results([r1.press_id])
    assert db.pending_results() == [r2]


def test_watch_sources_table_and_sqlite_lease_replace_lock_file(tmp_path: Path):
    db = LocalDB(tmp_path / "steward.db")
    db.save_watch_check(
        saved={
            "last_ok": {"mail": "2026-12-15T09:30:00+01:00"},
            "failing": {"teams": {"error": "timeout", "at": "2026-12-15T09:30:00+01:00"}},
        },
        new_entries=[],
        open_ids=None,
        notices=[],
        notice_limit=20,
        keep_sent_after=at(2026, 12, 8),
        heartbeat="2026-12-15T09:30:00+01:00",
    )
    loaded = db.load_watch_state()
    assert loaded["last_ok"] == {"mail": "2026-12-15T09:30:00+01:00"}
    assert loaded["failing"] == {"teams": {"error": "timeout", "at": "2026-12-15T09:30:00+01:00"}}

    # Live PID holds the lease; second caller is rejected until released or dead PID
    assert db.acquire_watch_lease(ttl=60.0) is True
    assert db.acquire_watch_lease(ttl=60.0) is False
    db.release_watch_lease()
    assert db.acquire_watch_lease(pid=999_999_999, ttl=60.0) is True
    # Stale/dead PID lease is reclaimed immediately
    assert db.acquire_watch_lease(ttl=60.0) is True
    assert not (tmp_path / "watch.lock").exists()
