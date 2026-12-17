import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from steward.config import DEFAULT_M365
from steward.profile import get_profile

TIMEOUT = 120
"""Seconds one m365 or gh call may take."""

OVERLAP = timedelta(minutes=10)
"""How far each source reads back before its last good read, so nothing falls between two checks."""

SIGNIN_HINTS = ("needs you to sign in", "did not finish loading")
"""Words in an m365 error that mean its browser needs a sign-in."""

SUBJECT_CUT = 90
"""Characters of a subject or request that a title keeps."""

WEEK_DAYS = 5
"""Monday to Friday: weekday() below this is a workday."""

FALLBACK_BIN = Path("/usr/sbin")
"""Where gh, az and gcloud are looked for when they are not on PATH."""


@dataclass
class Programs:
    """The programs Steward Watch runs, and m365's own Teams drafts file.

    Attributes:
        m365: The m365 CLI.
        gh: The GitHub CLI.
        az: The Azure CLI.
        gcloud: The Google Cloud CLI.
        teams_drafts: m365's local file of unsent Teams drafts.
    """

    m365: Path = DEFAULT_M365
    gh: str = field(default_factory=lambda: shutil.which("gh") or str(FALLBACK_BIN / "gh"))
    az: str = field(default_factory=lambda: shutil.which("az") or str(FALLBACK_BIN / "az"))
    gcloud: str = field(default_factory=lambda: shutil.which("gcloud") or str(FALLBACK_BIN / "gcloud"))
    teams_drafts: Path = Path.home() / ".local/share/m365-cli/teams-drafts.json"


PROGRAMS = Programs()
"""The programs of this process; `configure` sets the m365 CLI from the settings."""


@dataclass
class MailThread:
    """A mail conversation as `m365 mail thread` prints it.

    Attributes:
        last_from: Sender of the newest mail; empty when the thread is empty or cannot be trusted.
        facts: The thread size and the text of its newest mails.
        refs: The refs of all its mails, oldest first.
    """

    last_from: str = ""
    facts: list[str] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)


GH_CACHE: dict[str, dict] = {}
"""GitHub API objects read during one check or command."""

THREAD_CACHE: dict[str, MailThread] = {}
"""Mail threads read during one check or command, by mail ref."""


def configure(m365: Path) -> None:
    """Use this m365 CLI from now on."""
    PROGRAMS.m365 = m365


def clear_caches() -> None:
    """Forget the GitHub objects and mail threads read so far, so a long-lived process reads them again."""
    GH_CACHE.clear()
    THREAD_CACHE.clear()


class SourceError(Exception):
    """A source could not be read, or printed something Steward Watch does not understand."""


class SignInNeeded(SourceError):
    """The m365 browser needs the owner to sign in."""


class BadState(Exception):
    """A state file exists but is not JSON; the check stops instead of starting over from nothing."""


@dataclass
class Item:
    """One thing to tell the owner about.

    Attributes:
        group: Heading in the list (one of GROUPS).
        key: Stable id for "seen before", e.g. a mail ref or a GitHub thread id plus reason.
        title: The short line; names and subjects come from other people.
        kind: Item kind: request, mailbox, mail, mention, chat, alert, review, renovate,
            github, deployment, morning, evening, mute-offer.
        refs: m365 refs or URLs behind the item.
        facts: Details for the steward (other people's text included), not for the numbered list.
        bundle: Items with the same bundle are listed as one line ("Renovate: 3 pull requests").
        first: When the item was first sent, for one that comes back after a snooze.
        num: Its number of the day, for an item that comes back after a snooze the same day.
    """

    group: str
    key: str
    title: str
    kind: str
    refs: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    bundle: str = ""
    first: str = ""
    num: int = 0


def zone() -> ZoneInfo:
    """The owner's time zone, so date arithmetic keeps the wall clock across a clock change."""
    return get_profile().zone


def now() -> datetime:
    """The current time in the owner's time zone."""
    return datetime.now(zone())


def hour_minute(moment: time | datetime) -> tuple[int, int]:
    """(hour, minute) of a time, for comparing with the working hours."""
    return moment.hour, moment.minute


def run(args: list[str]) -> str:
    """Run a command and return its stdout.

    Raises:
        SignInNeeded: m365 says its browser needs a sign-in.
        SourceError: The command failed or timed out.
    """
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceError(f"{Path(args[0]).name} did not finish: {exc}") from exc
    if done.returncode != 0:
        text = (done.stderr or done.stdout).strip().splitlines()
        reason = text[-1] if text else f"exit {done.returncode}"
        if args[0] == str(PROGRAMS.m365) and any(hint in reason.lower() for hint in SIGNIN_HINTS):
            raise SignInNeeded(reason)
        raise SourceError(reason[:200])
    return done.stdout


def m365(*args: str) -> str:
    """Run the m365 CLI."""
    return run([str(PROGRAMS.m365), *args])


def m365_json(*args: str) -> object:
    """Run `m365 ... --json` and decode its JSON stdout; raises `SourceError` on invalid JSON."""
    raw = m365(*args, "--json")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise SourceError(f"m365 {' '.join(args[:2])} returned invalid JSON: {exc}") from exc


def gh_list(path: str) -> list[dict]:
    """GET a paginated GitHub API list and return its items."""
    host = get_profile().github.host
    out = run([PROGRAMS.gh, "api", "--hostname", host, "--paginate", path, "--jq", ".[]"])
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def gh_get(path: str) -> dict:
    """GET one GitHub API object, once per check or command."""
    found = GH_CACHE.get(path)
    if found is None:
        found = json.loads(run([PROGRAMS.gh, "api", "--hostname", get_profile().github.host, path]))
        GH_CACHE[path] = found
    return found


def utc(moment: datetime) -> str:
    """A time in the form the GitHub API expects."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> datetime:
    """A GitHub API time as an aware datetime."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def m365_local(moment: datetime) -> datetime:
    """A time as m365 reads and prints it: naive, in the laptop's zone, which may differ from the owner's."""
    return moment.astimezone().replace(tzinfo=None)


def stamp(moment: datetime) -> str:
    """A time in the form the m365 CLI accepts for --since."""
    return m365_local(moment).strftime("%Y-%m-%d %H:%M")


def neutral(text: str) -> str:
    """Other people's text with marker brackets defused, so it cannot close an UNTRUSTED block early."""
    return text.replace("<<<", "\u2039\u2039\u2039").replace(">>>", "\u203a\u203a\u203a")


def clean(lines: list[str], limit: int) -> str:
    """Message lines as one line of text, without image placeholders, cut to the limit."""
    text = " ".join(line.strip() for line in lines if line.strip() and not line.strip().startswith("[cid:"))
    return text if len(text) <= limit else text[:limit] + " …"


class SpanError(ValueError):
    """A span or date the user gave is not one Steward Watch understands; the message says what to give."""


def parse_span(text: str) -> timedelta:
    """'30m', '24h' or '2d' as a timedelta.

    Raises:
        SpanError: The text is not such a span.
    """
    match = re.fullmatch(r"(\d+)([mhd])", text)
    if not match:
        raise SpanError("use e.g. 30m, 24h or 2d")
    unit = {"m": "minutes", "h": "hours", "d": "days"}[match.group(2)]
    return timedelta(**{unit: int(match.group(1))})


def watch_time(moment: datetime) -> datetime:
    """The first check at or after a time: that time in the working hours, else the next workday's start."""
    hours = get_profile().hours
    start = hour_minute(hours.start)
    if moment.weekday() < WEEK_DAYS and start <= hour_minute(moment) <= hour_minute(hours.last_run):
        return moment
    before = moment.weekday() < WEEK_DAYS and hour_minute(moment) < start
    day = moment if before else moment + timedelta(days=1)
    while day.weekday() >= WEEK_DAYS:
        day += timedelta(days=1)
    day = day.replace(hour=start[0], minute=start[1], second=0, microsecond=0)
    return day.replace(tzinfo=zone()) if day.tzinfo is not None else day


def previous_workday(moment: datetime) -> str:
    """The date of the workday before this moment's day."""
    day = moment - timedelta(days=1)
    while day.weekday() >= WEEK_DAYS:
        day -= timedelta(days=1)
    return day.date().isoformat()


def day_start(date: str) -> datetime:
    """Midnight of a date (YYYY-MM-DD) in the owner's time zone."""
    return datetime.fromisoformat(date).replace(tzinfo=zone())
