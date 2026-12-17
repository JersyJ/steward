from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, Field, StringConstraints, TypeAdapter

ITEM_ID = r"[0-9T:-]{16}#[0-9]{1,4}"
"""The pattern of a Steward Watch item id, without anchors."""

ItemId = Annotated[str, StringConstraints(pattern=rf"^{ITEM_ID}$")]
"""A Steward Watch item id: the batch minute and the day number, for example 2026-12-15T09:30#7."""

PressId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
"""Identifies one press, so a result reported twice cannot settle a later press of the same action."""

WorkerId = Annotated[str, StringConstraints(pattern=r"^([0-9a-f]{32})?$")]
"""One run of the worker, random at each start; empty from a worker that sends none."""

PlanId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
"""One version of an item's plan; Yes names it, so a press always runs the plan the operator saw."""

TEXT_LIMIT = 20_000
"""Characters kept of a long text field: a fact, a plan text or a result."""

SHORT_LIMIT = 500
"""Characters kept of a title, group, kind or command."""

FACT_LIMIT = 50
"""Facts kept per item."""

REF_LIMIT = 20
"""Refs kept per item."""

PLAN_ACTION_LIMIT = 6
"""Actions kept per plan."""

NOTICE_LIMIT = 20
"""Steward Watch notices kept; the newest come first."""


def _cut(limit: int) -> AfterValidator:
    """A validator that shortens text to `limit` characters instead of rejecting it."""
    return AfterValidator(lambda text: text[:limit])


Text = Annotated[str, _cut(TEXT_LIMIT)]
"""Long text from the worker, cut to TEXT_LIMIT characters: one long mail must not stop every sync."""

Short = Annotated[str, _cut(SHORT_LIMIT)]
"""A title, group, kind or command, cut to SHORT_LIMIT characters."""

Facts = Annotated[list[Text], AfterValidator(lambda facts: facts[:FACT_LIMIT])]
"""An item's facts, at most FACT_LIMIT of them."""

Refs = Annotated[list[Short], AfterValidator(lambda refs: refs[:REF_LIMIT])]
"""An item's refs, at most REF_LIMIT of them."""


class Action(StrEnum):
    """What a button asks the laptop to do with an item."""

    INVESTIGATE = "investigate"
    IGNORE = "ignore"
    SNOOZE = "snooze"
    YES = "yes"
    INSTRUCT = "instruct"


SNOOZE_SPANS = {"30m": "30 min", "2h": "2 h", "1d": "1 day", "tomorrow": "Next workday 08:00"}
"""The snooze spans Steward Watch accepts, in menu order, with their menu labels."""

INVESTIGATED_KINDS = frozenset({"mailbox", "mail", "mention", "chat"})
"""Item kinds whose context a read-only run can gather from mail, Teams and ServiceNow, so they get
Investigate and notes to the steward. Reviews need gh commands, which runs do not have yet."""

ALERT_KIND = "alert"
"""A batch of posts from an alert channel. Its fixed plan has one line: Yes runs the alert investigation, a
Claude Code work run that changes nothing. A note to the steward runs it again with the note as guidance."""

NOTED_KINDS = INVESTIGATED_KINDS | {ALERT_KIND}
"""Item kinds accepting notes to the steward: revises the plan, or reruns alert investigation."""

REQUEST_KIND = "request"
"""The owner's own "@ai" message in a Teams chat Steward Watch watches: a work run does what it asks and plans
the reply. It gets no Investigate and no note to the steward."""

PLANNED_KINDS = INVESTIGATED_KINDS | {REQUEST_KIND, ALERT_KIND}
"""Item kinds the laptop makes a plan for: the planner, for a request its work run, and for an alert its fixed
plan."""


FAILED_LINE = "Failed: "
"""How a Yes report starts the line that failed, so the list badge can name it."""


class PressState(StrEnum):
    """Where a button press is.

    QUEUED -> RUNNING -> DONE or FAILED. The app queues a press when the button is used, and hands it to
    the worker on its next sync, which moves it to RUNNING. The worker reports DONE or FAILED. A press the
    worker never received (the answer was lost, for example because the laptop slept during a held sync)
    goes back to QUEUED on that worker run's next full sync, which lists the presses it is running. A press
    fails on its own when it has waited longer than the press lifetime since it was pressed, or runs longer
    than the run lifetime, because the laptop was away or lost it. An item has at most one press; a new
    press is accepted only when there is none or the last one ended. A press that ran is never retried on
    its own.
    """

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


ENDED = frozenset({PressState.DONE, PressState.FAILED})


class ActionKind(StrEnum):
    """What one line of a plan does when Yes runs it. Every destination is one of the item's own."""

    TEAMS_SEND = "teams_send"
    MAIL_REPLY = "mail_reply"
    MAIL_REPLY_ALL = "mail_reply_all"
    MAIL_DRAFT = "mail_draft"
    SNOW_POST = "snow_post"
    ALERT_INVESTIGATION = "alert_investigation"


TEXT_KINDS = frozenset(ActionKind) - {ActionKind.ALERT_INVESTIGATION}
"""Kinds whose line sends a text, which the operator can edit. The alert investigation sends nothing."""

MARKDOWN_KINDS = frozenset(
    {ActionKind.TEAMS_SEND, ActionKind.MAIL_REPLY, ActionKind.MAIL_REPLY_ALL, ActionKind.MAIL_DRAFT}
)
"""Kinds whose destination formats Markdown (Teams and Outlook); a ServiceNow journal shows plain text."""


class PlanAction(BaseModel):
    """One line of the steward's plan: what Yes does, where, and the exact text.

    Attributes:
        kind: What the line does.
        ref: The destination, always one of the item's own: its chat (c:...), its mail (m:...), or a ticket
            number the item names (INC..., RITM...). Empty for alert_investigation.
        reply_to: For teams_send, the message (p:...) the text answers; empty for a new message in the chat.
        target: Who or what the steward says the line reaches (e.g. a person's name). The model writes it,
            so the page shows it only as a label next to the ref.
        comment: For snow_post, whether the text goes into the comment the caller sees.
        work_note: For snow_post, whether the text goes into the internal work note.
        text: The exact text Yes sends; empty for alert_investigation.
        edited: True when the operator changed the text in the inbox.
    """

    kind: ActionKind
    ref: Short = ""
    reply_to: Short = ""
    target: Short = ""
    comment: bool = False
    work_note: bool = False
    text: Text = ""
    edited: bool = False

    @property
    def label(self) -> str:
        """The steward's target when it adds something to the ref; "" otherwise."""
        target = self.target.strip()
        return target if target != self.ref else ""

    @property
    def named(self) -> str:
        """Where the line really goes, for a report: the ref, with the steward's target as a label."""
        return f"{self.ref} ({self.label})" if self.label else self.ref

    @property
    def journal(self) -> str:
        """For snow_post, where the text goes: "comment", "work note", "comment and work note" or ""."""
        parts = [part for part, used in (("comment", self.comment), ("work note", self.work_note)) if used]
        return " and ".join(parts)

    def same_destination(self, other: PlanAction) -> bool:
        """Whether two lines do the same thing in the same place; only their text may differ."""
        return (self.kind, self.ref, self.reply_to, self.comment, self.work_note) == (
            other.kind,
            other.ref,
            other.reply_to,
            other.comment,
            other.work_note,
        )


class LineOutcome(StrEnum):
    """What happened to one line of a plan once Yes started on it, as the laptop recorded it."""

    DONE = "done"
    FAILED = "failed"
    UNSURE = "unsure"
    NOT_RUN = "not_run"
    REMOVED = "removed"

    @property
    def label(self) -> str:
        """How the page names the outcome."""
        return OUTCOME_LABELS[self]


OUTCOME_LABELS = {
    LineOutcome.DONE: "Done",
    LineOutcome.FAILED: "Failed",
    LineOutcome.UNSURE: "May have gone out, check sent log",
    LineOutcome.NOT_RUN: "Not run",
    LineOutcome.REMOVED: "Removed, not run",
}


PlanActions = Annotated[list[PlanAction], AfterValidator(lambda actions: actions[:PLAN_ACTION_LIMIT])]
"""A plan's actions, at most PLAN_ACTION_LIMIT of them."""

Outcomes = Annotated[list[LineOutcome], AfterValidator(lambda lines: lines[:PLAN_ACTION_LIMIT])]
"""The outcome of each line of a plan, by index, at most PLAN_ACTION_LIMIT of them."""


class Plan(BaseModel):
    """The steward's plan for an item, made on the laptop.

    Attributes:
        plan_id: This version of the plan.
        about: What the item is about, in a sentence or two: the summary the page shows first.
        note: What the steward found or thinks, kept apart from the summary.
        actions: What Yes does, in order.
        revised_from: The operator's note this plan was revised from; empty for a first plan.
        previous: The actions of the plan before the revision.
        outcomes: What happened to each line, by index, once Yes started on this plan; empty before. The
            laptop fills it from its own record, and a plan with outcomes never runs again.
    """

    plan_id: PlanId
    about: Text = ""
    note: Text = ""
    actions: PlanActions = []
    revised_from: Text = ""
    outcomes: Outcomes = []

    @property
    def investigates_alert(self) -> bool:
        """Whether Yes runs the alert investigation: the fixed plan of an alert."""
        return any(action.kind is ActionKind.ALERT_INVESTIGATION for action in self.actions)


class NoticeKind(StrEnum):
    """What a Steward Watch notice is."""

    MORNING = "morning"
    EVENING = "evening"
    PROBLEM = "problem"
    RECOVERED = "recovered"

    @property
    def label(self) -> str:
        """How the page names the kind."""
        return NOTICE_LABELS[self]


NOTICE_LABELS = {
    NoticeKind.MORNING: "Morning",
    NoticeKind.EVENING: "Evening",
    NoticeKind.PROBLEM: "Problem",
    NoticeKind.RECOVERED: "Recovered",
}


NoticeId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
"""One notice; the page dismisses it by this id."""


class NoticeIn(BaseModel):
    """A summary or problem line Steward Watch wrote, as the worker sends it.

    Attributes:
        id: The notice, as Steward Watch named it.
        kind: Morning or evening summary, a problem, or a source that works again.
        text: Its lines. Titles in a summary come from other people, so the page shows it as plain text.
        received: When Steward Watch wrote it, as the list shows times, for example "08:01" or "Mon 18:00".
    """

    id: NoticeId
    kind: NoticeKind
    text: Text
    received: Short = ""


Notices = Annotated[list[NoticeIn], AfterValidator(lambda notices: notices[:NOTICE_LIMIT])]
"""Steward Watch's notices, newest first, at most NOTICE_LIMIT of them."""


class ItemIn(BaseModel):
    """One open Steward Watch item, as the worker sends it.

    Attributes:
        number: The item's number of the day, as the phone message shows it.
        facts: Details with other people's text; shown as quoted source, never trusted as instructions.
        refs: The refs Steward Watch keeps for the item (mail, chat, ticket, URL).
        received: When the item came in, as the list shows it, for example "12:26" or "Mon 15:19".
        continue_command: The terminal command that opens a session for this item.
        plan: The steward's plan, made on the laptop; None until it is made.
        working: True while a work run for the item's @ai request runs on the laptop.
        work_result: The final summary of that work run, or why it failed or waits.
    """

    id: ItemId
    number: int = Field(ge=1)
    group: Short
    kind: Short
    title: Short
    facts: Facts = []
    refs: Refs = []
    received: Short = ""
    continue_command: Short = ""
    plan: Plan | None = None
    working: bool = False
    work_result: Text = ""


class Result(BaseModel):
    """The worker's report on a press it ran.

    Attributes:
        outcomes: For yes, the laptop's record of each line of the pressed plan, by index; empty when the
            laptop never started on the plan. Not empty means the plan never runs again.
    """

    item_id: ItemId
    press_id: PressId
    ok: bool
    text: Text = ""
    outcomes: Outcomes = []


class Press(BaseModel):
    """A button press dispatched from the inbox to a steward over WebSocket.

    Attributes:
        span: How long a snooze lasts; None for the daemon's default. Checked against SNOOZE_SPANS on laptop.
        plan_id: For yes, the plan version the operator saw; the laptop refuses a press for another one.
        actions: For yes, the lines to run: the plan's lines minus removed ones, with edited text.
        note: For instruct, the operator's own words to the steward.
    """

    item_id: ItemId
    press_id: PressId
    action: Action
    span: Short | None = None
    plan_id: Short | None = None
    actions: PlanActions | None = None
    note: Text | None = None


# --- WebSocket wire protocol (laptop <-> inbox) ---


class HelloFrame(BaseModel):
    """Sent once on every WebSocket connect/reconnect: full snapshot + in-flight presses + outbox results."""

    type: Literal["hello"] = "hello"
    worker_id: WorkerId = ""
    items: list[ItemIn] = []
    notices: Notices = []
    results: list[Result] = []
    holding: list[PressId] = []
    checked: AwareDatetime | None = None


class ItemsSyncFrame(BaseModel):
    """Sent when Steward Watch finishes or an item is answered: replaces this steward's open items."""

    type: Literal["items.sync"] = "items.sync"
    items: list[ItemIn]
    notices: Notices | None = None
    checked: AwareDatetime | None = None


class ItemUpsertFrame(BaseModel):
    """Sent when a single item changes (plan ready, work started/finished) without resending all items."""

    type: Literal["item.upsert"] = "item.upsert"
    item: ItemIn


class NoticesSyncFrame(BaseModel):
    """Sent when upkeep or Steward Watch notices change independently of items."""

    type: Literal["notices.sync"] = "notices.sync"
    notices: Notices


class PressResultFrame(BaseModel):
    """Sent the instant a press finishes on the laptop."""

    type: Literal["press.result"] = "press.result"
    result: Result


class PressDispatchFrame(BaseModel):
    """Sent by the inbox the instant a user presses a button (or after `hello` for queued presses)."""

    type: Literal["press.dispatch"] = "press.dispatch"
    press: Press


class AckFrame(BaseModel):
    """Sent by the inbox once press results are persisted so the laptop can drop them from its outbox."""

    type: Literal["ack"] = "ack"
    press_ids: list[PressId]


ClientFrame = Annotated[
    HelloFrame | ItemsSyncFrame | ItemUpsertFrame | NoticesSyncFrame | PressResultFrame,
    Field(discriminator="type"),
]
CLIENT_FRAME: TypeAdapter[
    HelloFrame | ItemsSyncFrame | ItemUpsertFrame | NoticesSyncFrame | PressResultFrame
] = TypeAdapter(ClientFrame)

ServerFrame = Annotated[PressDispatchFrame | AckFrame, Field(discriminator="type")]
SERVER_FRAME: TypeAdapter[PressDispatchFrame | AckFrame] = TypeAdapter(ServerFrame)


def actions_for(kind: str) -> tuple[Action, ...]:
    """The buttons an item of this kind gets; the same rule guards the press handler.

    Yes also needs a plan with at least one action, which the store checks against the item. An alert gets
    no Investigate, because its Yes is the investigation.
    """
    investigate = (Action.INVESTIGATE,) if kind in INVESTIGATED_KINDS else ()
    instruct = (Action.INSTRUCT,) if kind in NOTED_KINDS else ()
    return (Action.YES, *investigate, *instruct, Action.SNOOZE, Action.IGNORE)


PUSH_ENDPOINT_LIMIT = 2000
"""Characters of a push endpoint; real ones are a few hundred."""

PushEndpoint = Annotated[
    str, StringConstraints(pattern=r"^https://[^\s/]+/\S*$", max_length=PUSH_ENDPOINT_LIMIT)
]
"""The push service address of one browser's subscription."""

PushKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{16,128}={0,2}$")]
"""A subscription key in base64url, as the browser sends it."""


class PushKeys(BaseModel):
    """The keys that encrypt a push message for one browser.

    Attributes:
        p256dh: The browser's P-256 public key.
        auth: The shared authentication secret.
    """

    p256dh: PushKey
    auth: PushKey


class PushSubscription(BaseModel):
    """One browser's web push subscription, in the shape of the browser's `PushSubscription.toJSON()`."""

    endpoint: PushEndpoint
    keys: PushKeys


class PushOff(BaseModel):
    """The subscription a browser turns off, named by its endpoint."""

    endpoint: PushEndpoint
