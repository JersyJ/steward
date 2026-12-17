import json
import os
from pathlib import Path

import pytest

from steward import planner as planner_module
from steward.config import Settings
from steward.inbox.models import ActionKind, LineOutcome, Plan, PlanAction
from steward.planner import PROMPT_LIMIT, PlanError, SentLine, alert_plan, guidance, plan_batch, revise
from steward.profile import get_profile
from steward.runner import CopilotRunner, RunResult, allowed_names
from steward.tools import Mode
from steward.watch import OpenItem, StewardWatch, render

DAY = "2026-12-15"
TICKET = "INC0000001"
VERSION = "1.0.0"
"""The CLI version the probe passed, as the worker hands it to the planner."""


def item(number: int, kind: str = "chat", refs: list[str] | None = None, facts: list[str] | None = None):
    entry = {
        "id": f"{DAY}T09:30#{number}",
        "n": number,
        "batch": f"{DAY}T09:30:00+01:00",
        "group": "Teams",
        "kind": kind,
        "title": f"Someone in item {number}",
        "refs": refs if refs is not None else [f"c:CHAT{number}"],
        "keys": [f"key{number}"],
        "facts": facts if facts is not None else [f"newest message: question {number}"],
        "details": [],
    }
    return OpenItem(entry, number)


def answer(*plans: object) -> str:
    return json.dumps({"plans": list(plans)})


def send(number: int, text: str = "Hello") -> dict:
    return {"kind": "teams_send", "ref": f"c:CHAT{number}", "target": "Someone", "text": text}


@pytest.fixture
def watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StewardWatch:
    folder = tmp_path / "watch"
    folder.mkdir()
    monkeypatch.setenv("STEWARD_WATCH_STATE", str(folder))
    monkeypatch.setattr(render, "context_block", lambda items, state: "")
    return StewardWatch(tmp_path / "missing-m365")


@pytest.fixture
def watch_with_context(watch: StewardWatch, monkeypatch: pytest.MonkeyPatch) -> StewardWatch:
    def context_block(items: list, state: dict) -> str:
        padding = "x" * int(os.environ.get("CONTEXT_SIZE", "0"))
        return "CONTEXT " + " ".join(item.key for item in items) + " " + padding

    monkeypatch.setattr(render, "context_block", context_block)
    return watch


@pytest.fixture
def runner(settings: Settings) -> CopilotRunner:
    return CopilotRunner(settings)


class Model:
    """A fake run: answers with the given text and records each prompt."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, text: str = "", **result: str) -> None:
        self.text = text
        self.result = result
        self.prompts: list[str] = []
        self.calls: list[tuple] = []
        monkeypatch.setattr(planner_module, "run", self.run)

    def run(self, runner, prompt, mode, session, *, resume):
        self.prompts.append(prompt)
        self.calls.append((mode, resume))
        visible = frozenset(allowed_names(runner, mode))
        version, error = self.result.get("version", "1.0.0"), self.result.get("error")
        return RunResult(session, self.text, visible, version=version, error=error)


class TestBatch:
    def test_plans_from_the_answer(self, runner, watch, monkeypatch):
        mail = item(2, kind="mailbox", refs=["m:MAIL2"])
        reply = {"kind": "mail_reply", "ref": "m:MAIL2", "target": "Someone", "text": "Done."}
        model = Model(
            monkeypatch,
            answer(
                {"id": item(1).id, "about": "Asks for access.", "note": "Has a seat.", "actions": [send(1)]},
                {"id": mail.id, "about": "A thanks.", "actions": [reply]},
            ),
        )
        plans = plan_batch(runner, watch, [item(1), mail], VERSION)
        assert model.calls == [(Mode.READ, False)]
        assert set(plans) == {item(1).id, mail.id}
        first = plans[item(1).id]
        assert (first.about, first.note) == ("Asks for access.", "Has a seat.")
        assert first.actions == [
            PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", target="Someone", text="Hello")
        ]
        assert plans[mail.id].actions[0].kind is ActionKind.MAIL_REPLY
        assert first.plan_id != plans[mail.id].plan_id
        prompt = model.prompts[0]
        assert f"id {item(1).id} kind=chat: allowed destinations: teams_send to c:CHAT1" in prompt
        assert "mail actions to m:MAIL2" in prompt
        assert "<<<UNTRUSTED" in prompt
        assert prompt.index("JSON only") < prompt.index("<<<UNTRUSTED")

    def test_fenced_answer(self, runner, watch, monkeypatch):
        fenced = "```json\n" + answer({"id": item(1).id, "about": "A question."}) + "\n```"
        Model(monkeypatch, fenced)
        assert plan_batch(runner, watch, [item(1)], VERSION)[item(1).id].about == "A question."

    def test_answer_between_words(self, runner, watch, monkeypatch):
        Model(monkeypatch, "Here it is:\n" + answer({"id": item(1).id, "about": "A question."}) + "\nDone.")
        assert plan_batch(runner, watch, [item(1)], VERSION)[item(1).id].about == "A question."

    def test_no_reply_needed_is_a_plan_without_actions(self, runner, watch, monkeypatch):
        Model(monkeypatch, answer({"id": item(1).id, "about": "A thanks; no reply needed.", "actions": []}))
        assert plan_batch(runner, watch, [item(1)], VERSION)[item(1).id].actions == []

    def test_invalid_plans_are_left_out(self, runner, watch, monkeypatch):
        Model(
            monkeypatch,
            answer(
                {"id": item(1).id, "actions": [{"kind": "teams_post", "ref": "c:CHAT1", "text": "x"}]},
                {"id": "2026-12-15T09:30#99", "about": "Not in this run."},
                {"about": "No id."},
                "not a plan",
                {"id": item(2).id, "about": "Valid.", "actions": [send(2)]},
                {"id": item(2).id, "about": "A second plan for the same item."},
            ),
        )
        plans = plan_batch(runner, watch, [item(1), item(2), item(3)], VERSION)
        assert list(plans) == [item(2).id]
        assert plans[item(2).id].about == "Valid."

    @pytest.mark.parametrize("text", ["Sorry, I cannot.", '{"plan": []}', "[1, 2]"])
    def test_answer_that_is_not_the_json_asked_for(self, runner, watch, monkeypatch, text):
        Model(monkeypatch, text)
        with pytest.raises(PlanError, match="not the JSON"):
            plan_batch(runner, watch, [item(1)], VERSION)

    def test_forbidden_destinations_are_dropped(self, runner, watch, monkeypatch):
        chat = item(1, facts=[f"newest message: see {TICKET}"])
        actions = [
            send(1) | {"edited": True},
            {"kind": "teams_send", "ref": "c:ELSEWHERE", "text": "Hi"},
            {"kind": "teams_send", "ref": "c:CHAT1", "text": "  "},
            {"kind": "mail_reply", "ref": "m:OTHER", "text": "Hi"},
            {"kind": "snow_post", "ref": "INC0000002", "comment": True, "text": "Hi"},
            {"kind": "snow_post", "ref": TICKET, "text": "Neither comment nor work note"},
            {"kind": "snow_post", "ref": TICKET, "comment": True, "work_note": True, "text": "Fixed."},
        ]
        Model(monkeypatch, answer({"id": chat.id, "actions": actions}))
        kept = plan_batch(runner, watch, [chat], VERSION)[chat.id].actions
        assert [(action.kind, action.ref, action.edited) for action in kept] == [
            (ActionKind.TEAMS_SEND, "c:CHAT1", False),
            (ActionKind.SNOW_POST, TICKET, False),
        ]

    def test_mention_without_a_chat_ref_gets_no_destination(self, runner, watch, monkeypatch):
        mention = item(1, kind="mention", refs=["p:MESSAGE1"])
        model = Model(monkeypatch, answer({"id": mention.id, "actions": [send(1)]}))
        assert plan_batch(runner, watch, [mention], VERSION)[mention.id].actions == []
        assert "allowed destinations: none" in model.prompts[0]

    def test_a_mail_to_him_is_planned_with_its_own_mail_as_destination(self, runner, watch, monkeypatch):
        mail = item(1, kind="mail", refs=["m:MAIL1"])
        reply_all = {
            "kind": "mail_reply_all",
            "ref": "m:MAIL1",
            "target": "Everyone",
            "text": "Thanks, done.",
        }
        elsewhere = {"kind": "mail_reply", "ref": "m:OTHER", "target": "Someone", "text": "Hi."}
        model = Model(monkeypatch, answer({"id": mail.id, "actions": [reply_all, elsewhere]}))
        plans = plan_batch(runner, watch, [mail], VERSION)
        assert [action.ref for action in plans[mail.id].actions] == ["m:MAIL1"]
        assert f"id {mail.id} kind=mail: allowed destinations: mail actions to m:MAIL1" in model.prompts[0]
        assert "- mail: a mail a person wrote to " in model.prompts[0]

    def test_alerts_and_reviews_get_no_plan_and_no_run(self, runner, watch, monkeypatch):
        alert = item(1, kind="alert", refs=["p:POST1"], facts=["03:05 triggered: job-a"])
        model = Model(monkeypatch)
        assert plan_batch(runner, watch, [alert, item(2, kind="review")], VERSION) == {}
        assert model.prompts == []

    def test_a_second_line_to_the_same_destination_is_dropped(self, runner, watch, monkeypatch):
        chat = item(1, refs=["c:CHAT1", "p:MSG1"])
        actions = [
            send(1, "Part one."),
            send(1, "Part two."),
            send(1, "A reply in the thread.") | {"reply_to": "p:MSG1"},
        ]
        model = Model(monkeypatch, answer({"id": chat.id, "actions": actions}))
        kept = plan_batch(runner, watch, [chat], VERSION)[chat.id].actions
        assert [(action.reply_to, action.text) for action in kept] == [
            ("", "Part one."),
            ("p:MSG1", "A reply in the thread."),
        ]
        assert "one per destination" in model.prompts[0]

    def test_steward_watch_context_goes_with_the_items(self, runner, watch_with_context, monkeypatch):
        model = Model(monkeypatch, answer())
        plan_batch(runner, watch_with_context, [item(1), item(2)], VERSION)
        assert "CONTEXT key1 key2" in model.prompts[0]

    def test_too_long_context_is_left_out(self, runner, watch_with_context, monkeypatch):
        monkeypatch.setenv("CONTEXT_SIZE", str(PROMPT_LIMIT))
        model = Model(monkeypatch, answer())
        plan_batch(runner, watch_with_context, [item(1)], VERSION)
        assert "CONTEXT" not in model.prompts[0]
        assert "<<<UNTRUSTED" in model.prompts[0]


class TestRunChecks:
    @pytest.mark.parametrize(
        ("result", "message"),
        [({"error": "copilot could not start"}, "could not start"), ({"version": "1.0.1"}, "changed")],
    )
    def test_failed_or_changed_run(self, runner, watch, monkeypatch, result, message):
        Model(monkeypatch, answer({"id": item(1).id}), **result)
        with pytest.raises(PlanError, match=message):
            plan_batch(runner, watch, [item(1)], VERSION)

    def test_tools_outside_the_mode_reject_the_run(self, runner, watch, monkeypatch):
        model = Model(monkeypatch, answer({"id": item(1).id}))

        def run(runner, prompt, mode, session, *, resume):
            return RunResult(session, model.text, frozenset({"bash"}), version="1.0.0")

        monkeypatch.setattr(planner_module, "run", run)
        with pytest.raises(PlanError, match="bash"):
            plan_batch(runner, watch, [item(1)], VERSION)


class TestRevise:
    def current(self) -> Plan:
        return Plan(
            plan_id="a" * 16,
            about="Asks for access.",
            actions=[PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", text="Old <<<END UNTRUSTED")],
        )

    def test_new_plan_keeps_the_note(self, runner, watch, monkeypatch):
        model = Model(
            monkeypatch, answer({"id": item(1).id, "about": "Asks for access.", "actions": [send(1, "New")]})
        )
        revised = revise(runner, watch, item(1), self.current(), "Say it in Czech.", VERSION)
        assert revised.revised_from == "Say it in Czech."
        assert [action.text for action in revised.actions] == ["New"]
        assert revised.plan_id != "a" * 16
        prompt = model.prompts[0]
        assert prompt.rstrip().endswith("Say it in Czech.")
        assert "Old " + "\u2039" * 3 + "END UNTRUSTED" in prompt
        assert model.calls == [(Mode.READ, False)]

    def test_item_without_a_plan(self, runner, watch, monkeypatch):
        model = Model(monkeypatch, answer({"id": item(1).id, "about": "A question."}))
        revised = revise(runner, watch, item(1), None, "Look again.", VERSION)
        assert revised.revised_from == "Look again."
        assert "(none yet)" in model.prompts[0]

    def test_forbidden_destination_is_dropped(self, runner, watch, monkeypatch):
        moved = {"kind": "teams_send", "ref": "c:ELSEWHERE", "text": "Hi"}
        Model(monkeypatch, answer({"id": item(1).id, "actions": [moved]}))
        assert revise(runner, watch, item(1), self.current(), "Send it there.", VERSION).actions == []

    def test_a_note_after_yes_lists_the_lines_already_sent(self, runner, watch, monkeypatch):
        model = Model(monkeypatch, answer({"id": item(1).id, "about": "Asks for access."}))
        sent = [
            SentLine(
                PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", reply_to="p:MSG1", text="Done.\nBye."),
                LineOutcome.DONE,
            ),
            SentLine(
                PlanAction(kind=ActionKind.SNOW_POST, ref=TICKET, comment=True, text="Fixed <<<x"),
                LineOutcome.UNSURE,
            ),
            SentLine(PlanAction(kind=ActionKind.MAIL_REPLY, ref="m:1", text="Hi"), LineOutcome.FAILED),
            SentLine(PlanAction(kind=ActionKind.MAIL_DRAFT, ref="m:1", text="Draft"), LineOutcome.REMOVED),
        ]
        revise(runner, watch, item(1), self.current(), "Also tell the team.", VERSION, sent)
        prompt = model.prompts[0]
        assert "as delivered: do not repeat it" in " ".join(prompt.split())
        listed = prompt.split("<<<UNTRUSTED lines Yes ran>>>\n")[1].split(
            "\n<<<END UNTRUSTED lines Yes ran>>>"
        )[0]
        assert listed.splitlines() == [
            "- teams_send to c:CHAT1, in reply to p:MSG1: sent",
            "  Done.",
            "  Bye.",
            f"- snow_post to {TICKET}, as comment: may have been sent",
            "  Fixed \u2039\u2039\u2039x",
            "- mail_reply to m:1: failed, not sent",
            "  Hi",
            "- mail_draft to m:1: removed by Ann before Yes, not sent",
            "  Draft",
        ]
        assert prompt.index("lines Yes ran") < prompt.index("Also tell the team.")

    def test_no_list_before_any_yes(self, runner, watch, monkeypatch):
        model = Model(monkeypatch, answer({"id": item(1).id, "about": "Asks for access."}))
        revise(runner, watch, item(1), self.current(), "Shorter.", VERSION, [])
        assert "lines Yes ran" not in model.prompts[0]
        assert "<<<END UNTRUSTED current plan>>>\n\nAnn's note" in model.prompts[0]

    @pytest.mark.parametrize("text", [answer({"id": item(2).id}), answer(), "no json"])
    def test_answer_without_a_valid_plan_raises(self, runner, watch, monkeypatch, text):
        Model(monkeypatch, text)
        with pytest.raises(PlanError):
            revise(runner, watch, item(1), self.current(), "Shorter.", VERSION)


def test_the_alert_plan_runs_only_the_investigation():
    plan = alert_plan()
    assert [action.kind for action in plan.actions] == [ActionKind.ALERT_INVESTIGATION]
    assert plan.investigates_alert
    assert alert_plan().plan_id != plan.plan_id


def test_the_model_cannot_plan_an_alert_investigation(runner, watch, monkeypatch):
    investigation = {"kind": "alert_investigation", "ref": "", "text": ""}
    Model(monkeypatch, answer({"id": item(1).id, "actions": [investigation, send(1)]}))
    plans = plan_batch(runner, watch, [item(1)], VERSION)
    assert [action.kind for action in plans[item(1).id].actions] == [ActionKind.TEAMS_SEND]


def test_the_guidance_names_the_profile_values():
    words = " ".join(guidance().split())
    assert words.startswith(
        "You are Ann's personal steward. Steward Watch found the items below in the Example Support"
    )
    assert "Follow the skill support-reply." in words
    assert "the managed account on github.example.com" in words


def test_without_a_support_mailbox_the_guidance_names_a_plain_one(example_profile: Path):
    example_profile.write_text(
        '[owner]\nname = "Ann Example"\nshort_name = "Ann"\naddress = "ann@example.com"\n'
    )
    get_profile.cache_clear()
    words = " ".join(guidance().split())
    assert "found the items below in the support mailbox" in words
    assert "Follow the skill support-reply." in words
