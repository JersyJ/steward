import contextlib
import sqlite3
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from steward.profile import get_profile
from steward.watch import core, github, lists, mail, render, state, teams
from steward.watch.core import Item, SignInNeeded, SourceError
from steward.watch.state import Notice

ALERT_EVERY = timedelta(minutes=30)
SIGNIN_PAUSE = timedelta(hours=1)
REPORT_EVERY = timedelta(hours=1)
KEEP_SEEN = timedelta(days=30)
SUMMARY_OPEN_LINES = 20
PACKAGE = Path(__file__).parent


@dataclass
class Polled:
    """What one round of the sources found.

    Attributes:
        items: The items not seen before.
        problems: The problems to tell.
        recovered: One line for each source that failed before and works again.
        m365_paused: Whether m365 is paused for a sign-in.
    """

    items: list[Item]
    problems: list[str]
    recovered: list[str]
    m365_paused: bool


@dataclass
class Source:
    """One source of items.

    Attributes:
        name: Its name in the state and in problem lines.
        uses_m365: Whether it reads through m365, so it pauses while m365 needs a sign-in.
        fetch: Reads it.
    """

    name: str
    uses_m365: bool
    fetch: Callable[[], list[Item]]


def where_failed(exc: BaseException) -> str:
    """The file and line of Steward Watch where an exception was raised, for the error message."""
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if Path(f.filename).parent == PACKAGE]
    if not frames:
        return "outside Steward Watch"
    return f"{Path(frames[-1].filename).stem} line {frames[-1].lineno} in {frames[-1].name}"


def sources(saved: dict, moment: datetime, since_for: Callable[[str], datetime]) -> list[Source]:
    """Enabled Watch sources, in the order a check polls them."""
    profile = get_profile()
    seen: dict = saved["seen"]
    out: list[Source] = []
    if profile.tools.m365_enabled:
        out += [
            Source("mailbox", True, lambda: mail.check_mailbox(since_for("mailbox"), seen)),
            Source("mail", True, lambda: mail.check_mail(since_for("mail"), seen)),
            Source("teams", True, lambda: teams.check_teams(seen, moment, saved)),
            Source("requests", True, lambda: teams.check_requests(since_for("requests"), seen)),
            Source("alerts", True, lambda: teams.check_alerts(since_for("alerts"), saved)),
        ]
    if profile.github.login:
        out += [
            Source("github", False, lambda: github.check_github(since_for("github"), seen)),
            Source("deployments", False, lambda: github.check_deployments(saved, seen)),
        ]
    return out


def alerts_due(last_ok: dict, moment: datetime) -> bool:
    """Whether the alert channels are due: read every ALERT_EVERY only."""
    return "alerts" not in last_ok or moment - datetime.fromisoformat(last_ok["alerts"]) >= ALERT_EVERY


def poll_sources(saved: dict, moment: datetime, lookback: timedelta | None) -> Polled:
    """Ask every source that is due. One source failing (with any error) does not stop the others."""
    last_ok: dict = saved.setdefault("last_ok", {})
    seen: dict = saved.setdefault("seen", {})
    failing: dict = saved.setdefault("failing", {})
    pause = saved.get("signin_pause_until")
    polled = Polled([], [], [], bool(pause and datetime.fromisoformat(pause) > moment))
    default_since = moment - (lookback or timedelta(0))

    def since_for(source: str) -> datetime:
        if source in last_ok:
            return datetime.fromisoformat(last_ok[source]) - core.OVERLAP
        return default_since

    for source in sources(saved, moment, since_for):
        if source.uses_m365 and polled.m365_paused:
            continue
        if source.name == "alerts" and not lookback and not alerts_due(last_ok, moment):
            continue
        try:
            found = source.fetch()
        except SignInNeeded as exc:
            saved["signin_pause_until"] = (moment + SIGNIN_PAUSE).isoformat()
            polled.m365_paused = True
            polled.problems.append(f"m365 needs you to sign in (m365 Chrome); I retry in 1 hour. {exc}")
            continue
        except Exception as exc:
            error = (
                exc if isinstance(exc, SourceError) else f"{type(exc).__name__}: {exc} ({where_failed(exc)})"
            )
            last = failing.get(source.name)
            if not isinstance(last, dict) or moment - datetime.fromisoformat(last["at"]) >= REPORT_EVERY:
                polled.problems.append(f"{source.name} check failed: {error}")
                failing[source.name] = {"error": str(error), "at": moment.isoformat()}
            continue
        if failing.pop(source.name, None):
            polled.recovered.append(f"{source.name} check works again")
        last_ok[source.name] = moment.isoformat()
        polled.items += [i for i in found if i.key not in seen]
    if not polled.m365_paused:
        saved.pop("signin_pause_until", None)
    return polled


def add_summaries(
    items: list[Item], saved: dict, moment: datetime, lookback: timedelta | None, m365_paused: bool
) -> tuple[list[Item], bool]:
    """Put the morning summary (first check of a day) and the end-of-day list in front.

    The end-of-day list comes with the first check after the evening hour. Returns the items and whether a
    summary is part of this message. A missed end-of-day list comes with the next morning, but not when the
    day's first check is itself after the evening (the evening list then comes once).
    """
    today = moment.date().isoformat()
    summary = False
    evening = core.hour_minute(get_profile().hours.evening)
    evening_now = not lookback and core.hour_minute(moment) >= evening and saved.get("evening") != today
    if saved.get("morning") != today and not m365_paused:
        summary = True
        if not lookback and not evening_now and saved.get("evening") != core.previous_workday(moment):
            items = lists.evening_items(saved, moment, m365_paused, lists.open_since(saved, moment)) + items
            saved["evening_at"] = moment.isoformat()
        items = lists.morning_items(saved) + items
        saved["morning"] = today
    if evening_now:
        summary = True
        items = lists.evening_items(saved, moment, m365_paused, lists.open_since(saved, moment)) + items
        saved["evening"], saved["evening_at"] = today, moment.isoformat()
    return items, summary


def check_notices(items: list[Item], polled: Polled, moment: datetime) -> list[Notice]:
    """The notices of one check: each problem, each source that works again, then the summaries."""
    notices = [state.make_notice(moment, state.PROBLEM_NOTICE, [p]) for p in polled.problems]
    notices += [state.make_notice(moment, state.RECOVERED_NOTICE, [r]) for r in polled.recovered]
    for group in render.PLAIN_GROUPS:
        lines = [i.title for i in items if i.group == group]
        if lines:
            notices.append(state.make_notice(moment, group.lower(), lines))
    return notices


def first_run_text(count: int) -> str:
    """What the very first check says."""
    profile = get_profile()
    mailbox = f"the {mail.mailbox_phrase()}, " if profile.mailbox else ""
    start, end = profile.hours.start.strftime("%H"), profile.hours.evening.strftime("%H")
    return (
        f"Steward Watch is on. It checks {mailbox}your own inbox, your Teams chats and mentions, your @ai "
        f"requests, the alert channels and GitHub every 5 minutes on workdays {start}-{end} and writes when "
        "something is new. "
        f"The first check of each day brings a morning summary. Recorded {count} existing item(s) as seen."
    )


def check(dry_run: bool, lookback: timedelta | None) -> str:
    """Run every source that is due and return the text for the steward ('' when there is nothing)."""
    core.clear_caches()
    db = state.local_db()
    stored = db.load_watch_state()
    saved = {"mutes": stored.get("mutes", [])} if lookback else stored
    first_run = not stored and not lookback
    moment = core.now()

    polled = poll_sources(saved, moment, lookback)
    items, m365_paused = polled.items, polled.m365_paused
    day = lists.day_numbers(saved, moment, m365_paused)
    seen: dict = saved["seen"]
    if not lookback:
        items += lists.snoozed_items(saved, moment, day)
    for item in items:
        seen[item.key] = moment.isoformat()
    items = [i for i in items if not render.muted(i, saved.get("mutes", []))]
    items = teams.hold_resolved(items, saved, moment)
    saved["seen"] = {k: v for k, v in seen.items() if datetime.fromisoformat(v) > moment - KEEP_SEEN}

    entries: list[dict] = []
    text = ""
    if first_run:
        saved["morning"] = moment.date().isoformat()
        text = first_run_text(len(items))
    else:
        items, _ = add_summaries(items, saved, moment, lookback, m365_paused)
        entries = render.bundle_and_number(items, day)
        if dry_run:
            text = render.format_dry_run(items, entries, polled.problems + polled.recovered)
    batch = moment.isoformat()
    prepared = [
        {**e, "batch": batch, "id": f"{batch[:16]}#{e['n']}", "first": e["first"] or batch} for e in entries
    ]
    for entry in prepared:
        day["nums"][str(entry["n"])] = entry["id"]
    if not dry_run:
        open_ids: set[str] | None = None
        notices: list[dict] = []
        if not first_run and not lookback:
            all_sent = db.load_sent() + prepared
            open_ids = lists.open_item_ids(saved, day, m365_paused, all_sent)
            notices = [asdict(n) for n in check_notices(items, polled, moment)]
        db.save_watch_check(
            saved=saved,
            new_entries=prepared,
            open_ids=open_ids,
            notices=notices,
            notice_limit=state.NOTICE_LIMIT,
            keep_sent_after=moment - lists.KEEP_SENT,
            heartbeat=core.now().isoformat(),
        )
    return text


def scheduled_check(dry_run: bool, lookback: timedelta | None) -> str:
    """The scheduled check: skip when another check runs or the owner is away, record a crash once."""
    with state.state_lock(wait=False) as locked:
        if not locked:
            return ""
        db = state.local_db()
        if not dry_run and state.away():
            db.set_heartbeat(core.now().isoformat())
            return ""
        try:
            text = check(dry_run, lookback)
        except Exception as exc:
            message = f"Steward Watch failed: {type(exc).__name__}: {exc} ({where_failed(exc)})"
            previous = db.get_watch_kv("crash_msg", "")
            text = "" if message == previous and not dry_run else message
            if not dry_run:
                with contextlib.suppress(OSError, sqlite3.Error):
                    db.save_watch_kv("crash_msg", message)
                    if text:
                        notice = state.make_notice(core.now(), state.PROBLEM_NOTICE, [message])
                        db.add_notices([asdict(notice)], state.NOTICE_LIMIT)
    return text
