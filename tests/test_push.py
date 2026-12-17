import asyncio
import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from steward.inbox.app import CONTENT_SECURITY_POLICY, check_offline, create_app
from steward.inbox.models import HelloFrame, ItemsSyncFrame, ItemUpsertFrame, PushSubscription
from steward.inbox.settings import InboxSettings
from test_inbox import (
    COLLEAGUE_TOKEN,
    ORIGIN,
    OTHER_PASSWORD,
    PASSWORD,
    WORK_TOKEN,
    WORKER_A,
    WORKER_B,
    Clock,
    item_id,
    make_accounts,
    make_item,
    make_plan,
    sign_in,
    ws_headers,
    ws_send,
)

PUBLIC_KEY = "B" + "A" * 86
SUBJECT = "https://steward.test"
ANN_PHONE = "https://web.push.apple.test/ann-phone"
BOB_PHONE = "https://fcm.googleapis.test/fcm/send/bob-phone"
KEYS = {"p256dh": "B" + "c" * 86, "auth": "a" * 22}
VAPID = {"private_key": "k" * 43, "public_key": PUBLIC_KEY, "subject": SUBJECT}
WAIT_SECONDS = 5.0


def subscription(endpoint: str = ANN_PHONE) -> dict:
    return {"endpoint": endpoint, "expirationTime": None, "keys": KEYS}


@dataclass(frozen=True)
class Sent:
    endpoint: str
    message: dict


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.statuses: dict[str, int] = {}
        self.release = threading.Event()
        self.release.set()

    def __call__(self, subscription: PushSubscription, payload: str) -> int:
        assert self.release.wait(WAIT_SECONDS)
        self.sent.append(Sent(subscription.endpoint, json.loads(payload)))
        return self.statuses.get(subscription.endpoint, 201)


def push_settings(
    tmp_path: Path,
    *,
    private_key: str | None = None,
    public_key: str | None = None,
    subject: str | None = None,
    offline_push_minutes: int = 15,
) -> InboxSettings:
    return InboxSettings(
        origin=ORIGIN,
        session_secret="s" * 40,
        state_db=tmp_path / "data" / "state.db",
        mirror_db=tmp_path / "run" / "mirror.db",
        offline_push_minutes=offline_push_minutes,
        vapid_private_key=SecretStr(private_key) if private_key is not None else None,
        vapid_public_key=public_key,
        vapid_subject=subject,
    )


def drained(app: FastAPI) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while app.state.pushes and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not app.state.pushes


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime.fromisoformat("2026-12-15T10:00:00+01:00").timestamp())


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def app(tmp_path: Path, clock: Clock, sender: FakeSender) -> FastAPI:
    cfg = push_settings(tmp_path, private_key="k" * 43, public_key=PUBLIC_KEY, subject=SUBJECT)
    return create_app(cfg, accounts=make_accounts(), clock=clock, sender=sender)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as tc:
        yield tc


class TestPushSettingsAndStatic:
    def test_vapid_settings_must_all_be_set(self, tmp_path: Path):
        with pytest.raises(ValidationError, match="all three VAPID"):
            push_settings(tmp_path, public_key=PUBLIC_KEY, subject=SUBJECT)

    def test_service_worker_served_without_login(self, client: TestClient):
        resp = client.get("/sw.js")
        assert resp.status_code == 200
        assert "showNotification" in resp.text
        assert resp.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


class TestMultiOwnerPush:
    def test_pushes_stay_isolated_per_user_and_label_multi_steward(self, app: FastAPI, sender: FakeSender):
        with (
            TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as ann,
            TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as bob,
        ):
            sign_in(ann, "ann", PASSWORD)
            sign_in(bob, "bob", OTHER_PASSWORD)
            assert ann.post("/push/on", json=subscription(ANN_PHONE)).status_code == 204
            assert bob.post("/push/on", json=subscription(BOB_PHONE)).status_code == 204

            with ann.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws_ann:
                ws_send(ws_ann, HelloFrame(worker_id=WORKER_A, items=[]))
                ws_send(ws_ann, ItemsSyncFrame(items=[make_item(1, plan=make_plan(about="Needs seat"))]))
            with bob.websocket_connect("/api/ws", headers=ws_headers(COLLEAGUE_TOKEN)) as ws_bob:
                ws_send(ws_bob, HelloFrame(worker_id=WORKER_B, items=[]))
                ws_send(ws_bob, ItemsSyncFrame(items=[make_item(1, plan=make_plan(about="Bob item"))]))
            drained(app)
            ann_msgs = [s.message for s in sender.sent if s.endpoint == ANN_PHONE]
            bob_msgs = [s.message for s in sender.sent if s.endpoint == BOB_PHONE]
            assert ann_msgs == [
                {
                    "title": "Steward (Work): 1 new",
                    "body": "#1 · Needs seat",
                    "url": f"/?steward=work&item={item_id(1).replace(':', '%3A').replace('#', '%23')}",
                }
            ]
            assert bob_msgs == [
                {
                    "title": "Steward: 1 new",
                    "body": "#1 · Bob item",
                    "url": f"/?steward=work&item={item_id(1).replace(':', '%3A').replace('#', '%23')}",
                }
            ]

    def test_item_upsert_with_plan_triggers_immediate_push(
        self, app: FastAPI, client: TestClient, sender: FakeSender
    ):
        sign_in(client, "ann", PASSWORD)
        assert client.post("/push/on", json=subscription(ANN_PHONE)).status_code == 204
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(ws, HelloFrame(worker_id=WORKER_A, items=[]))
            ws_send(ws, ItemsSyncFrame(items=[make_item(1, plan=None)]))
            drained(app)
            assert sender.sent == []
            ws_send(ws, ItemUpsertFrame(item=make_item(1, plan=make_plan(about="Ready plan"))))
        drained(app)
        assert len(sender.sent) == 1
        assert sender.sent[0].message["body"] == "#1 · Ready plan"

    def test_offline_web_push_fires_once_after_threshold_during_work_hours(
        self, app: FastAPI, client: TestClient, clock: Clock, sender: FakeSender
    ):
        sign_in(client, "ann", PASSWORD)
        assert client.post("/push/on", json=subscription(ANN_PHONE)).status_code == 204
        checked = datetime.fromisoformat("2026-12-15T10:00:00+01:00")
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(ws, HelloFrame(worker_id=WORKER_A, items=[], checked=checked))
        deadline = time.monotonic() + WAIT_SECONDS
        while app.state.store.steward_statuses("ann")[0].connected and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not app.state.store.steward_statuses("ann")[0].connected
        # Disconnected at 10:00. After 10 minutes: too early
        clock.now += 600
        assert asyncio.run(check_offline(app)) == 0
        drained(app)
        assert sender.sent == []

        # After 16 minutes: fires ONCE
        clock.now += 360
        assert asyncio.run(check_offline(app)) == 1
        drained(app)
        assert len(sender.sent) == 1
        assert sender.sent[0].message["title"] == "Steward (Work): offline"
        assert "10:00" in sender.sent[0].message["body"]

        # Checking again does not spam
        clock.now += 360
        assert asyncio.run(check_offline(app)) == 0

    def test_gone_subscription_is_dropped(self, app: FastAPI, client: TestClient, sender: FakeSender):
        sign_in(client, "ann", PASSWORD)
        assert client.post("/push/on", json=subscription(ANN_PHONE)).status_code == 204
        sender.statuses = {ANN_PHONE: 410}
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(ws, HelloFrame(worker_id=WORKER_A, items=[]))
            ws_send(ws, ItemsSyncFrame(items=[make_item(1, plan=make_plan())]))
        drained(app)
        assert app.state.store.subscriptions("ann") == []
