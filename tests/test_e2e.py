import asyncio
import json
import socket as sock
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import httpx2
import pytest
import uvicorn
from fastapi import FastAPI

from conftest import at
from steward.config import Settings
from steward.db import LocalDB
from steward.inbox.accounts import (
    Accounts,
    ReloadingAccounts,
    StewardAccount,
    UserAccount,
    hash_token,
)
from steward.inbox.app import SESSION_COOKIE, check_offline, create_app
from steward.inbox.models import ActionKind, Plan, PlanAction, PressState, PushKeys, PushSubscription
from steward.inbox.passwords import hash_password
from steward.inbox.settings import InboxSettings
from steward.runner import CopilotRunner
from steward.watch.reader import StewardWatch
from steward.worker import Worker

HERE = Path(__file__).parent
ORIGIN = "https://steward.test"
PASS_ANN = "ann-passphrase-for-e2e-test"
PASS_BOB = "bob-passphrase-for-e2e-test"
PASS_CHARLIE = "charlie-passphrase-e2e-test"
ANN_HASH = hash_password(PASS_ANN)
BOB_HASH = hash_password(PASS_BOB)
CHARLIE_HASH = hash_password(PASS_CHARLIE)

ANN_WORK_TOKEN = "ann-work-" + "a" * 32
ANN_PERS_TOKEN = "ann-pers-" + "p" * 32
BOB_WORK_TOKEN = "bob-work-" + "b" * 32
CHARLIE_TOKEN = "charlie--" + "c" * 32


def _make_accounts() -> Accounts:
    return Accounts(
        (
            UserAccount(
                id="ann",
                label="Ann",
                password_hash=ANN_HASH,
                stewards=(
                    StewardAccount("ann:work", "ann", "work", "Work", hash_token(ANN_WORK_TOKEN)),
                    StewardAccount("ann:personal", "ann", "personal", "Personal", hash_token(ANN_PERS_TOKEN)),
                ),
            ),
            UserAccount(
                id="bob",
                label="Bob",
                password_hash=BOB_HASH,
                stewards=(StewardAccount("bob:work", "bob", "work", "Work", hash_token(BOB_WORK_TOKEN)),),
            ),
        )
    )


def _seed_item(
    db: LocalDB,
    number: int,
    *,
    title: str = "Sample chat",
    kind: str = "chat",
    refs: list[str] | None = None,
    plan: Plan | None = None,
) -> str:
    batch = "2026-12-15T09:30:00+01:00"
    item_id = f"2026-12-15T09:30#{number}"
    existing = db.load_sent()
    nums = {str(e["n"]): e["id"] for e in existing}
    nums[str(number)] = item_id
    entry = {
        "id": item_id,
        "n": number,
        "batch": batch,
        "first": batch,
        "kind": kind,
        "group": "Teams",
        "title": title,
        "refs": refs or ["c:CHAT1"],
        "facts": ["Hello there"],
        "details": [],
        "keys": [f"k:{number}"],
    }
    open_ids = {e["id"] for e in existing} | {item_id}
    db.save_watch_check(
        saved={"day": {"date": "2026-12-15", "next": max(map(int, nums)) + 1, "nums": nums}},
        new_entries=[entry],
        open_ids=open_ids,
        notices=[],
        notice_limit=20,
        keep_sent_after=at(2026, 12, 1, 0, 0),
        heartbeat=batch,
    )
    if plan is not None:
        db.set_plan(item_id, plan, time.time())
    return item_id


def _make_worker(tmp_path: Path, name: str, *, m365_log: Path | None = None) -> tuple[LocalDB, Worker]:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    m365 = root / "m365"
    snow = root / "snow"
    if not m365.exists():
        m365.symlink_to(HERE / "fake_cli.py")
    if not snow.exists():
        snow.symlink_to(HERE / "fake_cli.py")
    cfg = Settings(
        workdir=root,
        state_dir=root / "state",
        m365=m365,
        snow=snow,
        claude=root / "claude",
        copilot=root / "copilot",
    )
    db = LocalDB(cfg.db_path)
    watch = StewardWatch(cfg.m365, db=db)
    worker = Worker(cfg, watch, CopilotRunner(cfg), db=db)
    if m365_log is not None:
        m365_log.parent.mkdir(parents=True, exist_ok=True)
    return db, worker


@contextmanager
def live_server(
    tmp_path: Path,
    *,
    accounts: Accounts | ReloadingAccounts | None = None,
    clock=time.time,
    sender=None,
) -> Generator[tuple[FastAPI, str, str]]:
    with sock.socket(sock.AF_INET, sock.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    cfg = InboxSettings(
        origin=ORIGIN,
        session_secret="e" * 40,
        state_db=tmp_path / "srv-state.db",
        mirror_db=tmp_path / "srv-mirror.db",
    )
    app = create_app(cfg, accounts=accounts or _make_accounts(), clock=clock, sender=sender)
    if sender is not None:
        app.state.sender = sender
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    try:
        yield app, base_url, f"ws://127.0.0.1:{port}/api/ws"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _login(base_url: str, username: str, password: str) -> httpx2.Client:
    with httpx2.Client(base_url=base_url, headers={"Origin": ORIGIN}, follow_redirects=False) as tmp:
        resp = tmp.post("/login", data={"username": username, "password": password})
    assert resp.status_code == 303, resp.text
    cookie = resp.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    return httpx2.Client(
        base_url=base_url,
        headers={"Origin": ORIGIN, "HX-Request": "true"},
        cookies={SESSION_COOKIE: cookie},
        follow_redirects=False,
    )


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.02)


def test_e2e_yes_press_sends_via_cli_and_enforces_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Full loop: SQLite item + plan -> Worker WS -> Browser login & Yes press -> fake m365 send -> ack."""
    log_file = tmp_path / "cli.jsonl"
    monkeypatch.setenv("FAKE_CLI_RECORD", str(log_file))
    db, worker = _make_worker(tmp_path, "ann-work", m365_log=log_file)
    plan = Plan(
        plan_id="a" * 16,
        about="Colleague asks for status.",
        actions=[PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", target="Alex", text="Original")],
    )
    iid = _seed_item(db, 1, title="Status ping", plan=plan)

    with live_server(tmp_path) as (app, origin, ws_url):
        client = _login(origin, "ann", PASS_ANN)

        async def scenario() -> None:
            stop = asyncio.Event()
            task = asyncio.create_task(worker.run_forever(ws_url, ANN_WORK_TOKEN, stop, run_watch=False))
            try:
                await _wait_until(lambda: len(app.state.store.items("ann")) == 1)
                page = await asyncio.to_thread(client.get, "/")
                assert page.status_code == 200 and "Status ping" in page.text

                # Browser approves Yes with edited text
                press_resp = await asyncio.to_thread(
                    client.post,
                    "/press",
                    data={
                        "steward": "work",
                        "item_id": iid,
                        "action": "yes",
                        "plan_id": plan.plan_id,
                        "line": "0",
                        "text": "Edited live reply",
                    },
                )
                assert press_resp.status_code == 200

                # Wait for server to apply press.result AND send ack clearing worker outbox
                await _wait_until(
                    lambda: (
                        (view := app.state.store.item("ann:work", iid)) is not None
                        and view.press_state is PressState.DONE
                        and db.pending_results() == []
                    )
                )
                calls = [json.loads(line) for line in log_file.read_text().splitlines() if line.strip()]
                assert len(calls) == 1
                assert calls[0]["program"] == "m365"
                assert calls[0]["argv"][:2] == ["teams", "write"]
                assert "c:CHAT1" in calls[0]["argv"]
                assert calls[0]["stdin"] == "Edited live reply" or "Edited live reply" in calls[0]["argv"]
                assert "edited live reply" in db.teams_sent_texts()

                # Second Yes on the same plan_id must be refused (at-most-once)
                dup = await asyncio.to_thread(
                    client.post,
                    "/press",
                    data={
                        "steward": "work",
                        "item_id": iid,
                        "action": "yes",
                        "plan_id": plan.plan_id,
                        "line": "0",
                        "text": "Should never send twice",
                    },
                )
                assert "already ran" in dup.text.lower()
                assert len(log_file.read_text().splitlines()) == 1
            finally:
                stop.set()
                await task
                client.close()

        asyncio.run(scenario())


def test_e2e_ignore_snooze_and_offline_reconnect_recovery(tmp_path: Path):
    """Ignore & snooze live, plus a press queued while laptop is offline executes right on reconnect."""
    db, worker1 = _make_worker(tmp_path, "ann-work")
    id1 = _seed_item(db, 1, title="Ignore me")
    id2 = _seed_item(db, 2, title="Snooze me")
    id3 = _seed_item(db, 3, title="Offline ignore")

    with live_server(tmp_path) as (app, origin, ws_url):
        client = _login(origin, "ann", PASS_ANN)

        async def scenario() -> None:
            # 1. Connect worker1, handle live ignore + snooze
            stop1 = asyncio.Event()
            task1 = asyncio.create_task(worker1.run_forever(ws_url, ANN_WORK_TOKEN, stop1, run_watch=False))
            await _wait_until(lambda: len(app.state.store.items("ann")) == 3)

            r1 = await asyncio.to_thread(
                client.post, "/press", data={"steward": "work", "item_id": id1, "action": "ignore"}
            )
            r2 = await asyncio.to_thread(
                client.post,
                "/press",
                data={"steward": "work", "item_id": id2, "action": "snooze", "span": "2h"},
            )
            assert r1.status_code == 200 and r2.status_code == 200
            await _wait_until(lambda: [v.item.id for v in app.state.store.items("ann")] == [id3])

            # 2. Disconnect laptop cleanly
            stop1.set()
            await task1
            await _wait_until(lambda: app.state.store.steward_statuses("ann")[0].connected is False)

            # 3. Queue a press while laptop is offline
            r3 = await asyncio.to_thread(
                client.post, "/press", data={"steward": "work", "item_id": id3, "action": "ignore"}
            )
            assert r3.status_code == 200

            # 4. Reconnect with a fresh Worker on the same SQLite DB -> queued press runs immediately
            _, worker2 = _make_worker(tmp_path, "ann-work")
            stop2 = asyncio.Event()
            task2 = asyncio.create_task(worker2.run_forever(ws_url, ANN_WORK_TOKEN, stop2, run_watch=False))
            try:
                await _wait_until(lambda: app.state.store.items("ann") == [])
                assert db.pending_results() == []
            finally:
                stop2.set()
                await task2
                client.close()

        asyncio.run(scenario())


def test_e2e_multi_owner_and_multi_steward_isolation(tmp_path: Path):
    """Two owners and two stewards connected to one server stay completely isolated."""
    ann_work_db, ann_work = _make_worker(tmp_path, "ann-work")
    ann_pers_db, ann_pers = _make_worker(tmp_path, "ann-pers")
    bob_db, bob_work = _make_worker(tmp_path, "bob-work")

    _seed_item(ann_work_db, 1, title="Ann secret work item")
    _seed_item(ann_pers_db, 1, title="Ann personal errand")
    bob_id = _seed_item(bob_db, 1, title="Bob private incident")

    with live_server(tmp_path) as (app, origin, ws_url):
        ann = _login(origin, "ann", PASS_ANN)
        bob = _login(origin, "bob", PASS_BOB)

        async def scenario() -> None:
            stop = asyncio.Event()
            tasks = [
                asyncio.create_task(ann_work.run_forever(ws_url, ANN_WORK_TOKEN, stop, run_watch=False)),
                asyncio.create_task(ann_pers.run_forever(ws_url, ANN_PERS_TOKEN, stop, run_watch=False)),
                asyncio.create_task(bob_work.run_forever(ws_url, BOB_WORK_TOKEN, stop, run_watch=False)),
            ]
            try:
                await _wait_until(
                    lambda: len(app.state.store.items("ann")) == 2 and len(app.state.store.items("bob")) == 1
                )
                ann_all = (await asyncio.to_thread(ann.get, "/")).text
                assert "Ann secret work item" in ann_all
                assert "Ann personal errand" in ann_all
                assert "Bob private incident" not in ann_all

                ann_pers_only = (await asyncio.to_thread(ann.get, "/?filter=personal")).text
                assert "Ann personal errand" in ann_pers_only
                assert "Ann secret work item" not in ann_pers_only

                bob_page = (await asyncio.to_thread(bob.get, "/")).text
                assert "Bob private incident" in bob_page
                assert "Ann secret work item" not in bob_page

                # Ann cannot press Bob's item id even with matching slug "work"
                cross = await asyncio.to_thread(
                    ann.post, "/press", data={"steward": "work", "item_id": bob_id, "action": "ignore"}
                )
                assert cross.status_code == 200
                # Bob's item remains untouched
                assert len(app.state.store.items("bob")) == 1
            finally:
                stop.set()
                await asyncio.gather(*tasks)
                ann.close()
                bob.close()

        asyncio.run(scenario())


def test_e2e_accounts_toml_hot_reload(tmp_path: Path):
    """Adding a user + steward to accounts.toml takes effect immediately without restarting the server."""
    acc_file = tmp_path / "accounts.toml"
    base_toml = f"""
[users.ann]
label = "Ann"
password_hash = "{ANN_HASH}"

[users.ann.stewards.work]
label = "Work"
token_hash = "{hash_token(ANN_WORK_TOKEN)}"
"""
    acc_file.write_text(base_toml, encoding="utf-8")
    reloading = ReloadingAccounts(acc_file)

    with live_server(tmp_path, accounts=reloading) as (app, origin, ws_url):
        # Before reload, charlie cannot log in
        client = httpx2.Client(base_url=origin, headers={"Origin": ORIGIN})
        denied = client.post("/login", data={"username": "charlie", "password": PASS_CHARLIE})
        assert denied.status_code == 401
        client.close()

        # Hot-add charlie to accounts.toml
        acc_file.write_text(
            base_toml
            + f"""
[users.charlie]
label = "Charlie"
password_hash = "{CHARLIE_HASH}"

[users.charlie.stewards.laptop]
label = "Laptop"
token_hash = "{hash_token(CHARLIE_TOKEN)}"
""",
            encoding="utf-8",
        )

        # Charlie immediately connects over WS and logs into the UI
        charlie_db, charlie_worker = _make_worker(tmp_path, "charlie")
        _seed_item(charlie_db, 1, title="Charlie hot-reloaded item")
        charlie_http = _login(origin, "charlie", PASS_CHARLIE)

        async def scenario() -> None:
            stop = asyncio.Event()
            task = asyncio.create_task(
                charlie_worker.run_forever(ws_url, CHARLIE_TOKEN, stop, run_watch=False)
            )
            try:
                await _wait_until(lambda: len(app.state.store.items("charlie")) == 1)
                page = (await asyncio.to_thread(charlie_http.get, "/")).text
                assert "Charlie hot-reloaded item" in page
            finally:
                stop.set()
                await task
                charlie_http.close()

        asyncio.run(scenario())


def test_e2e_offline_push_alert_targets_only_owner(tmp_path: Path):
    """Disconnecting past threshold in working hours pushes once to that steward's owner only."""
    now = [datetime(2026, 12, 15, 10, 0, tzinfo=at(2026, 12, 15, 10, 0).tzinfo).timestamp()]
    sent: list[tuple[str, dict]] = []

    def fake_send(sub: PushSubscription, payload: str) -> int:
        sent.append((sub.endpoint, json.loads(payload)))
        return 201

    db, worker = _make_worker(tmp_path, "ann-work")
    _seed_item(db, 1, title="Item before offline")

    with live_server(tmp_path, clock=lambda: now[0], sender=fake_send) as (app, _origin, ws_url):
        keys = PushKeys(p256dh="A" * 40, auth="B" * 24)
        app.state.store.subscribe(
            "ann", PushSubscription(endpoint="https://push.test/ann", keys=keys), now[0]
        )
        app.state.store.subscribe(
            "bob", PushSubscription(endpoint="https://push.test/bob", keys=keys), now[0]
        )

        async def scenario() -> None:
            stop = asyncio.Event()
            task = asyncio.create_task(worker.run_forever(ws_url, ANN_WORK_TOKEN, stop, run_watch=False))
            await _wait_until(lambda: app.state.store.steward_statuses("ann")[0].connected is True)
            stop.set()
            await task
            await _wait_until(lambda: app.state.store.steward_statuses("ann")[0].connected is False)

            # Advance 20 minutes during working hours (threshold = 15m) -> 1 push to Ann only
            now[0] += 20 * 60
            await check_offline(app)
            await check_offline(app)  # idempotent: only one alert per outage

        asyncio.run(scenario())

        assert len(sent) == 1
        assert sent[0][0] == "https://push.test/ann"
        assert "offline" in sent[0][1]["title"].lower()
