import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from steward.profile import get_profile
from steward.watch import core, github, mail, state
from steward.watch.core import Item, SourceError

AZ_PROFILE = Path.home() / ".azure/azureProfile.json"
RESIGN_IN_HINTS = ("AADSTS70043", "Reauthentication failed")
"""Errors of a login that only needs the sign-in its company policy asks for every day or so."""

LOGIN_TIMEOUT = 30
LOGIN_WORKERS = 8
KEEP_SENT = timedelta(days=7)
KEEP_ANSWERS = timedelta(days=14)
OPEN_LINES = 8
DRAFT_DAYS = 7


@dataclass
class Login:
    """A saved cloud login to ask for a token.

    Attributes:
        title: The line that tells the owner how to sign in again.
        args: The command that asks for a token.
        key: Its key in the state's logins_failing.
    """

    title: str
    args: list[str]
    key: str


def open_since(saved: dict, moment: datetime) -> datetime:
    """Where the next still-open list starts: the last one, or the start of the previous workday."""
    if saved.get("evening_at"):
        return datetime.fromisoformat(saved["evening_at"])
    return core.day_start(core.previous_workday(moment))


def done_elsewhere(entry: dict, saved: dict) -> bool:
    """Whether a sent item was handled outside Steward Watch.

    That is a chat read, a mention read, a deployment no longer waiting, or a pull request or issue closed or
    reviewed.
    """
    kind, refs = entry["kind"], entry.get("refs", [])
    waiting = saved.get("waiting", {})
    if kind == "chat":
        return bool(refs) and refs[0] not in saved.get("seen", {})
    if kind == "deployment":
        return not any(key.removesuffix(":reminder") in waiting for key in entry.get("keys", []))
    if kind == "mention":
        return bool(refs) and refs[0] in saved.get("mentions_read", [])
    return kind in ("review", "github", "renovate") and github.github_done(entry)


def still_looks_open(entry: dict, saved: dict, m365_paused: bool, threads: set[str]) -> bool:
    """Whether a sent item the owner did not answer still looks open; adds a mail item's thread to threads."""
    kind, refs = entry["kind"], entry.get("refs", [])
    if done_elsewhere(entry, saved) or (kind == "mail" and refs and refs[0] in threads):
        return False
    if kind in ("mailbox", "mail") and refs and not m365_paused:
        try:
            if mail.thread_state(refs[0], mail.answering(kind))[0]:
                return False
            if kind == "mail":
                threads.update(mail.mail_thread(refs[0]).refs)
        except SourceError:
            pass
    return True


def open_entries(saved: dict, m365_paused: bool, entries: list[dict], alerts: bool = False) -> list[dict]:
    """Unanswered sent items among `entries` that still look open, newest first."""
    answers = state.local_db().load_answers()
    found: list[dict] = []
    done: set[tuple] = set()
    threads: set[str] = set()
    closed: tuple[str, ...] = () if alerts else ("alert",)
    for entry in sorted(entries, key=lambda e: e["batch"], reverse=True):
        same = (entry["title"], tuple(entry.get("refs", [])))
        if entry["id"] in answers or (closed and entry["kind"].startswith(closed)) or same in done:
            continue
        done.add(same)
        if still_looks_open(entry, saved, m365_paused, threads):
            found.append(entry)
    return found


def day_numbers(saved: dict, moment: datetime, m365_paused: bool) -> dict:
    """Today's item numbers (`{"date", "next", "nums"}`), rolling over still-open items."""
    today = moment.date().isoformat()
    day = saved.get("day")
    if isinstance(day, dict) and day.get("date") == today:
        return day
    before = set(day.get("nums", {}).values()) if isinstance(day, dict) else set()
    day = {"date": today, "next": 1, "nums": {}}
    saved["day"] = day
    since = core.day_start(core.previous_workday(moment))
    sent = state.local_db().load_sent()
    recent = [e for e in sent if datetime.fromisoformat(e["batch"]) >= since or e["id"] in before]
    for entry in reversed(open_entries(saved, m365_paused, recent)):
        day["nums"][str(day["next"])] = entry["id"]
        day["next"] += 1
    return day


def open_item_ids(saved: dict, day: dict, m365_paused: bool, sent: list[dict]) -> set[str]:
    """Ids of today's numbered items that still look open (including unanswered alerts)."""
    by_id = {e["id"]: e for e in sent}
    numbered = [by_id[i] for i in day.get("nums", {}).values() if i in by_id]
    return {e["id"] for e in open_entries(saved, m365_paused, numbered, alerts=True)}


def still_lines(saved: dict, day: dict, m365_paused: bool, limit: int = OPEN_LINES) -> list[str]:
    """Numbered lines of today's still-open items, capped at `limit`."""
    by_id = {e["id"]: e for e in state.local_db().load_sent()}
    number = {v: int(k) for k, v in day["nums"].items()}
    found = open_entries(saved, m365_paused, [by_id[i] for i in number if i in by_id])
    found.sort(key=lambda e: number[e["id"]])
    lines = [f"{number[e['id']]}. {e['title']}" for e in found[:limit]]
    if len(found) > limit:
        lines.append(f'+{len(found) - limit} more: ask "what\'s still open?"')
    return lines


def evening_items(saved: dict, moment: datetime, m365_paused: bool, since: datetime) -> list[Item]:
    """Unanswered items sent since `since` that still look open, plus unsent drafts."""
    sent = state.local_db().load_sent()
    today = moment.date().isoformat()
    day = saved.get("day", {})
    numbered = set(day.get("nums", {}).values()) if day.get("date") == today else set()
    items: list[Item] = []
    recent = [e for e in sent if datetime.fromisoformat(e["batch"]) >= since]
    for entry in open_entries(saved, m365_paused, recent):
        if entry["id"] in numbered:
            continue
        when = datetime.fromisoformat(entry["batch"]).strftime(
            "%H:%M" if entry["batch"][:10] == today else "%a %H:%M"
        )
        items.append(Item("Evening", "", f"Still open from {when}: {entry['title']}", "evening"))
    return items + draft_items(moment, m365_paused)


def draft_items(moment: datetime, m365_paused: bool) -> list[Item]:
    """The unsent Teams drafts of the last week and the support mailbox's unsent drafts."""
    if not get_profile().tools.m365_enabled:
        return []
    local = core.m365_local(moment)
    today = local.date().isoformat()
    items: list[Item] = []
    for draft in state.teams_drafts().values():
        created = str(draft.get("created", ""))
        if created[:10] >= (local - timedelta(days=DRAFT_DAYS)).date().isoformat():
            where = draft.get("chat_title") or (draft.get("to") or {}).get("name") or "a chat"
            when = created[11:16] if created[:10] == today else f"{created[5:10]} {created[11:16]}"
            items.append(Item("Evening", "", f"Teams draft not sent: to {where} (saved {when})", "evening"))
    if m365_paused or get_profile().mailbox is None:
        return items
    phrase = mail.mailbox_phrase()
    try:
        for _, raw in mail.mailbox_drafts(f"{DRAFT_DAYS}d"):
            items.append(
                Item("Evening", "", f"Mail draft not sent in the {phrase}: {raw.strip()}", "evening")
            )
    except SourceError as exc:
        items.append(Item("Evening", "", f"{phrase} drafts not readable: {exc}", "evening"))
    return items


def morning_items(saved: dict) -> list[Item]:
    """The morning summary: today's meetings and deployments that bots or the owner started and that wait."""
    items: list[Item] = []
    if get_profile().tools.m365_enabled:
        try:
            data = core.m365_json("calendar", "list", "--from", "today")
            events = data.get("items") if isinstance(data, dict) else None
            if not isinstance(events, list):
                raise SourceError("unexpected output from calendar list")
            if events:
                items.append(Item("Morning", "", f"Meetings today: {len(events)}", "morning"))
            else:
                items.append(Item("Morning", "", "No meetings today", "morning"))
        except SourceError as exc:
            items.append(Item("Morning", "", f"Calendar not readable: {exc}", "morning"))
    per_repo: dict[str, list[dict]] = {}
    for run in saved.get("waiting", {}).values():
        if run["who"] in ("bot", "me"):
            per_repo.setdefault(run["repo"], []).append(run)
    for repo, runs in sorted(per_repo.items()):
        oldest = min(run["created"] for run in runs)[5:10]
        actors = ", ".join(sorted({"you" if run["who"] == "me" else run["actor"] for run in runs}))
        title = f"{len(runs)} deployment(s) waiting in {repo.split('/', 1)[1]} ({actors}), oldest {oldest}"
        items.append(Item("Morning", "", title, "morning"))
    return items + login_items(saved)


def saved_logins() -> list[Login]:
    """Every account and tenant pair saved in ~/.azure/azureProfile.json and every gcloud account."""
    logins: list[Login] = []
    try:
        profile = json.loads(AZ_PROFILE.read_text(encoding="utf-8-sig"))
    except OSError, ValueError:
        profile = {}
    try:
        cache = json.loads((AZ_PROFILE.parent / "msal_token_cache.json").read_text())
        homes = {a.get("username"): a.get("realm") for a in cache.get("Account", {}).values()}
    except OSError, ValueError:
        homes = {}
    pairs: dict[tuple[str, str], dict] = {}
    for sub in profile.get("subscriptions", []):
        pairs.setdefault((sub["user"]["name"], sub["tenantId"]), sub)
    az = core.PROGRAMS.az
    for (user, tenant), sub in sorted(pairs.items()):
        own = user.rsplit("@", 1)[-1] if homes.get(user) == tenant else ""
        where = sub.get("tenantDefaultDomain") or own or tenant
        title = f"Azure login for {user} in {where}: run az login --tenant {where}"
        args = [az, "account", "get-access-token", "--subscription", sub["id"], "-o", "none"]
        logins.append(Login(title, args, f"az {user} {tenant}"))
    gcloud = core.PROGRAMS.gcloud
    try:
        accounts = core.run([gcloud, "auth", "list", "--format=value(account)"]).split()
    except SourceError:
        accounts = []
    for account in accounts:
        title = f"gcloud login for {account}: run gcloud auth login {account}"
        args = [gcloud, "auth", "print-access-token", "--account", account]
        logins.append(Login(title, args, f"gcloud {account}"))
    return logins


def token_works(args: list[str]) -> bool | str | None:
    """True when a token comes, "expected" for a policy re-sign-in, False for other failures, None unknown."""
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=LOGIN_TIMEOUT, check=False)
    except OSError, subprocess.TimeoutExpired:
        return None
    if done.returncode == 0:
        return True
    return "expected" if any(hint in done.stderr for hint in RESIGN_IN_HINTS) else False


def login_items(saved: dict) -> list[Item]:
    """The az and gcloud logins that cannot get a token without a browser sign-in, each told once.

    Every saved login is asked for a token; that also renews its refresh token, so a daily ask keeps it from
    expiring for inactivity. A login that only needs the sign-in its company policy asks for every day or so
    (Conditional Access sign-in frequency, AADSTS70043, on an admin account; Google's session length) is not
    told: it is expected, and `steward pim` or gcloud asks for sign-in when used. Any other failure is
    told.
    """
    logins = saved_logins()
    failing: dict = saved.setdefault("logins_failing", {})
    with ThreadPoolExecutor(max_workers=LOGIN_WORKERS) as pool:
        results = list(pool.map(token_works, [login.args for login in logins]))
    items: list[Item] = []
    for login, works in zip(logins, results, strict=True):
        if works is None or works == "expected":
            continue
        if works:
            failing.pop(login.key, None)
        elif login.key not in failing:
            failing[login.key] = core.now().isoformat()
            items.append(Item("Morning", "", f"{login.title} (the saved login has expired)", "morning"))
    return items


def snoozed_items(saved: dict, moment: datetime, day: dict) -> list[Item]:
    """Snoozed items whose time has come, sent again (with today's number, if it had one)."""
    owner = get_profile().owner.short_name
    back: dict = saved.setdefault("snooze_back", {})
    for item_id in [i for i, at in back.items() if moment - datetime.fromisoformat(at) > KEEP_ANSWERS]:
        del back[item_id]
    db = state.local_db()
    sent = {e["id"]: e for e in db.load_sent()}
    items: list[Item] = []
    for item_id, answer in db.load_answers().items():
        if (
            answer.get("answer") != "snoozed"
            or item_id in back
            or datetime.fromisoformat(answer["until"]) > moment
        ):
            continue
        back[item_id] = moment.isoformat()
        entry = sent.get(item_id)
        if not entry:
            continue
        first = entry.get("first") or entry["batch"]
        facts = [f"snoozed by {owner}; first sent {first[:16]}"]
        facts += ["a draft saved for it then still applies: do not save a new one"]
        facts += entry.get("facts", []) + [f"item: {d}" for d in entry.get("details", [])]
        number = next((int(k) for k, v in day["nums"].items() if v == item_id), 0)
        key = f"snooze:{item_id}"
        items.append(
            Item(
                entry["group"],
                key,
                entry["title"],
                entry["kind"],
                entry["refs"],
                facts,
                first=first,
                num=number,
            )
        )
    return items
