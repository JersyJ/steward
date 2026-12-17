import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from conftest import at, claude_stream
from steward import probe as probe_module
from steward import upkeep as upkeep_module
from steward import worker as worker_module
from steward.config import Settings
from steward.db import LocalDB, WorkRow
from steward.inbox.models import (
    AckFrame,
    Action,
    ActionKind,
    LineOutcome,
    Plan,
    PlanAction,
    Press,
    PressDispatchFrame,
    Result,
)
from steward.profile import Hours
from steward.runner import ClaudeRunner, CopilotRunner, RunResult, allowed_names
from steward.tools import Mode
from steward.watch import StewardWatch
from steward.worker import (
    WORK_LOST,
    WRONG_BUTTON,
    WRONG_SPAN,
    Worker,
    WorkState,
    continue_argv,
    continue_command,
    is_watch_due,
    received,
    session_id,
    work_session,
)

DAY = "2026-12-15"
BATCH_TIME = 1_797_323_400.0
HERE = Path(__file__).parent


def item_id(number: int) -> str:
    return f"{DAY}T09:30#{number}"


def make_entry(
    number: int, *, kind: str = "mailbox", title: str | None = None, refs: list[str] | None = None
) -> dict:
    return {
        "id": item_id(number),
        "n": number,
        "batch": f"{DAY}T09:30:00+01:00",
        "first": f"{DAY}T09:30:00+01:00",
        "group": "Mail",
        "kind": kind,
        "title": title or f"Item {number}",
        "refs": refs if refs is not None else [f"m:{number}"],
        "keys": [f"m:{number}"],
        "facts": [f"fact {number}"],
        "details": [],
    }


def seed_items(db: LocalDB, *entries: dict) -> None:
    day = {"date": DAY, "next": len(entries) + 1, "nums": {str(e["n"]): e["id"] for e in entries}}
    db.save_watch_check(
        saved={"morning": DAY, "day": day},
        new_entries=list(entries),
        open_ids={e["id"] for e in entries},
        notices=[],
        notice_limit=20,
        keep_sent_after=at(2020, 1, 1),
        heartbeat=f"{DAY}T09:30:00+01:00",
    )


class FakeSocket:
    """In-memory WebSocket endpoint for deterministic async worker tests."""

    def __init__(self, incoming: list[str] | None = None) -> None:
        self.sent: list[dict] = []
        self._in: asyncio.Queue[str | None] = asyncio.Queue()
        for msg in incoming or []:
            self._in.put_nowait(msg)

    async def send(self, message: str, /) -> None:
        self.sent.append(json.loads(message))

    async def recv(self) -> str:
        item = await self._in.get()
        if item is None:
            raise ConnectionError("closed")
        return item

    def push_server_frame(self, frame_json: str) -> None:
        self._in.put_nowait(frame_json)

    def close(self) -> None:
        self._in.put_nowait(None)


def make_worker(
    settings: Settings,
    db: LocalDB,
    *,
    now: float = BATCH_TIME,
    runner_name: str = "copilot",
) -> Worker:
    runner = CopilotRunner(settings) if runner_name == "copilot" else ClaudeRunner(settings)
    watch = StewardWatch(settings.m365, db=db)
    return Worker(settings, watch, runner, db=db, clock=lambda: now)


def approve_probe(
    settings: Settings, runner: CopilotRunner | ClaudeRunner, mode: Mode, version: str = "1.0.0"
) -> None:
    report = probe_module.ProbeReport(runner.name, mode, version, probe_module.fingerprint(runner, mode), ())
    probe_module.save_probe(settings.db_path, report)


class TestHelloAndOutbox:
    def test_hello_carries_items_outbox_and_ack_clears_outbox(self, settings: Settings):
        db = LocalDB(settings.db_path)
        seed_items(db, make_entry(1))
        pending = Result(item_id=item_id(1), press_id="a" * 16, ok=True, text="Done earlier")
        db.enqueue_result(pending, now=BATCH_TIME)

        worker = make_worker(settings, db)
        ws = FakeSocket([AckFrame(press_ids=["a" * 16]).model_dump_json()])
        ws.close()
        asyncio.run(worker.handle_connection(ws, plan=False))

        assert ws.sent[0]["type"] == "hello"
        assert [i["id"] for i in ws.sent[0]["items"]] == [item_id(1)]
        assert ws.sent[0]["results"][0]["press_id"] == "a" * 16
        assert db.pending_results() == []


class TestPressExecution:
    def test_ignore_and_snooze_dispatch_persist_and_sync_items(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        db = LocalDB(settings.db_path)
        seed_items(db, make_entry(1), make_entry(2))
        worker = make_worker(settings, db)

        p1 = Press(item_id=item_id(1), press_id="1" * 16, action=Action.IGNORE)
        p2 = Press(item_id=item_id(2), press_id="2" * 16, action=Action.SNOOZE, span="bad-span")
        ws = FakeSocket(
            [
                PressDispatchFrame(press=p1).model_dump_json(),
                PressDispatchFrame(press=p2).model_dump_json(),
            ]
        )

        async def drive() -> None:
            task = asyncio.create_task(worker.handle_connection(ws, plan=False))
            await asyncio.sleep(0.1)
            ws.close()
            await task
            await worker.drain()

        asyncio.run(drive())

        results = {f["result"]["press_id"]: f["result"] for f in ws.sent if f["type"] == "press.result"}
        assert results["1" * 16]["ok"] is True
        assert results["2" * 16]["ok"] is False
        assert WRONG_SPAN in results["2" * 16]["text"]
        # After Ignore succeeded, an items.sync went out containing only item #2
        syncs = [f for f in ws.sent if f["type"] == "items.sync"]
        assert syncs and [i["id"] for i in syncs[-1]["items"]] == [item_id(2)]

    def test_disallowed_action_is_refused_without_running(self, settings: Settings):
        db = LocalDB(settings.db_path)
        seed_items(db, make_entry(1, kind="deployment"))
        worker = make_worker(settings, db)
        bad = Press(item_id=item_id(1), press_id="3" * 16, action=Action.INVESTIGATE)
        ws = FakeSocket([PressDispatchFrame(press=bad).model_dump_json()])
        ws.close()
        asyncio.run(worker.handle_connection(ws, plan=False))
        results = [f["result"] for f in ws.sent if f["type"] == "press.result"]
        assert len(results) == 1
        assert results[0]["ok"] is False and results[0]["text"] == WRONG_BUTTON

    def test_yes_runs_once_and_sends_item_upsert(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        (tmp_path / "m365").symlink_to(HERE / "fake_cli.py")
        monkeypatch.setenv("FAKE_CLI_RECORD", str(tmp_path / "calls.jsonl"))
        settings = settings.model_copy(update={"m365": tmp_path / "m365"})
        db = LocalDB(settings.db_path)
        seed_items(db, make_entry(1, kind="chat", refs=["c:CHAT1"]))
        action = PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", text="Hello")
        stored_plan = Plan(plan_id="a" * 16, about="Chat", actions=[action])
        db.set_plan(item_id(1), stored_plan, now=BATCH_TIME)

        worker = make_worker(settings, db)
        p_yes = Press(
            item_id=item_id(1),
            press_id="4" * 16,
            action=Action.YES,
            plan_id=stored_plan.plan_id,
            actions=[action],
        )
        p_again = Press(
            item_id=item_id(1),
            press_id="5" * 16,
            action=Action.YES,
            plan_id=stored_plan.plan_id,
            actions=[action],
        )
        ws = FakeSocket([PressDispatchFrame(press=p_yes).model_dump_json()])

        async def drive() -> None:
            task = asyncio.create_task(worker.handle_connection(ws, plan=False))
            await asyncio.sleep(0.2)
            ws.push_server_frame(PressDispatchFrame(press=p_again).model_dump_json())
            await asyncio.sleep(0.1)
            ws.close()
            await task
            await worker.drain()

        asyncio.run(drive())

        results = {f["result"]["press_id"]: f["result"] for f in ws.sent if f["type"] == "press.result"}
        assert results["4" * 16]["ok"] is True
        assert results["4" * 16]["outcomes"] == ["done"]
        assert results["5" * 16]["ok"] is False
        assert "already ran" in results["5" * 16]["text"]
        assert any(f["type"] == "item.upsert" and f["item"]["id"] == item_id(1) for f in ws.sent)


class TestPlanningAndWorkRuns:
    def test_background_planner_pushes_item_upsert_when_done(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        db = LocalDB(settings.db_path)
        seed_items(db, make_entry(1, kind="mailbox"))
        runner = CopilotRunner(settings)
        approve_probe(settings, runner, Mode.READ, "1.0.0")
        monkeypatch.setattr(probe_module, "installed_version", lambda r: "1.0.0")
        generated = Plan(plan_id="b" * 16, about="Planned summary", actions=[])
        monkeypatch.setattr(worker_module, "plan_batch", lambda r, w, items, v: {item_id(1): generated})

        worker = make_worker(settings, db)
        ws = FakeSocket()

        async def drive() -> None:
            task = asyncio.create_task(worker.handle_connection(ws, plan=True))
            await asyncio.sleep(0.15)
            ws.close()
            await task
            await worker.drain()

        asyncio.run(drive())

        upserts = [f for f in ws.sent if f["type"] == "item.upsert"]
        assert len(upserts) == 1
        assert upserts[0]["item"]["plan"]["about"] == "Planned summary"

    def test_running_work_record_is_marked_lost_on_restart(self, settings: Settings):
        db = LocalDB(settings.db_path)
        db.claim_work(
            WorkRow(
                "p:REQ1",
                item_id(1),
                "s-1",
                str(settings.work_root / "p-REQ1"),
                LineOutcome.DONE,
                "running",
                "",
            ),
            now=BATCH_TIME,
        )
        make_worker(settings, db)
        row = db.work_record("p:REQ1")
        assert row is not None and row.state == WorkState.FAILED.value and row.result == WORK_LOST

    def test_alert_investigation_records_session_for_continue(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        db = LocalDB(settings.db_path)
        seed_items(db, make_entry(1, kind="alert", refs=["p:AL1"]))
        work_cli = CopilotRunner(settings)
        approve_probe(settings, work_cli, Mode.WORK, "2.1.347")
        monkeypatch.setattr(probe_module, "installed_version", lambda r: "2.1.347")
        monkeypatch.setattr(upkeep_module, "signing_key_loaded", lambda env: True)
        fake_res = RunResult(
            session_id="s-alert",
            text="Root cause: expired cert",
            visible_tools=allowed_names(work_cli, Mode.READ),
            version="2.1.347",
        )
        monkeypatch.setattr(worker_module, "run", lambda *a, **kw: fake_res)
        monkeypatch.setattr(worker_module, "checked", lambda runner, mode, res: res)

        worker = make_worker(settings, db)
        ws = FakeSocket()

        async def drive() -> None:
            task = asyncio.create_task(worker.handle_connection(ws, plan=True))
            await asyncio.sleep(0.1)
            stored = db.plan(item_id(1))
            assert stored is not None and stored.investigates_alert
            p_yes = Press(
                item_id=item_id(1),
                press_id="6" * 16,
                action=Action.YES,
                plan_id=stored.plan_id,
                actions=stored.actions,
            )
            ws.push_server_frame(PressDispatchFrame(press=p_yes).model_dump_json())
            await asyncio.sleep(0.15)
            ws.close()
            await task
            await worker.drain()

        asyncio.run(drive())

        results = [f["result"] for f in ws.sent if f["type"] == "press.result"]
        assert results and results[0]["ok"] is True and "expired cert" in results[0]["text"]
        wsess = work_session(settings, db, worker._items[item_id(1)])
        assert wsess is not None and wsess.folder.is_dir()


class TestSchedulerAndContinue:
    @pytest.mark.parametrize(
        ("moment", "last_check", "expected"),
        [
            (at(2026, 12, 15, 9, 0), None, True),
            (at(2026, 12, 15, 9, 0), at(2026, 12, 15, 8, 57), False),
            (at(2026, 12, 15, 9, 0), at(2026, 12, 15, 8, 55), True),
            (at(2026, 12, 15, 7, 55), None, False),
            (at(2026, 12, 15, 19, 0), None, False),
            (at(2026, 12, 19, 10, 0), None, False),  # Saturday
        ],
    )
    def test_is_watch_due(self, moment: datetime, last_check: datetime | None, expected: bool):
        assert is_watch_due(moment, Hours(), 5, last_check) is expected

    def test_on_watch_done_immediately_pushes_items_sync(self, settings: Settings):
        db = LocalDB(settings.db_path)
        worker = make_worker(settings, db)
        ws = FakeSocket()
        worker._ws = ws
        seed_items(db, make_entry(1, kind="deployment"))
        asyncio.run(worker.on_watch_done())
        assert ws.sent and ws.sent[0]["type"] == "items.sync"
        assert [i["id"] for i in ws.sent[0]["items"]] == [item_id(1)]

    def test_continue_helpers(self, settings: Settings):
        db = LocalDB(settings.db_path)
        e1 = make_entry(1)
        seed_items(db, e1)
        item = StewardWatch(settings.m365, db=db).open_items()[0]
        cmd = continue_command(item, "work")
        assert "--steward work" in cmd and item.id in cmd
        assert received(e1, BATCH_TIME) == "09:30"
        runner = CopilotRunner(settings)
        argv_new = continue_argv(runner, item, "prompt", started=False)
        argv_resume = continue_argv(runner, item, "prompt", started=True)
        assert "--session-id" in argv_new and session_id("copilot", item.id) in argv_new
        assert argv_resume == [str(runner.executable), "--resume", session_id("copilot", item.id)]
        assert claude_stream([], [])
