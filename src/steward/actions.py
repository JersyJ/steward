import html
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from steward.config import Settings
from steward.db import LocalDB
from steward.inbox.models import (
    ALERT_KIND,
    FAILED_LINE,
    REQUEST_KIND,
    TEXT_KINDS,
    ActionKind,
    LineOutcome,
    Plan,
    PlanAction,
    Press,
)
from steward.profile import get_profile
from steward.runner import execute
from steward.watch import OpenItem, Report

TICKET = re.compile(r"\b(?:INC|RITM|REQ|SCTASK|TASK|CHG|CTASK|PRB|PTASK|ITASK)\d{7,}\b")
"""A ServiceNow ticket number as Steward Watch items name them."""

CHAT_REF = re.compile(r"^c:[A-Z0-9]+$")
MESSAGE_REF = re.compile(r"^p:[A-Z0-9]+$")
MAIL_REF = re.compile(r"^m:[A-Z0-9]+$")

MAIL_KINDS = frozenset({ActionKind.MAIL_REPLY, ActionKind.MAIL_REPLY_ALL, ActionKind.MAIL_DRAFT})

SEND_TIMEOUT = 180.0
"""Seconds one m365 or snow command may take before its process group is killed."""

REASON_LIMIT = 300
"""Characters kept of a command's error output in the result."""

DRAFT_REF = re.compile(r"Draft (?P<ref>s:[A-Z0-9]+) on ")
"""The first line of `snow draft` output, which names the draft ref. Only that line is read: the preview
below it repeats the text, which may contain the same words."""

MAY_HAVE_SENT = "it may have been sent"
"""How a report ends for a line whose command may have gone out although it did not finish."""

ACKNOWLEDGEMENT_TARGET = "acknowledgement of the @ai request"
"""How the sent log names the acknowledgement's target."""

AI_MENTION = re.compile(r"(?<!\w)@(?=[*_`~\\]*ai(?![^\W_]))", re.IGNORECASE)
"""The @ of "@ai" as a word, in any case, also inside a URL, and also with Markdown marks between the two
that Teams drops when rendering the post, such as @*ai* or `@`ai: at least what Steward Watch reads as a
new request."""

AI_MENTION_DEFUSED = "@ "

INVISIBLE = frozenset({"Cc", "Cf"})
"""Unicode categories of control and format characters, such as zero-width spaces, which m365 removes when
it reads a message."""

KEPT_CONTROLS = frozenset("\t\n\r")
"""The only control characters a canonical text keeps. Other whitespace controls, such as a vertical tab or
a unit separator, are removed like m365 removes them, so they cannot hide an "@ai"."""

DECODE_ROUNDS = 64
"""How often HTML entities are unescaped at most, for entities written inside entities like &amp;#64;."""

NOT_A_SEND = "The alert investigation is a model run, which the worker starts itself; nothing ran."
"""Why a plan run refuses the alert investigation line: it sends nothing, and the worker runs it."""

ALERT_LABEL = "alert investigation"

TEXT_FORMAT = "text"
MARKDOWN_FORMAT = "markdown"


def item_text(item: OpenItem) -> str:
    """Everything Steward Watch knows about the item as one text: title, facts, details and refs."""
    return "\n".join([item.title, *item.facts, *item.details, *item.refs])


def canonical(text: str) -> str:
    """The text as a reader may decode it.

    HTML entities are unescaped, NFKC is applied and control and format characters other than tab, newline
    and carriage return are removed, until nothing changes.
    """
    for _ in range(DECODE_ROUNDS):
        decoded = unicodedata.normalize("NFKC", html.unescape(text))
        decoded = "".join(
            char for char in decoded if char in KEPT_CONTROLS or unicodedata.category(char) not in INVISIBLE
        )
        if decoded == text:
            break
        text = decoded
    return text


def normalized(text: str) -> str:
    """The canonical text in lower case with its whitespace collapsed, as Steward Watch compares posts."""
    return " ".join(canonical(text).lower().split())


def defuse_ai(text: str) -> str:
    """The text with every "@ai" written as "@ ai", also one hidden by entities or invisible characters.

    A post under the owner's name then starts no new request, also when Teams or m365 decode entities or drop
    invisible characters on the way. A text with such an "@ai" comes back in its canonical form; any other
    text stays as it is.
    """
    decoded = canonical(text)
    return AI_MENTION.sub(AI_MENTION_DEFUSED, decoded) if AI_MENTION.search(decoded) else text


def needs_plain_text(text: str) -> bool:
    """Whether a Teams post must go out as plain text: its canonical text holds an "@".

    Markdown can join an "@" to "ai" in ways no pattern lists, such as @**a**i, so such a post is not
    rendered at all.
    """
    return "@" in canonical(text)


def destination_allowed(action: PlanAction, item: OpenItem) -> bool:
    """Whether the line's destination is one of the item's own.

    A plan comes from a run that read other people's text, which can try to steer it elsewhere, so the laptop
    accepts only the item's own chat or mail, or a ticket the item names. A mail line needs an item with
    exactly one mail: in a bundle of mails from several senders, which sender gets the reply is unclear. An
    @ai request allows only a reply in its own thread: its chat and its message. An alert allows only its
    investigation, which has no destination, and only an alert allows it.
    """
    if item.kind == ALERT_KIND or action.kind is ActionKind.ALERT_INVESTIGATION:
        return (
            item.kind == ALERT_KIND
            and action.kind is ActionKind.ALERT_INVESTIGATION
            and not action.ref
            and not action.reply_to
        )
    if item.kind == REQUEST_KIND:
        return (
            action.kind is ActionKind.TEAMS_SEND
            and bool(CHAT_REF.match(action.ref) and MESSAGE_REF.match(action.reply_to))
            and action.ref in item.refs
            and action.reply_to in item.refs
        )
    if action.kind is ActionKind.TEAMS_SEND:
        reply_ok = not action.reply_to or bool(MESSAGE_REF.match(action.reply_to))
        return bool(CHAT_REF.match(action.ref)) and action.ref in item.refs and reply_ok
    if action.kind in MAIL_KINDS:
        mails = [ref for ref in item.refs if MAIL_REF.match(ref)]
        return mails == [action.ref]
    named = set(TICKET.findall(item_text(item)))
    return action.ref in named and bool(action.journal)


@dataclass(frozen=True)
class PressedLine:
    """A line a Yes runs: the stored plan line with the operator's text, and its index in the plan."""

    index: int
    action: PlanAction


@dataclass(frozen=True)
class LineResult:
    """What one line did: its outcome, and the reason of a failure or the ServiceNow check."""

    outcome: LineOutcome
    detail: str


def run_plan(
    settings: Settings,
    item: OpenItem,
    stored: Plan,
    press: Press,
    record: Callable[[list[LineOutcome]], None],
) -> Report:
    """Run the pressed lines of the stored plan in order, and say what was done.

    A line runs only when the stored plan has a line with the same destination and the destination is one of
    the item's own; its text may differ when the operator edited it. The whole press is checked before
    anything runs. Then `record` saves the outcome of every plan line before the first line runs, before
    each line runs (as unsure) and after it, so the laptop knows the plan ran even after a crash. Every sent
    text is logged with whether it was edited. The run stops at the first line that failed or may have gone
    out, and when a record or the log cannot be written, so the report always says what went out.

    Args:
        settings: Paths of the m365 and snow commands.
        item: The open item.
        stored: The plan the laptop made, which the press must name by plan_id.
        press: The yes press with its lines.
        record: Saves the outcomes of the plan's lines; raises OSError when it cannot.

    Returns:
        Whether every line ran, and a short report per line for the page.
    """
    try:
        lines = pressed_lines(item, stored, press)
    except BadPress as problem:
        return Report(False, str(problem))
    outcomes = [LineOutcome.REMOVED] * len(stored.actions)
    for line in lines:
        outcomes[line.index] = LineOutcome.NOT_RUN
    try:
        record(outcomes)
    except (OSError, sqlite3.Error) as problem:
        return Report(False, f"The laptop could not record the Yes, so nothing ran: {_err_text(problem)}")
    reports: list[str] = []
    for position, line in enumerate(lines):
        rest = lines[position + 1 :]
        outcomes[line.index] = LineOutcome.UNSURE
        try:
            record(outcomes)
        except (OSError, sqlite3.Error) as problem:
            outcomes[line.index] = LineOutcome.NOT_RUN
            reports.append(f"{FAILED_LINE}{_label(line.action)}: {_unrecorded(problem)}, so it did not run.")
            return _stopped(reports, rest)
        result = _run_line(settings, line.action, plain=item.kind == REQUEST_KIND)
        outcomes[line.index] = result.outcome
        done = result.outcome is LineOutcome.DONE
        reports.append(
            _done(line.action, result.detail)
            if done
            else f"{FAILED_LINE}{_label(line.action)}: {result.detail}"
        )
        try:
            record(outcomes)
            log_line(settings, item, line.action, result.outcome)
        except (OSError, sqlite3.Error) as problem:
            done = False
            reports.append(f"{_unrecorded(problem)}; check sent log and the destination.")
        if not done:
            return _stopped(reports, rest)
    return Report(True, "\n".join(reports))


def acknowledge(settings: Settings, item: OpenItem, chat: str, message: str) -> LineOutcome:
    """Post the profile's acknowledgement as plain text in reply to the request's message, and log it.

    It is the only text that goes out without Yes; "@ai" in it is defused, so it starts no request. The
    caller records the acknowledgement before it calls this, so it goes out at most once per request; it is
    logged to the sent log.

    Raises:
        OSError | sqlite3.Error: The sent log could not be written; the acknowledgement ran anyway.
    """
    line = PlanAction(
        kind=ActionKind.TEAMS_SEND,
        ref=chat,
        reply_to=message,
        target=ACKNOWLEDGEMENT_TARGET,
        text=defuse_ai(get_profile().acknowledgement),
    )
    outcome = _run_line(settings, line, plain=True).outcome
    log_line(settings, item, line, outcome)
    return outcome


def _err_text(problem: OSError | sqlite3.Error) -> str:
    return (problem.strerror or str(problem)) if isinstance(problem, OSError) else str(problem)


def _unrecorded(problem: OSError | sqlite3.Error) -> str:
    """Why the laptop stopped: its record or the sent log could not be written."""
    return f"The laptop could not record it ({_err_text(problem)})"


def _stopped(reports: list[str], rest: list[PressedLine]) -> Report:
    """The report of a run that stopped: the lines that ran, then each line after them as not run."""
    return Report(False, "\n".join([*reports, *(f"Not run: {_label(line.action)}" for line in rest)]))


class BadPress(ValueError):
    """A yes press that does not fit the stored plan; its message says why, and nothing runs."""


def pressed_lines(item: OpenItem, stored: Plan, press: Press) -> list[PressedLine]:
    """The lines to run: the stored lines the press names, in its order, with the operator's text.

    Each line keeps the stored destination and target; only its text comes from the press, and it is marked
    edited when that text differs. In every Teams line "@ai" is defused, so no post under the owner's name
    becomes a request. A line that sends no text, the alert investigation, is kept as stored.

    Raises:
        BadPress: The press names another plan version or no line, a line is not in the plan, appears twice,
            goes outside the item, or has no text to send.
    """
    if press.plan_id != stored.plan_id:
        raise BadPress("The press is for another version of the plan; nothing ran.")
    pressed = press.actions or []
    if not pressed:
        raise BadPress("No line of the plan was pressed; nothing ran.")
    lines: list[PressedLine] = []
    for number, line in enumerate(pressed, 1):
        index = next(
            (index for index, action in enumerate(stored.actions) if action.same_destination(line)), None
        )
        if index is None:
            raise BadPress(f"Line {number} is not in the plan the laptop made; nothing ran.")
        if any(line.same_destination(earlier) for earlier in pressed[: number - 1]):
            raise BadPress(f"Line {number} appears twice; nothing ran.")
        planned = stored.actions[index]
        if not destination_allowed(planned, item):
            raise BadPress(f"Line {number} goes outside this item; nothing ran.")
        if planned.kind not in TEXT_KINDS:
            lines.append(PressedLine(index, planned))
            continue
        if not line.text.strip():
            raise BadPress(f"Line {number} has no text; nothing ran.")
        teams = planned.kind is ActionKind.TEAMS_SEND
        text, before = (defuse_ai(line.text), defuse_ai(planned.text)) if teams else (line.text, planned.text)
        edited = planned.model_copy(update={"text": text, "edited": text != before})
        lines.append(PressedLine(index, edited))
    return lines


def _run_line(settings: Settings, line: PlanAction, *, plain: bool = False) -> LineResult:
    """Run one checked line; with `plain`, or when it holds an "@", a Teams line goes out as plain text.

    A command that did not finish, or an unexpected error, may have sent the text, so it counts as unsure.
    """
    try:
        sent = _send(settings, line, plain=plain)
    except MaybeSent as problem:
        return LineResult(LineOutcome.UNSURE, str(problem))
    except Exception as problem:
        return LineResult(
            LineOutcome.UNSURE, f"The laptop failed to run it: {type(problem).__name__}; {MAY_HAVE_SENT}."
        )
    return LineResult(LineOutcome.DONE if sent.ok else LineOutcome.FAILED, sent.text)


class MaybeSent(Exception):
    """A command did not finish in time and was killed; what it was sending may have gone out."""


def _send(settings: Settings, line: PlanAction, *, plain: bool) -> Report:
    """Run one line's command; whether it worked, and the reason of a failure or the ServiceNow check.

    A Teams post is recorded in TEAMS_SENT first; when that fails, it is not sent.
    """
    m365 = str(settings.m365)
    match line.kind:
        case ActionKind.TEAMS_SEND:
            try:
                record_teams_post(settings, line.text)
            except (OSError, sqlite3.Error) as problem:
                return Report(False, f"{_unrecorded(problem)}, so it was not sent.")
            reply = ["--reply-to", line.reply_to] if line.reply_to else []
            body = TEXT_FORMAT if plain or needs_plain_text(line.text) else MARKDOWN_FORMAT
            argv = [m365, "teams", "write", "-", "--chat", line.ref, *reply, "--format", body, "--yes"]
            return _command(argv, line.text)
        case ActionKind.MAIL_REPLY | ActionKind.MAIL_REPLY_ALL | ActionKind.MAIL_DRAFT:
            everyone = ["--all"] if line.kind is ActionKind.MAIL_REPLY_ALL else []
            send = "--draft" if line.kind is ActionKind.MAIL_DRAFT else "--yes"
            argv = [m365, "mail", "reply", line.ref, "--body", "-", *everyone, "--format", "markdown", send]
            return _command(argv, line.text)
        case ActionKind.SNOW_POST:
            return _snow_post(settings, line)
        case ActionKind.ALERT_INVESTIGATION:
            return Report(False, NOT_A_SEND)


def _snow_post(settings: Settings, line: PlanAction) -> Report:
    """Draft the note on the ticket, read the draft ref from the first output line, and send that draft.

    snow takes the text only as an option value. It goes as one argv entry in the --option=value form, so a
    text that starts with "-" is not read as an option and nothing is quoted by a shell; TEXT_LIMIT keeps it
    far below the length Linux allows for one argument.
    """
    snow = settings.snow_command
    fields = [f"--comment={line.text}"] if line.comment else []
    fields += [f"--work-note={line.text}"] if line.work_note else []
    drafted = _command([*snow, "draft", line.ref, "note", *fields])
    if not drafted.ok:
        return drafted
    found = DRAFT_REF.match(drafted.text.strip().partition("\n")[0])
    if found is None:
        return Report(False, "snow printed no draft ref, so nothing was sent.")
    sent = _command([*snow, "send", found["ref"]])
    if not sent.ok:
        return sent
    checks = [text.strip() for text in sent.text.splitlines() if text.strip().startswith("Check:")]
    return Report(True, " ".join(checks))


def _command(argv: list[str], text: str | None = None) -> Report:
    """Run a command with `text` on stdin; its stdout when it exits with 0, else the reason it failed.

    It runs in its own process group, which is killed after SEND_TIMEOUT or when the caller is interrupted.

    Raises:
        MaybeSent: The command did not finish in SEND_TIMEOUT.
    """
    name = Path(argv[0]).name
    try:
        done = execute(argv, SEND_TIMEOUT, stdin=text)
    except OSError as problem:
        return Report(False, f"{name} could not start: {problem}")
    if done.code is None:
        raise MaybeSent(f"{name} did not finish in {SEND_TIMEOUT:.0f} s; {MAY_HAVE_SENT}.")
    if done.code != 0:
        reason = done.stderr.strip() or done.stdout.strip() or f"exit code {done.code}"
        return Report(False, reason[-REASON_LIMIT:])
    return Report(True, done.stdout)


def record_teams_post(settings: Settings, text: str) -> None:
    """Record the normalized text of a Teams post in SQLite before it goes out.

    Raises:
        OSError | sqlite3.Error: The record could not be written.
    """
    LocalDB(settings.db_path).log_sent(
        sent_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        kind="teams_pre",
        text=text,
        normalized_text=normalized(text),
    )


def log_line(settings: Settings, item: OpenItem, line: PlanAction, outcome: LineOutcome) -> None:
    """Record one line that ran in SQLite `sent_log`, with its text and outcome."""
    LocalDB(settings.db_path).log_sent(
        sent_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        item_id=item.id,
        kind=line.kind.value,
        ref=line.ref,
        target=line.target,
        edited=line.edited,
        outcome=outcome.value,
        text=line.text,
        normalized_text=normalized(line.text) if line.kind is ActionKind.TEAMS_SEND else "",
    )


def _label(line: PlanAction) -> str:
    """The line for a failure or a line that did not run."""
    match line.kind:
        case ActionKind.TEAMS_SEND:
            return f"Teams message to {line.named}"
        case ActionKind.MAIL_REPLY:
            return f"mail reply to {line.named}"
        case ActionKind.MAIL_REPLY_ALL:
            return f"mail reply to all, {line.named}"
        case ActionKind.MAIL_DRAFT:
            return f"draft reply to {line.named}"
        case ActionKind.SNOW_POST:
            return f"{line.journal} on {line.ref}"
        case ActionKind.ALERT_INVESTIGATION:
            return ALERT_LABEL


def _done(line: PlanAction, detail: str) -> str:
    """The line for a done action; `detail` is the ServiceNow check."""
    match line.kind:
        case ActionKind.TEAMS_SEND:
            return f"Sent to Teams: {line.named}"
        case ActionKind.MAIL_REPLY:
            return f"Replied by mail: {line.named}"
        case ActionKind.MAIL_REPLY_ALL:
            return f"Replied to all by mail: {line.named}"
        case ActionKind.MAIL_DRAFT:
            return f"Saved a draft reply: {line.named}"
        case ActionKind.SNOW_POST:
            return " ".join(part for part in (f"Posted to {line.ref}: {line.journal}", detail) if part)
        case ActionKind.ALERT_INVESTIGATION:
            return f"Ran the {ALERT_LABEL}."
