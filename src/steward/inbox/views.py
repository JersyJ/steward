import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum

from steward.inbox.models import (
    ALERT_KIND,
    ENDED,
    FAILED_LINE,
    PLANNED_KINDS,
    REQUEST_KIND,
    Action,
    ActionKind,
    ItemIn,
    LineOutcome,
    NoticeKind,
    Plan,
    PlanAction,
    PressState,
    actions_for,
)

BADGE_LIMIT = 80
"""Characters of a failure shown in the list badge; the item view shows all of it."""

VERSION_CHARS = 16
"""Hex characters of an item view's version."""

ALREADY_RAN = "Yes already ran this plan. To do more, send the steward a note for a new plan."
INVESTIGATED = (
    "The alert investigation ran; its report is in the Investigation tab. "
    "To look again, send the steward a note."
)
RAN = "Ran"
"""The Yes label of an alert whose investigation ran."""


class Group(StrEnum):
    """Where the list shows an item."""

    NEEDS = "needs"
    RUNNING = "running"
    DONE = "done"


SETTLED = frozenset({Action.IGNORE, Action.SNOOZE, Action.YES})
"""Actions that settle an item once done (Yes on an alert does not settle)."""


@dataclass(frozen=True)
class KindLook:
    """How the page names a kind of plan line: its icon, verb, system and the Yes label of a lone line."""

    icon: str
    verb: str
    system: str
    yes: str


LOOKS = {
    ActionKind.TEAMS_SEND: KindLook("teams", "Send", "Teams", "Yes, send to Teams"),
    ActionKind.MAIL_REPLY: KindLook("mail", "Reply", "Mail", "Yes, reply"),
    ActionKind.MAIL_REPLY_ALL: KindLook("mail", "Reply all", "Mail", "Yes, reply all"),
    ActionKind.MAIL_DRAFT: KindLook("mail", "Save draft", "Outlook", "Yes, save draft"),
    ActionKind.SNOW_POST: KindLook("ticket", "Post", "SNOW", "Yes, post to ticket"),
    ActionKind.ALERT_INVESTIGATION: KindLook("run", "Investigate", "Laptop", "Run investigation"),
}


@dataclass(frozen=True)
class LineLook:
    """How the page names one line of a plan."""

    icon: str
    verb: str
    system: str
    target: str
    label: str
    detail: str
    yes: str


def line_look(action: PlanAction) -> LineLook:
    """How the page names a line: icon, verb, system, ref, the steward's label, detail and its Yes label."""
    look = LOOKS[action.kind]
    detail = ""
    if action.kind is ActionKind.SNOW_POST and action.journal:
        detail = f"as {action.journal}"
    elif action.kind is ActionKind.TEAMS_SEND and action.reply_to:
        detail = "as a reply in the thread"
    elif action.kind is ActionKind.MAIL_DRAFT:
        detail = "not sent"
    elif action.kind is ActionKind.ALERT_INVESTIGATION:
        detail = "read-only run with the alert-investigation skill; sends nothing"
    return LineLook(look.icon, look.verb, look.system, action.ref, action.label, detail, look.yes)


def yes_label(actions: list[PlanAction]) -> str:
    """What the Yes button says for these lines: the line's own label, or how many it does."""
    if len(actions) == 1:
        return line_look(actions[0]).yes
    return f"Yes, do all {len(actions)}" if actions else "Yes"


@dataclass(frozen=True)
class KeptLine:
    """A plan line the operator kept for Yes: its index in the plan and its text as the page has it."""

    index: int
    text: str


@dataclass(frozen=True)
class Panel:
    """A detail panel of the item view that has content."""

    key: str
    heading: str
    count: int = 0


@dataclass(frozen=True)
class ItemView:
    """An item as the page shows it, scoped to one steward, with its latest press."""

    item: ItemIn
    press_action: Action | None
    press_state: PressState | None
    result: str
    steward_id: str = ""
    steward_slug: str = ""
    steward_label: str = ""
    press_id: str = ""
    press_plan_id: str = ""
    press_note: str = ""
    ran_plan_id: str = ""

    @property
    def key(self) -> str:
        """Composite UI key unique across a user's stewards (`<slug>/<item_id>`)."""
        return f"{self.steward_slug}/{self.item.id}" if self.steward_slug else self.item.id

    @property
    def version(self) -> str:
        """Short hash of everything the item view shows, so the page can tell its copy is stale."""
        shown = [
            self.steward_id,
            self.item.model_dump(mode="json"),
            self.press_action,
            self.press_state,
            self.result,
            self.press_id,
            self.press_plan_id,
            self.press_note,
            self.ran_plan_id,
        ]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:VERSION_CHARS]

    @property
    def actions(self) -> tuple[Action, ...]:
        """The buttons it gets."""
        return actions_for(self.item.kind)

    @property
    def plan(self) -> Plan | None:
        """The steward's plan for the item, or None."""
        return self.item.plan

    @property
    def plan_coming(self) -> bool:
        """True when the laptop plans this kind of item, so a missing plan is still being made."""
        return self.item.kind in PLANNED_KINDS

    @property
    def request(self) -> bool:
        """True for the owner's own @ai request, whose first message is his own text."""
        return self.item.kind == REQUEST_KIND

    @property
    def alert(self) -> bool:
        """True for a batch of alert posts, whose Yes runs the alert investigation."""
        return self.item.kind == ALERT_KIND

    @property
    def revising(self) -> bool:
        """True from a note to the steward until its revised plan arrives; never on an alert."""
        if self.press_action is not Action.INSTRUCT or self.alert:
            return False
        current = self.plan.plan_id if self.plan else ""
        return self.busy or (self.press_state is PressState.DONE and current == self.press_plan_id)

    @property
    def waiting(self) -> bool:
        """True while the page waits for the laptop: a busy press, a revision on its way or a work run."""
        return self.busy or self.revising or self.item.working

    @property
    def yes_ran(self) -> bool:
        """True when Yes started on the current plan, or an alert investigation ran."""
        return self.plan is not None and (bool(self.plan.outcomes) or self.ran_plan_id == self.plan.plan_id)

    @property
    def outcomes(self) -> list[LineOutcome]:
        """What happened to each line of the plan; empty before Yes or while busy."""
        if self.plan is None or self.busy:
            return []
        return self.plan.outcomes

    @property
    def yes_label(self) -> str:
        """What the Yes button says for the whole plan; "Ran" on an alert whose investigation ran."""
        if self.alert and self.yes_ran:
            return RAN
        return yes_label(self.plan.actions if self.plan else [])

    @property
    def yes_why(self) -> str:
        """Why Yes is off for this plan; "" when it can run, or when a busy press already says why."""
        if self.plan is None or not self.plan.actions:
            return "The plan has no action to run. Tell the steward what to do instead."
        if self.revising:
            return "Waiting for the steward's revised plan."
        if self.yes_ran:
            return INVESTIGATED if self.alert else ALREADY_RAN
        return ""

    @property
    def status(self) -> str:
        """The line under the buttons about the last press; "" without one or while the steward revises."""
        if self.press_action is None or self.press_state is None or self.revising:
            return ""
        name = self.press_action.capitalize()
        if self.investigates_alert:
            name = "Investigation with your note" if self.press_action is Action.INSTRUCT else "Investigation"
        elif self.press_action is Action.INSTRUCT:
            name = "Note to the steward"
        detail = f": {self.result}" if self.result and not self.investigation else ""
        return f"{name} {self.press_state}{detail}"

    @property
    def busy(self) -> bool:
        """True while a press waits for the laptop or runs there."""
        return self.press_state is not None and self.press_state not in ENDED

    @property
    def group(self) -> Group:
        """Running while waiting for the laptop, Done after a done press that settles it, else Needs you."""
        if self.waiting:
            return Group.RUNNING
        if self.press_state is PressState.DONE and self.settles:
            return Group.DONE
        return Group.NEEDS

    @property
    def settles(self) -> bool:
        """Whether the last press settles the item once done."""
        if self.press_action is Action.YES:
            return self.yes_ran and not self.alert
        return self.press_action in SETTLED

    @property
    def failed(self) -> bool:
        """True when the last press failed."""
        return self.press_state is PressState.FAILED

    @property
    def investigates_alert(self) -> bool:
        """True when the last press runs the alert investigation: a Yes or a note on an alert."""
        return self.alert and self.press_action in {Action.YES, Action.INSTRUCT}

    @property
    def investigation(self) -> str:
        """The report of a finished Investigate, or of an alert investigation; "" otherwise."""
        ran = self.press_action is Action.INVESTIGATE or self.investigates_alert
        return self.result if ran and self.press_state is PressState.DONE else ""

    @property
    def panels(self) -> list[Panel]:
        """The detail panels that have content."""
        item = self.item
        panels = [
            (Panel("note", "Steward's note"), self.plan is not None and bool(self.plan.note)),
            (Panel("messages", "Messages", len(item.facts)), bool(item.facts)),
            (Panel("investigation", "Investigation"), bool(self.investigation)),
            (Panel("work", "Work run"), bool(self.item.work_result)),
            (Panel("refs", "Refs", len(item.refs)), bool(item.refs)),
        ]
        return [panel for panel, shown in panels if shown]

    @property
    def failure(self) -> str:
        """The line of the result that says what failed: the failed line of a Yes report, else the first."""
        lines = [line.strip() for line in self.result.splitlines() if line.strip()]
        failed = next((line for line in lines if line.startswith(FAILED_LINE)), None)
        if failed is not None:
            return failed.removeprefix(FAILED_LINE)
        return lines[0] if lines else "no reason given"

    @property
    def badge(self) -> str:
        """The one line the list shows under the title; "" when there is nothing to say."""
        if self.item.working and not self.busy:
            return "Steward is working"
        if self.press_action is None or self.press_state is None:
            return ""
        if self.revising:
            return "Steward is revising"
        if self.busy:
            running = "Investigation" if self.investigates_alert else self.press_action.capitalize()
            return "Queued" if self.press_state is PressState.QUEUED else f"{running} running"
        if self.press_state is PressState.FAILED:
            return f"Failed: {self.failure[:BADGE_LIMIT]}"
        return {
            Action.INVESTIGATE: "Investigation ready",
            Action.IGNORE: "Ignored",
            Action.SNOOZE: "Snoozed",
            Action.YES: "Investigation ready" if self.alert else "Yes done",
            Action.INSTRUCT: "Investigation ready" if self.alert else "Revised from your note",
        }[self.press_action]


@dataclass(frozen=True)
class NoticeView:
    """A Steward Watch notice as the strip above the list shows it, scoped to its steward."""

    steward_id: str
    steward_slug: str
    steward_label: str
    id: str
    kind: NoticeKind
    text: str
    received: str

    @property
    def token(self) -> str:
        """Form value identifying this notice (`<steward_slug>/<notice_id>`)."""
        return f"{self.steward_slug}/{self.id}"
