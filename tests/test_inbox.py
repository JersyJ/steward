import asyncio
import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from steward.inbox import app as app_module
from steward.inbox.accounts import (
    Accounts,
    AccountsError,
    StewardAccount,
    UserAccount,
    hash_token,
    load_accounts,
    make_token,
)
from steward.inbox.app import SESSION_COOKIE, check_offline, check_status, create_app
from steward.inbox.models import (
    Action,
    ActionKind,
    HelloFrame,
    ItemIn,
    ItemsSyncFrame,
    ItemUpsertFrame,
    LineOutcome,
    NoticeIn,
    NoticeKind,
    NoticesSyncFrame,
    Plan,
    PlanAction,
    PressResultFrame,
    PressState,
    Result,
)
from steward.inbox.passwords import hash_password
from steward.inbox.settings import InboxSettings
from steward.inbox.store import (
    ALREADY_RAN,
    EXPIRED,
    LOST,
    LOST_YES,
    PLAN_CHANGED,
    KeptLine,
    Refused,
    Store,
)

ORIGIN = "https://steward.test"
PASSWORD = "correct horse battery staple"
OTHER_PASSWORD = "another very secure passphrase"
PASSWORD_HASH = hash_password(PASSWORD)
OTHER_PASSWORD_HASH = hash_password(OTHER_PASSWORD)

WORK_TOKEN = "work-" + "a" * 35
PERSONAL_TOKEN = "pers-" + "b" * 35
COLLEAGUE_TOKEN = "coll-" + "c" * 35

WORKER_A = "a" * 32
WORKER_B = "b" * 32
HTMX = {"HX-Request": "true"}


class Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def make_accounts() -> Accounts:
    return Accounts(
        (
            UserAccount(
                id="ann",
                label="Ann",
                password_hash=PASSWORD_HASH,
                stewards=(
                    StewardAccount("ann:work", "ann", "work", "Work", hash_token(WORK_TOKEN)),
                    StewardAccount("ann:personal", "ann", "personal", "Personal", hash_token(PERSONAL_TOKEN)),
                ),
            ),
            UserAccount(
                id="bob",
                label="Bob",
                password_hash=OTHER_PASSWORD_HASH,
                stewards=(StewardAccount("bob:work", "bob", "work", "Work", hash_token(COLLEAGUE_TOKEN)),),
            ),
        )
    )


def item_id(number: int) -> str:
    return f"2026-12-15T09:30#{number}"


def make_plan(
    *,
    plan_id: str = "1" * 16,
    about: str = "Sample Person asks for a seat.",
    actions: list[PlanAction] | None = None,
) -> Plan:
    return Plan(
        plan_id=plan_id,
        about=about,
        note="Checked their account.",
        actions=actions
        if actions is not None
        else [PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", target="Sample", text="Done!")],
    )


def make_item(
    number: int = 1, *, kind: str = "chat", title: str | None = None, plan: Plan | None = None
) -> ItemIn:
    return ItemIn(
        id=item_id(number),
        number=number,
        group="Teams",
        kind=kind,
        title=title or f"Item {number}",
        facts=[f"message {number}"],
        refs=["c:CHAT1"],
        received="09:30",
        continue_command=f"steward continue --steward work {item_id(number)}",
        plan=plan,
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def accounts() -> Accounts:
    return make_accounts()


@pytest.fixture
def settings(tmp_path: Path) -> InboxSettings:
    return InboxSettings(
        origin=ORIGIN,
        session_secret="s" * 40,
        state_db=tmp_path / "data" / "state.db",
        mirror_db=tmp_path / "run" / "mirror.db",
        press_lifetime=600,
        run_lifetime=1200,
        offline_push_minutes=15,
    )


@pytest.fixture
def app(
    settings: InboxSettings, accounts: Accounts, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> FastAPI:
    monkeypatch.setattr(app_module, "FAILED_LOGIN_DELAY", 0)
    return create_app(settings, accounts=accounts, clock=clock)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as tc:
        yield tc


def sign_in(client: TestClient, username: str = "ann", password: str = PASSWORD) -> None:
    resp = client.post("/login", data={"username": username, "password": password})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


def ws_headers(token: str = WORK_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def ws_send(ws, frame) -> dict:
    """Send a client frame and wait for its server ack, eliminating any async close race."""
    ws.send_text(frame.model_dump_json())
    ack = json.loads(ws.receive_text())
    assert ack["type"] == "ack"
    return ack


class TestAccountsLoader:
    def test_loads_valid_toml_and_authenticates_tokens(self, tmp_path: Path):
        raw, digest = make_token()
        path = tmp_path / "accounts.toml"
        path.write_text(
            f'[users.ann]\nlabel = "Ann"\npassword_hash = "{PASSWORD_HASH}"\n\n'
            f'[users.ann.stewards.work]\nlabel = "Work"\ntoken_hash = "{digest}"\n'
        )
        loaded = load_accounts(path)
        steward = loaded.authenticate_steward(raw)
        assert steward is not None and steward.id == "ann:work"
        assert loaded.authenticate_steward("wrong-token") is None

    def test_refuses_duplicate_token_hashes(self, tmp_path: Path):
        _, digest = make_token()
        path = tmp_path / "accounts.toml"
        path.write_text(
            f'[users.ann]\npassword_hash = "{PASSWORD_HASH}"\n'
            f'[users.ann.stewards.work]\ntoken_hash = "{digest}"\n'
            f'[users.bob]\npassword_hash = "{OTHER_PASSWORD_HASH}"\n'
            f'[users.bob.stewards.work]\ntoken_hash = "{digest}"\n'
        )
        with pytest.raises(AccountsError, match="Duplicate token_hash"):
            load_accounts(path)

    def test_reloading_accounts_picks_up_new_users_and_keeps_last_good_on_error(self, tmp_path: Path):
        from steward.inbox.accounts import ReloadingAccounts

        raw1, digest1 = make_token()
        raw2, digest2 = make_token()
        path = tmp_path / "accounts.toml"
        path.write_text(
            f'[users.ann]\npassword_hash = "{PASSWORD_HASH}"\n'
            f'[users.ann.stewards.work]\ntoken_hash = "{digest1}"\n'
        )
        reloader = ReloadingAccounts(path)
        assert reloader.authenticate_steward(raw1) is not None
        assert reloader.authenticate_steward(raw2) is None

        # Append a colleague without restarting
        path.write_text(
            path.read_text()
            + f'\n[users.bob]\npassword_hash = "{OTHER_PASSWORD_HASH}"\n'
            + f'[users.bob.stewards.work]\ntoken_hash = "{digest2}"\n'
        )
        assert reloader.authenticate_steward(raw2) is not None
        assert reloader.user("bob") is not None

        # Corrupt file keeps serving last valid accounts
        path.write_text("[broken toml")
        assert reloader.user("bob") is not None
        assert reloader.authenticate_steward(raw1) is not None


class TestAuthAndIsolation:
    def test_login_logout_and_per_user_session_generation(self, app: FastAPI):
        with (
            TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as ann,
            TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as bob,
        ):
            assert ann.get("/").status_code == 303
            assert ann.post("/login", data={"username": "ann", "password": "wrong"}).status_code == 401
            assert ann.post("/login", data={"username": "nobody", "password": PASSWORD}).status_code == 401

            sign_in(ann, "ann", PASSWORD)
            sign_in(bob, "bob", OTHER_PASSWORD)
            assert SESSION_COOKIE in ann.cookies
            assert ann.get("/").status_code == 200
            assert bob.get("/").status_code == 200

            assert ann.post("/logout").status_code == 303
            assert ann.get("/").status_code == 303
            assert bob.get("/").status_code == 200

    def test_cross_user_isolation_even_with_identical_item_ids(self, app: FastAPI):
        with (
            TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as ann,
            TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}) as bob,
        ):
            with ann.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws_ann:
                ws_send(
                    ws_ann,
                    HelloFrame(
                        worker_id=WORKER_A,
                        items=[make_item(1, title="Ann secret item", plan=make_plan())],
                        notices=[NoticeIn(id="a" * 16, kind=NoticeKind.PROBLEM, text="Ann notice")],
                    ),
                )
            with bob.websocket_connect("/api/ws", headers=ws_headers(COLLEAGUE_TOKEN)) as ws_bob:
                ws_send(
                    ws_bob,
                    HelloFrame(
                        worker_id=WORKER_B,
                        items=[make_item(1, title="Bob private item", plan=make_plan())],
                        notices=[NoticeIn(id="b" * 16, kind=NoticeKind.PROBLEM, text="Bob notice")],
                    ),
                )
            sign_in(ann, "ann", PASSWORD)
            sign_in(bob, "bob", OTHER_PASSWORD)

            ann_page = ann.get("/").text
            bob_page = bob.get("/").text
            assert "Ann secret item" in ann_page and "Bob private item" not in ann_page
            assert "Ann notice" in ann_page and "Bob notice" not in ann_page
            assert "Bob private item" in bob_page and "Ann secret item" not in bob_page

            resp = bob.post("/press", data={"steward": "personal", "item_id": item_id(1), "action": "ignore"})
            assert resp.status_code == 404

    def test_split_databases_keep_state_db_free_of_message_content(
        self, client: TestClient, settings: InboxSettings
    ):
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(
                ws,
                HelloFrame(
                    worker_id=WORKER_A,
                    items=[make_item(1, title="Confidential customer subject", plan=make_plan())],
                ),
            )
        conn = sqlite3.connect(settings.state_db)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        assert tables == {"user_sessions", "subscriptions"}
        assert b"Confidential customer subject" not in settings.state_db.read_bytes()


class TestMultiStewardAndWebSocket:
    def test_rejects_bad_auth_and_non_hello_first_frame(self, client: TestClient):
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/api/ws", headers=ws_headers("bad")) as ws,
        ):
            ws.receive_text()
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws.send_text(NoticesSyncFrame(notices=[]).model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()

    def test_two_stewards_for_one_user_stay_isolated_and_filterable(self, client: TestClient):
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws_work:
            ws_send(
                ws_work,
                HelloFrame(
                    worker_id=WORKER_A,
                    items=[make_item(1, title="Work item 1", plan=make_plan())],
                ),
            )
        with client.websocket_connect("/api/ws", headers=ws_headers(PERSONAL_TOKEN)) as ws_pers:
            ws_send(
                ws_pers,
                HelloFrame(
                    worker_id=WORKER_B,
                    items=[make_item(1, title="Personal item 1", plan=make_plan())],
                ),
            )
        sign_in(client, "ann", PASSWORD)
        all_html = client.get("/").text
        assert "Work item 1" in all_html and "Personal item 1" in all_html
        work_detail = client.get("/item", params={"steward": "work", "id": item_id(1)}).text
        assert "steward://continue?steward=work&item=" in work_detail

        work_only = client.get("/list?filter=work").text
        assert "Work item 1" in work_only and "Personal item 1" not in work_only
        pers_only = client.get("/list?filter=personal").text
        assert "Personal item 1" in pers_only and "Work item 1" not in pers_only

    def test_instant_press_dispatch_and_result_ack_over_websocket(self, client: TestClient):
        sign_in(client, "ann", PASSWORD)
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(
                ws,
                HelloFrame(
                    worker_id=WORKER_A,
                    items=[make_item(1, title="Work item 1", plan=make_plan())],
                ),
            )
            resp = client.post(
                "/press",
                data={"steward": "work", "item_id": item_id(1), "action": "ignore"},
                headers=HTMX,
            )
            assert resp.status_code == 200
            dispatched = json.loads(ws.receive_text())
            assert dispatched["type"] == "press.dispatch"
            press_id = dispatched["press"]["press_id"]
            assert dispatched["press"]["action"] == "ignore"

            ack = ws_send(
                ws,
                PressResultFrame(
                    result=Result(item_id=item_id(1), press_id=press_id, ok=True, text="Ignored")
                ),
            )
            assert ack == {"type": "ack", "press_ids": [press_id]}

            ws_send(ws, ItemsSyncFrame(items=[]))
            assert "Work item 1" not in client.get("/list").text

    def test_item_upsert_updates_plan_without_wiping_other_items(self, client: TestClient):
        sign_in(client, "ann", PASSWORD)
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(
                ws,
                HelloFrame(
                    worker_id=WORKER_A,
                    items=[make_item(1, title="First"), make_item(2, title="Second")],
                ),
            )
            ws_send(
                ws,
                ItemUpsertFrame(
                    item=make_item(1, title="First", plan=make_plan(about="Freshly planned summary"))
                ),
            )
            detail = client.get("/item", params={"steward": "work", "id": item_id(1)}).text
            assert "Freshly planned summary" in detail
            assert "Second" in client.get("/list").text

    def test_queued_press_while_offline_dispatches_on_reconnect(self, client: TestClient):
        sign_in(client, "ann", PASSWORD)
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(ws, HelloFrame(worker_id=WORKER_A, items=[make_item(1)]))
        resp = client.post(
            "/press", data={"steward": "work", "item_id": item_id(1), "action": "snooze", "span": "2h"}
        )
        assert resp.status_code == 303
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(ws, HelloFrame(worker_id=WORKER_A, items=[make_item(1)]))
            dispatched = json.loads(ws.receive_text())
            assert dispatched["type"] == "press.dispatch"
            assert dispatched["press"]["action"] == "snooze"
            assert dispatched["press"]["span"] == "2h"

    def test_last_connection_wins_and_requeues_lost_press_for_same_worker(
        self, app: FastAPI, client: TestClient
    ):
        sign_in(client, "ann", PASSWORD)
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws1:
            ws_send(ws1, HelloFrame(worker_id=WORKER_A, items=[make_item(1)]))
            client.post("/press", data={"steward": "work", "item_id": item_id(1), "action": "investigate"})
            first_dispatch = json.loads(ws1.receive_text())
            press_id = first_dispatch["press"]["press_id"]
            with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws2:
                ws_send(ws2, HelloFrame(worker_id=WORKER_A, items=[make_item(1)], holding=[]))
                requeued = json.loads(ws2.receive_text())
                assert requeued["press"]["press_id"] == press_id
                # While ws2 is connected, closing ws1 must NOT mark the steward offline!
                statuses = app.state.store.steward_statuses("ann")
                assert statuses[0].connected is True

    def test_notice_dismissal_scoped_to_steward(self, client: TestClient):
        sign_in(client, "ann", PASSWORD)
        with client.websocket_connect("/api/ws", headers=ws_headers(WORK_TOKEN)) as ws:
            ws_send(
                ws,
                HelloFrame(
                    worker_id=WORKER_A,
                    notices=[NoticeIn(id="a" * 16, kind=NoticeKind.PROBLEM, text="Disk full")],
                ),
            )
        assert "Disk full" in client.get("/list").text
        resp = client.post("/notices/dismiss", data={"notice_id": f"work/{'a' * 16}"}, headers=HTMX)
        assert resp.status_code == 200
        assert "Disk full" not in resp.text


class TestStoreRules:
    def test_yes_once_only_and_press_expiration(self, tmp_path: Path, accounts: Accounts):
        store = Store(tmp_path / "state.db", tmp_path / "mirror.db", accounts)
        store.create()
        p = make_plan()
        store.hello("ann:work", WORKER_A, [make_item(1, plan=p)], [], [], [], None, 100.0, 600, 1200)
        assert store.press(
            "ann:work",
            item_id(1),
            Action.YES,
            101.0,
            plan_id=p.plan_id,
            lines=[KeptLine(0, "Edited reply")],
        )
        assert not store.press("ann:work", item_id(1), Action.IGNORE, 102.0)

        claimed = store.claim_presses("ann:work", WORKER_A, 103.0, 600, 1200)
        assert len(claimed) == 1
        assert claimed[0].actions is not None and claimed[0].actions[0].edited is True

        store.apply_result(
            "ann:work",
            Result(
                item_id=item_id(1),
                press_id=claimed[0].press_id,
                ok=True,
                text="Sent",
                outcomes=[LineOutcome.DONE],
            ),
            104.0,
        )
        with pytest.raises(Refused, match=ALREADY_RAN):
            store.press(
                "ann:work",
                item_id(1),
                Action.YES,
                105.0,
                plan_id=p.plan_id,
                lines=[KeptLine(0, "Again")],
            )
        with pytest.raises(Refused, match=PLAN_CHANGED):
            store.press(
                "ann:work",
                item_id(1),
                Action.YES,
                105.0,
                plan_id="9" * 16,
                lines=[KeptLine(0, "Old")],
            )

    def test_expired_queued_and_lost_running_presses(self, tmp_path: Path, accounts: Accounts):
        store = Store(tmp_path / "state.db", tmp_path / "mirror.db", accounts)
        store.create()
        p = make_plan()
        store.hello(
            "ann:work", WORKER_A, [make_item(1, plan=p), make_item(2)], [], [], [], None, 100.0, 60, 120
        )
        assert store.press("ann:work", item_id(2), Action.IGNORE, 100.0)
        store.expire_presses(200.0, 60, 120)
        v2 = store.item("ann:work", item_id(2))
        assert v2 is not None and v2.press_state is PressState.FAILED and v2.result == EXPIRED

        assert store.press(
            "ann:work", item_id(1), Action.YES, 200.0, plan_id=p.plan_id, lines=[KeptLine(0, "Hi")]
        )
        store.claim_presses("ann:work", WORKER_A, 200.0, 60, 120)
        store.expire_presses(400.0, 60, 120)
        v1 = store.item("ann:work", item_id(1))
        assert v1 is not None and v1.press_state is PressState.FAILED and v1.result == LOST_YES

        assert store.press("ann:work", item_id(2), Action.IGNORE, 400.0)
        store.claim_presses("ann:work", WORKER_A, 400.0, 60, 120)
        store.expire_presses(600.0, 60, 120)
        v2_lost = store.item("ann:work", item_id(2))
        assert v2_lost is not None and v2_lost.result == LOST

    def test_check_status_and_offline_alert_helper(self, app: FastAPI):
        checked = datetime.fromisoformat("2026-12-15T09:00:00+01:00")
        ok_status = check_status(checked, checked.timestamp() + 300)
        late_status = check_status(checked, checked.timestamp() + 1800)
        assert ok_status is not None and ok_status.late is False
        assert late_status is not None and late_status.late is True
        with TestClient(app, base_url=ORIGIN, follow_redirects=False, headers={"Origin": ORIGIN}):
            assert asyncio.run(check_offline(app)) == 0

    def test_markdown_escapes_html_and_password_verification(self):
        from steward.inbox.app import markdown
        from steward.inbox.passwords import verify_password

        rendered = str(markdown("<script>alert(1)</script> **bold** [x](javascript:alert(1)) https://a.test"))
        assert "<script>" not in rendered and 'href="javascript:' not in rendered
        assert "<strong>bold</strong>" in rendered and 'href="https://a.test"' in rendered
        assert verify_password(PASSWORD, PASSWORD_HASH)
        assert not verify_password("wrong", PASSWORD_HASH)
        assert not verify_password("anything", "scrypt$1$2")
