import json
import re
import sys
import unicodedata
from pathlib import Path

import pytest

from steward import actions
from steward.actions import (
    AI_MENTION,
    acknowledge,
    canonical,
    defuse_ai,
    destination_allowed,
    normalized,
    pressed_lines,
    run_plan,
)
from steward.config import Settings
from steward.db import LocalDB
from steward.inbox.models import Action, ActionKind, LineOutcome, Plan, PlanAction, Press
from steward.profile import get_profile
from steward.watch import OpenItem, Report

HERE = Path(__file__).parent
PLAN_ID = "a" * 16
TICKET = "INC0000001"
ACKNOWLEDGEMENT = "Picked up by Ann's steward"

TEAMS = PlanAction(
    kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", reply_to="p:MSG1", target="Person A", text="Hello **A**"
)
MAIL = PlanAction(kind=ActionKind.MAIL_REPLY, ref="m:MAIL1", target="Person B", text="Thanks, done.")
SNOW = PlanAction(
    kind=ActionKind.SNOW_POST,
    ref=TICKET,
    target=TICKET,
    comment=True,
    work_note=True,
    text="-Fixed the access; please check.",
)


def item(kind: str = "chat") -> OpenItem:
    entry = {
        "id": "2026-12-15T09:30#1",
        "batch": "2026-12-15T09:30:00+01:00",
        "kind": kind,
        "group": "Teams",
        "title": f"Question about {TICKET}",
        "refs": ["c:CHAT1", "p:MSG1", "m:MAIL1"],
        "facts": ["Can you look at it?"],
        "details": [],
    }
    return OpenItem(entry, 1)


def plan(*lines: PlanAction) -> Plan:
    return Plan(plan_id=PLAN_ID, about="A question", actions=list(lines))


def yes(*lines: PlanAction, plan_id: str = PLAN_ID) -> Press:
    return Press(
        item_id="2026-12-15T09:30#1",
        press_id="0" * 16,
        action=Action.YES,
        plan_id=plan_id,
        actions=list(lines),
    )


class Fake:
    """The fake m365 and snow commands and what they recorded."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.record = folder / "calls.jsonl"
        self.monkeypatch = monkeypatch
        monkeypatch.setenv("FAKE_CLI_RECORD", str(self.record))
        for name in ("FAKE_CLI_FAIL", "FAKE_CLI_SLEEP", "FAKE_CLI_NO_REF", "FAKE_CLI_CHECK"):
            monkeypatch.delenv(name, raising=False)

    def calls(self) -> list[dict]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def set(self, name: str, value: str = "1") -> None:
        self.monkeypatch.setenv(name, value)


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    return Fake(tmp_path, monkeypatch)


@pytest.fixture
def laptop(tmp_path: Path) -> Settings:
    for name in ("m365", "snow"):
        (tmp_path / name).symlink_to(HERE / "fake_cli.py")
    return Settings(
        snow_instance="snow.example.com",
        workdir=tmp_path,
        state_dir=tmp_path / "state",
        claude=tmp_path / "claude",
        copilot=tmp_path / "copilot",
        copilot_home=tmp_path / "copilot-home",
        m365=tmp_path / "m365",
        snow=tmp_path / "snow",
    )


def teams_sent(laptop: Settings) -> list[str]:
    if not laptop.db_path.exists():
        return []
    return sorted(LocalDB(laptop.db_path).teams_sent_texts())


def sent_log(laptop: Settings) -> list[dict]:
    if not laptop.db_path.exists():
        return []
    return LocalDB(laptop.db_path).sent_log_entries()


class Records(list):
    """Every outcome list run_plan recorded, in order."""

    def __call__(self, outcomes: list[LineOutcome]) -> None:
        self.append(list(outcomes))


def go(laptop: Settings, stored: Plan, press: Press, record=None) -> Report:
    return run_plan(laptop, item(), stored, press, record if record is not None else Records())


class TestKinds:
    def test_teams_reply_goes_on_stdin(self, laptop, fake):
        report = go(laptop, plan(TEAMS), yes(TEAMS))
        assert report.ok
        assert report.text == "Sent to Teams: c:CHAT1 (Person A)"
        [call] = fake.calls()
        assert call["program"] == "m365"
        assert call["argv"] == [
            *("teams", "write", "-", "--chat", "c:CHAT1", "--reply-to", "p:MSG1"),
            *("--format", "markdown", "--yes"),
        ]
        assert call["stdin"] == "Hello **A**"

    def test_new_teams_message_has_no_reply_to(self, laptop, fake):
        line = TEAMS.model_copy(update={"reply_to": ""})
        assert go(laptop, plan(line), yes(line)).ok
        assert "--reply-to" not in fake.calls()[0]["argv"]

    def test_mail_reply_reply_all_and_draft(self, laptop, fake):
        for kind, flags, done in (
            (ActionKind.MAIL_REPLY, ["--yes"], "Replied by mail: m:MAIL1 (Person B)"),
            (ActionKind.MAIL_REPLY_ALL, ["--all", "--yes"], "Replied to all by mail: m:MAIL1 (Person B)"),
            (ActionKind.MAIL_DRAFT, ["--draft"], "Saved a draft reply: m:MAIL1 (Person B)"),
        ):
            line = MAIL.model_copy(update={"kind": kind})
            assert go(laptop, plan(line), yes(line)) == Report(True, done)
            call = fake.calls()[-1]
            assert call["program"] == "m365"
            assert call["argv"] == [
                "mail",
                "reply",
                "m:MAIL1",
                "--body",
                "-",
                *flags[:-1],
                "--format",
                "markdown",
                flags[-1],
            ]
            assert call["stdin"] == "Thanks, done."

    def test_snow_drafts_then_sends_and_handles_modes(self, laptop, fake):
        report = go(laptop, plan(SNOW), yes(SNOW))
        assert report == Report(True, f"Posted to {TICKET}: comment and work note")
        draft, send = fake.calls()
        snow = ["--instance", "snow.example.com"]
        assert draft["program"] == send["program"] == "snow"
        assert draft["argv"] == [
            *snow,
            *("draft", TICKET, "note"),
            f"--comment={SNOW.text}",
            f"--work-note={SNOW.text}",
        ]
        assert send["argv"] == [*snow, "send", "s:ABC2345"]
        for comment, work_note, fields, where in (
            (True, False, ["--comment=x"], "comment"),
            (False, True, ["--work-note=x"], "work note"),
        ):
            line = SNOW.model_copy(update={"comment": comment, "work_note": work_note, "text": "x"})
            assert go(laptop, plan(line), yes(line)) == Report(True, f"Posted to {TICKET}: {where}")
            assert fake.calls()[-2]["argv"][-len(fields) :] == fields

    def test_snow_without_a_ref_sends_nothing(self, laptop, fake):
        fake.set("FAKE_CLI_NO_REF")
        report = go(laptop, plan(SNOW), yes(SNOW))
        assert not report.ok
        assert "no draft ref" in report.text
        assert [call["argv"][2] for call in fake.calls()] == ["draft"]

    def test_snow_check_line_reaches_the_page(self, laptop, fake):
        fake.set("FAKE_CLI_CHECK")
        report = go(laptop, plan(SNOW), yes(SNOW))
        assert report.ok
        assert report.text.endswith("Check: Additional comments not found as a new entry")

    def test_snow_send_failure(self, laptop, fake):
        fake.set("FAKE_CLI_FAIL", "send")
        report = go(laptop, plan(SNOW), yes(SNOW))
        assert not report.ok
        assert (
            report.text
            == f"Failed: comment and work note on {TICKET}: Error: the fake command was told to fail."
        )


class TestPress:
    def test_edited_text_is_sent_and_marked(self, laptop, fake):
        edited = TEAMS.model_copy(update={"text": "Hello A, changed"})
        assert go(laptop, plan(TEAMS, MAIL), yes(edited, MAIL)).ok
        assert [call["stdin"] for call in fake.calls()] == ["Hello A, changed", "Thanks, done."]
        assert [entry["edited"] for entry in sent_log(laptop)] == [True, False]

    def test_target_comes_from_the_stored_plan(self, laptop, fake):
        renamed = TEAMS.model_copy(update={"target": "Someone else"})
        assert go(laptop, plan(TEAMS), yes(renamed)) == Report(True, "Sent to Teams: c:CHAT1 (Person A)")

    def test_removed_lines_do_not_run(self, laptop, fake):
        report = go(laptop, plan(TEAMS, MAIL, SNOW), yes(SNOW))
        assert report.ok
        assert [call["program"] for call in fake.calls()] == ["snow", "snow"]
        assert report.text == f"Posted to {TICKET}: comment and work note"

    def test_bad_press_and_forbidden_destinations_run_nothing(self, laptop, fake):
        for pressed, reason in (
            ([TEAMS.model_copy(update={"reply_to": "p:MSG2"})], "Line 1 is not in the plan the laptop made"),
            (
                [MAIL, MAIL.model_copy(update={"kind": ActionKind.MAIL_REPLY_ALL})],
                "Line 2 is not in the plan",
            ),
            ([TEAMS, MAIL, TEAMS], "Line 3 appears twice"),
            ([MAIL.model_copy(update={"text": "  "})], "Line 1 has no text"),
            ([], "No line of the plan was pressed"),
        ):
            report = go(laptop, plan(TEAMS, MAIL), yes(*pressed))
            assert not report.ok and report.text.startswith(reason) and report.text.endswith("nothing ran.")
        for line in (
            TEAMS.model_copy(update={"ref": "c:OTHER"}),
            TEAMS.model_copy(update={"reply_to": "m:MAIL1"}),
            MAIL.model_copy(update={"ref": "m:OTHER"}),
            SNOW.model_copy(update={"ref": "INC0000002"}),
            SNOW.model_copy(update={"comment": False, "work_note": False}),
        ):
            assert go(laptop, plan(MAIL, line), yes(MAIL, line)) == Report(
                False, "Line 2 goes outside this item; nothing ran."
            )
        assert fake.calls() == [] and sent_log(laptop) == []

    def test_mail_needs_an_item_with_one_mail(self):
        single = item("mailbox")
        bundle = item("mailbox")
        bundle.entry["refs"] = ["m:MAIL1", "m:MAIL2"]
        assert destination_allowed(MAIL, single)
        assert not destination_allowed(MAIL, bundle)
        assert not destination_allowed(MAIL.model_copy(update={"ref": "m:MAIL2"}), bundle)

    def test_press_for_another_plan_runs_nothing(self, laptop, fake):
        report = go(laptop, plan(TEAMS), yes(TEAMS, plan_id="b" * 16))
        assert not report.ok
        assert "another version" in report.text
        assert fake.calls() == []

    def test_failure_in_the_middle_stops_the_rest(self, laptop, fake):
        fake.set("FAKE_CLI_FAIL", "m:MAIL1")
        report = go(laptop, plan(TEAMS, MAIL, SNOW), yes(TEAMS, MAIL, SNOW))
        assert not report.ok
        assert report.text.splitlines() == [
            "Sent to Teams: c:CHAT1 (Person A)",
            "Failed: mail reply to m:MAIL1 (Person B): Error: the fake command was told to fail.",
            f"Not run: comment and work note on {TICKET}",
        ]
        assert [call["program"] for call in fake.calls()] == ["m365", "m365"]
        assert [(entry["kind"], entry["ok"]) for entry in sent_log(laptop)] == [
            ("teams_send", True),
            ("mail_reply", False),
        ]

    def test_timeout_may_have_sent(self, laptop, fake, monkeypatch):
        monkeypatch.setattr(actions, "SEND_TIMEOUT", 0.5)
        fake.set("FAKE_CLI_SLEEP", "c:CHAT1")
        report = go(laptop, plan(TEAMS, MAIL), yes(TEAMS, MAIL))
        assert not report.ok
        assert report.text.splitlines() == [
            "Failed: Teams message to c:CHAT1 (Person A): m365 did not finish in 0 s; it may have been sent.",
            "Not run: mail reply to m:MAIL1 (Person B)",
        ]

    def test_missing_command(self, laptop, fake, tmp_path):
        missing = laptop.model_copy(update={"m365": tmp_path / "nowhere"})
        report = go(missing, plan(MAIL), yes(MAIL))
        assert not report.ok
        assert "nowhere could not start" in report.text


class TestAlert:
    INVESTIGATION = PlanAction(kind=ActionKind.ALERT_INVESTIGATION)

    def alert(self) -> OpenItem:
        found = item("alert")
        found.entry["refs"] = ["p:ALERT1", "p:ALERT2"]
        return found

    def test_only_an_alert_allows_the_investigation(self):
        assert destination_allowed(self.INVESTIGATION, self.alert())
        for kind in ("chat", "mail", "mailbox", "mention", "request"):
            assert not destination_allowed(self.INVESTIGATION, item(kind)), kind

    def test_an_alert_allows_nothing_else(self):
        found = self.alert()
        found.entry["refs"].append("c:CHAT1")
        for line in (
            self.INVESTIGATION.model_copy(update={"ref": "c:CHAT1"}),
            self.INVESTIGATION.model_copy(update={"reply_to": "p:ALERT1"}),
            PlanAction(kind=ActionKind.TEAMS_SEND, ref="c:CHAT1", text="Hi"),
            SNOW,
        ):
            assert not destination_allowed(line, found)

    def test_the_investigation_needs_no_text_and_keeps_its_own(self):
        typed = self.INVESTIGATION.model_copy(update={"text": "typed in the page"})
        [line] = pressed_lines(self.alert(), plan(self.INVESTIGATION), yes(typed))
        assert (line.index, line.action) == (0, self.INVESTIGATION)

    def test_a_plan_run_never_runs_it(self, laptop, fake):
        records = Records()
        stored = plan(self.INVESTIGATION)
        report = run_plan(laptop, self.alert(), stored, yes(self.INVESTIGATION), records)
        assert report == Report(False, f"Failed: alert investigation: {actions.NOT_A_SEND}")
        assert records[-1] == [LineOutcome.FAILED]
        assert fake.calls() == []


class TestLog:
    def test_every_line_that_ran_is_logged(self, laptop, fake):
        edited = MAIL.model_copy(update={"text": "Thanks, all done ✓ ü"})
        assert go(laptop, plan(TEAMS, MAIL), yes(TEAMS, edited)).ok
        first, second = sent_log(laptop)
        assert set(first) == {"time", "item", "kind", "ref", "target", "edited", "ok", "outcome", "text"}
        assert first | {"time": ""} == {
            "time": "",
            "item": "2026-12-15T09:30#1",
            "kind": "teams_send",
            "ref": "c:CHAT1",
            "target": "Person A",
            "edited": False,
            "ok": True,
            "outcome": "done",
            "text": "Hello **A**",
        }
        assert (second["text"], second["edited"]) == ("Thanks, all done ✓ ü", True)
        assert laptop.db_path.stat().st_mode & 0o777 == 0o600

    def test_unwritable_log_stops_the_rest(self, laptop, fake, monkeypatch):
        def broken(*args, **kwargs):
            raise OSError(13, "Permission denied")

        monkeypatch.setattr(actions, "log_line", broken)
        report = go(laptop, plan(TEAMS, MAIL), yes(TEAMS, MAIL))
        assert not report.ok
        assert report.text.splitlines() == [
            "Sent to Teams: c:CHAT1 (Person A)",
            "The laptop could not record it (Permission denied); check sent log and the destination.",
            "Not run: mail reply to m:MAIL1 (Person B)",
        ]
        assert len(fake.calls()) == 1

    def test_log_grows(self, laptop, fake):
        go(laptop, plan(TEAMS), yes(TEAMS))
        go(laptop, plan(TEAMS), yes(TEAMS))
        assert len(sent_log(laptop)) == 2


class TestRecord:
    def test_outcomes_are_recorded_before_and_after_each_line(self, laptop, fake):
        records = Records()
        assert go(laptop, plan(TEAMS, MAIL, SNOW), yes(TEAMS, SNOW), records).ok
        done, unsure, not_run, removed = (
            LineOutcome.DONE,
            LineOutcome.UNSURE,
            LineOutcome.NOT_RUN,
            LineOutcome.REMOVED,
        )
        assert records == [
            [not_run, removed, not_run],
            [unsure, removed, not_run],
            [done, removed, not_run],
            [done, removed, unsure],
            [done, removed, done],
        ]

    def test_the_plan_is_recorded_before_anything_is_sent(self, laptop, fake):
        sent_by_then: list[int] = []
        assert go(
            laptop,
            plan(TEAMS, MAIL),
            yes(TEAMS, MAIL),
            lambda outcomes: sent_by_then.append(len(fake.calls())),
        ).ok
        assert sent_by_then == [0, 0, 1, 1, 2]

    def test_a_bad_press_records_nothing(self, laptop, fake):
        records = Records()
        assert not go(laptop, plan(TEAMS), yes(MAIL), records).ok
        assert records == []

    def test_nothing_runs_when_the_first_record_fails(self, laptop, fake):
        def broken(outcomes):
            raise OSError(28, "No space left on device")

        report = go(laptop, plan(TEAMS), yes(TEAMS), broken)
        assert report == Report(
            False,
            "The laptop could not record the Yes, so nothing ran: No space left on device",
        )
        assert fake.calls() == []

    def test_a_timeout_is_recorded_as_unsure(self, laptop, fake, monkeypatch):
        monkeypatch.setattr(actions, "SEND_TIMEOUT", 0.5)
        fake.set("FAKE_CLI_SLEEP", "c:CHAT1")
        records = Records()
        assert not go(laptop, plan(TEAMS, MAIL), yes(TEAMS, MAIL), records).ok
        assert records[-1] == [LineOutcome.UNSURE, LineOutcome.NOT_RUN]
        assert sent_log(laptop)[0]["outcome"] == "unsure"

    def test_a_failure_is_recorded_as_failed(self, laptop, fake):
        fake.set("FAKE_CLI_FAIL", "m:MAIL1")
        records = Records()
        assert not go(laptop, plan(TEAMS, MAIL, SNOW), yes(TEAMS, MAIL, SNOW), records).ok
        assert records[-1] == [LineOutcome.DONE, LineOutcome.FAILED, LineOutcome.NOT_RUN]

    def test_an_unexpected_error_after_a_sent_line_counts_as_unsure(self, laptop, fake, monkeypatch):
        send = actions._send

        def broken(settings, line, *, plain):
            if line.kind is ActionKind.MAIL_REPLY:
                raise RuntimeError
            return send(settings, line, plain=plain)

        monkeypatch.setattr(actions, "_send", broken)
        records = Records()
        report = go(laptop, plan(TEAMS, MAIL), yes(TEAMS, MAIL), records)
        assert not report.ok
        assert report.text.splitlines() == [
            "Sent to Teams: c:CHAT1 (Person A)",
            "Failed: mail reply to m:MAIL1 (Person B): "
            "The laptop failed to run it: RuntimeError; it may have been sent.",
        ]
        assert records[-1] == [LineOutcome.DONE, LineOutcome.UNSURE]
        assert [entry["ok"] for entry in sent_log(laptop)] == [True, False]

    def test_the_target_is_only_a_label_next_to_the_ref(self, laptop, fake):
        line = TEAMS.model_copy(update={"target": "c:CHAT1"})
        assert go(laptop, plan(line), yes(line)) == Report(True, "Sent to Teams: c:CHAT1")


def request() -> OpenItem:
    entry = {
        "id": "2026-12-15T09:30#2",
        "batch": "2026-12-15T09:30:00+01:00",
        "kind": "request",
        "group": "Requests",
        "title": "@ai in Team: fix the tests",
        "refs": ["c:CHAT1", "p:MSG1"],
        "facts": ['request (own message, 09:25): "@ai fix the tests"'],
        "details": [],
    }
    return OpenItem(entry, 2)


class TestRequest:
    def test_reply_only_in_the_requests_own_thread(self):
        assert destination_allowed(TEAMS, request())
        for line in (
            TEAMS.model_copy(update={"reply_to": ""}),
            TEAMS.model_copy(update={"reply_to": "p:OTHER"}),
            TEAMS.model_copy(update={"ref": "c:OTHER"}),
            TEAMS.model_copy(update={"ref": "p:MSG1", "reply_to": "c:CHAT1"}),
            MAIL,
            SNOW,
        ):
            assert not destination_allowed(line, request()), line

    def test_acknowledgement_replies_in_the_thread_and_is_logged(self, laptop, fake):
        assert acknowledge(laptop, request(), "c:CHAT1", "p:MSG1") is LineOutcome.DONE
        [call] = fake.calls()
        assert call["argv"] == [
            *("teams", "write", "-", "--chat", "c:CHAT1", "--reply-to", "p:MSG1"),
            *("--format", "text", "--yes"),
        ]
        assert call["stdin"] == ACKNOWLEDGEMENT
        [logged] = sent_log(laptop)
        assert (logged["ref"], logged["text"], logged["outcome"]) == ("c:CHAT1", ACKNOWLEDGEMENT, "done")

    def test_an_ai_mention_in_the_profiles_acknowledgement_is_defused(self, laptop, fake, example_profile):
        example_profile.write_text(
            example_profile.read_text().replace('acknowledgement = ""', 'acknowledgement = "On it @ai"')
        )
        get_profile.cache_clear()
        acknowledge(laptop, request(), "c:CHAT1", "p:MSG1")
        [call] = fake.calls()
        assert call["stdin"] == "On it @ ai"

    def test_failed_acknowledgement_is_logged_as_failed(self, laptop, fake):
        fake.set("FAKE_CLI_FAIL", "c:CHAT1")
        assert acknowledge(laptop, request(), "c:CHAT1", "p:MSG1") is LineOutcome.FAILED
        assert sent_log(laptop)[0]["outcome"] == "failed"


def test_the_acknowledgement_has_no_ai_mention():
    assert get_profile().acknowledgement == ACKNOWLEDGEMENT
    assert not AI_MENTION.search(ACKNOWLEDGEMENT)


def test_ai_mentions_are_defused():
    for text, defused in (
        ("@ai do it", "@ ai do it"),
        ("ask @AI.", "ask @ AI."),
        ("(@ai)", "(@ ai)"),
        ("see https://x.dev/@ai.dev", "see https://x.dev/@ ai.dev"),
        ("@@ai and @ai-bot", "@@ ai and @ ai-bot"),
        ("mail a@ai.example or @aim", "mail a@ai.example or @aim"),
    ):
        assert defuse_ai(text) == defused, text


MARKDOWN_MARKS = re.compile(r"[*_`~]")
"""Marks that Markdown turns into formatting, so a reader of the rendered post does not see them."""

HIDDEN_AI_FORMS = [
    "done &#64;ai fix it",
    "done @&#97;i fix it",
    "done &amp;#64;ai fix it",
    "done &#xFF20;ai fix it",
    "done \uff20ai fix it",
    "done @\u200bai fix it",
    "done @\u2060ai fix it",
    "done @\u00adai fix it",
    "done @\ufeffai fix it",
    "done @\x08ai fix it",
    "done @\x7fai fix it",
    "done @\x0bai fix it",
    "done @\x0cai fix it",
    "done @\x1cai fix it",
    "done @\x1fai fix it",
    "done @a\x1fi fix it",
    "done @\x85ai fix it",
    "done @\u202eai fix it",
    "done @AI fix it",
    "done @*ai* fix it",
    "done @_ai_ fix it",
    "done `@`ai fix it",
    "done **@**ai fix it",
    "done @~~ai~~ fix it",
]
"""Ways to write "@ai" that a reader may decode to "@ai": entities, full-width forms and invisible or control
characters, which m365 removes when it reads a message."""


def test_hidden_ai_mentions_are_defused_after_decoding():
    for text in HIDDEN_AI_FORMS:
        defused = defuse_ai(text)
        assert not AI_MENTION.search(canonical(defused)), text
        assert "@ai" not in MARKDOWN_MARKS.sub("", normalized(defused)), text
        assert "@ ai fix it" in MARKDOWN_MARKS.sub("", normalized(defused)), text


HIDING_CHARACTERS = [
    chr(code)
    for code in range(sys.maxunicode + 1)
    if chr(code) not in "\t\n\r" and unicodedata.category(chr(code)) in {"Cc", "Cf"}
]


def test_no_control_or_format_character_hides_ai():
    for character in HIDING_CHARACTERS:
        for text in (f"done @{character}ai fix", f"done @a{character}i fix"):
            assert normalized(defuse_ai(text)) == "done @ ai fix", f"U+{ord(character):04X}"


def test_normalized_text():
    cases = [
        ("Done:  Fixed\n\tthe  TESTS", "done: fixed the tests"),
        ("a\x0bb\x1fc\x85d", "abcd"),
        ("a &amp;amp; b", "a & b"),
        ("x\u200b\u2060y", "xy"),
        ("\uff21\uff22", "ab"),
    ]
    for text, expected in cases:
        assert normalized(text) == expected


class TestTeamsRecord:
    def test_every_teams_post_is_recorded_normalized_and_defused(self, laptop, fake):
        line = TEAMS.model_copy(update={"text": "Hello **A**, ask &#64;ai later"})
        assert go(laptop, plan(line), yes(line)).ok
        [call] = fake.calls()
        assert call["stdin"] == "Hello **A**, ask @ ai later"
        assert call["argv"][call["argv"].index("--format") + 1] == "text"
        assert teams_sent(laptop) == ["hello **a**, ask @ ai later"]

    def test_a_post_without_an_at_stays_markdown_and_unchanged(self, laptop, fake):
        line = TEAMS.model_copy(update={"text": "Hello **A** &amp; team \N{WAVING HAND SIGN}\ufe0f"})
        assert go(laptop, plan(line), yes(line)).ok
        [call] = fake.calls()
        assert call["stdin"] == line.text
        assert call["argv"][call["argv"].index("--format") + 1] == "markdown"

    def test_a_post_with_an_at_goes_out_as_plain_text(self, laptop, fake):
        for text in ("mail me at a@example.com", "ask @**a**i", "ask &#64;a*i*", "\uff20team"):
            line = TEAMS.model_copy(update={"text": text})
            assert go(laptop, plan(line), yes(line)).ok
            call = fake.calls()[-1]
            assert call["argv"][call["argv"].index("--format") + 1] == "text", text

    def test_the_record_is_written_before_the_post(self, laptop, fake):
        fake.set("FAKE_CLI_FAIL", "c:CHAT1")
        assert not go(laptop, plan(TEAMS), yes(TEAMS)).ok
        assert teams_sent(laptop) == ["hello **a**"]

    def test_a_post_that_cannot_be_recorded_is_not_sent(self, laptop, fake, monkeypatch):
        def broken(*args, **kwargs):
            raise OSError(13, "Permission denied")

        monkeypatch.setattr(actions, "record_teams_post", broken)
        records = Records()
        report = go(laptop, plan(TEAMS, MAIL), yes(TEAMS, MAIL), records)
        assert not report.ok
        assert "so it was not sent" in report.text
        assert fake.calls() == []
        assert records[-1] == [LineOutcome.FAILED, LineOutcome.NOT_RUN]

    def test_an_edit_that_only_defuses_is_not_an_edit(self, laptop, fake):
        line = TEAMS.model_copy(update={"text": "ask @ai"})
        assert go(laptop, plan(line), yes(line)).ok
        assert sent_log(laptop)[0]["edited"] is False

    def test_a_request_reply_goes_out_as_plain_text(self, laptop, fake):
        line = TEAMS.model_copy(update={"text": "Done, see **PR 12**; ask @\u200bai next"})
        stored = plan(line)
        report = run_plan(laptop, request(), stored, yes(line), Records())
        assert report.ok
        [call] = fake.calls()
        assert call["argv"][call["argv"].index("--format") + 1] == "text"
        assert call["stdin"] == "Done, see **PR 12**; ask @ ai next"
        assert teams_sent(laptop) == ["done, see **pr 12**; ask @ ai next"]

    def test_the_acknowledgement_is_recorded(self, laptop, fake):
        acknowledge(laptop, request(), "c:CHAT1", "p:MSG1")
        assert teams_sent(laptop) == [normalized(ACKNOWLEDGEMENT)]
