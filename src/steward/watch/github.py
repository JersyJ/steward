import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta

from steward.profile import get_profile
from steward.watch import core
from steward.watch.core import Item, SourceError

GH_REASONS = {"review_requested", "mention", "team_mention", "assign"}
REMIND_AFTER = timedelta(hours=2)
FIRST_SCAN = timedelta(days=30)
"""How far back the first scan for deployment approvals reads."""

TITLE_CUT = 80
WHAT_CUT = 120
DESCRIPTION_CUT = 400
SHOWN_FAILURES = 3
GHE_LOGIN = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}$")
GH_TOPIC = re.compile(r"github|copilot|ghe\b", re.IGNORECASE)
ACCOUNT_CHECKS = 3
FAILED = ("failure", "timed_out", "cancelled")
VERBS = {"mention": "Mentioned", "team_mention": "Team mentioned", "assign": "Assigned"}


@dataclass
class Waiting:
    """The runs of one deployment scan.

    Attributes:
        still: Keys of the runs that still wait.
        failed: Repositories that could not be read this time.
    """

    still: set[str]
    failed: set[str]


def api_path(url: str) -> str:
    """The API path of a GitHub API URL, for gh api."""
    return re.sub(r"^https?://[^/]+/api/v3/", "", url)


def login() -> str:
    """The owner's GitHub login."""
    return get_profile().github.login


def checks_summary(repo: str, sha: str) -> str:
    """One phrase for the check runs of a commit."""
    try:
        runs = core.gh_get(f"repos/{repo}/commits/{sha}/check-runs?per_page=100").get("check_runs", [])
    except SourceError:
        return "checks unknown"
    if not runs:
        return "no checks"
    failed = [r["name"] for r in runs if r.get("conclusion") in FAILED]
    running = [r for r in runs if r.get("status") != "completed"]
    if failed:
        return f"{len(failed)} check(s) failing: {', '.join(failed[:SHOWN_FAILURES])}"
    if running:
        return f"{len(running)} of {len(runs)} checks still running"
    return "all checks passed"


def reviewed_since(repo: str, number: int, since: datetime) -> bool:
    """Whether the owner reviewed the pull request after that time."""
    try:
        reviews = core.gh_list(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    except SourceError:
        return False
    me = login()
    mine = [
        r["submitted_at"]
        for r in reviews
        if (r.get("user") or {}).get("login") == me and r.get("submitted_at")
    ]
    return any(core.parse_utc(t) > since for t in mine)


def others_comment(subject: dict) -> bool:
    """Whether the newest comment of a notification's issue or pull request is another person's."""
    url = subject.get("latest_comment_url") or ""
    if not url or url == subject.get("url"):
        return False
    try:
        user = core.gh_get(api_path(url)).get("user") or {}
    except SourceError:
        return True
    name = user.get("login", "")
    return name != login() and user.get("type") != "Bot" and not name.endswith("[bot]")


def check_github(since: datetime, seen: dict) -> list[Item]:
    """Unread GitHub notifications for review requests, mentions and assignments, updated since then.

    A mention on the owner's own issue or pull request counts only when a colleague wrote the newest comment;
    the owner's own text and bot comments (such as the tofu plan) are skipped, and the thread is not marked
    seen.
    """
    items: list[Item] = []
    for note in core.gh_list(f"notifications?since={core.utc(since)}&per_page=50"):
        reason = note.get("reason")
        key = f"gh:{note['id']}:{reason}:{note.get('last_read_at') or ''}"
        if reason not in GH_REASONS or key in seen or f"gh:{note['id']}:{reason}" in seen:
            continue
        item = notification_item(note, key)
        if item:
            items.append(item)
    return items


def notification_item(note: dict, key: str) -> Item | None:
    """The item of one notification, or None when it needs nothing (closed, the owner's own, reviewed)."""
    reason = note["reason"]
    full, repo = note["repository"]["full_name"], note["repository"]["name"]
    subject = note.get("subject") or {}
    title = subject.get("title", "")[:TITLE_CUT]
    url, number, author = note["repository"]["html_url"], "", ""
    facts: list[str] = []
    if subject.get("url"):
        try:
            obj = core.gh_get(api_path(subject["url"]))
        except SourceError:
            obj = {}
        if obj.get("state") == "closed":
            return None
        url = obj.get("html_url") or url
        author = (obj.get("user") or {}).get("login", "")
        if reason in ("mention", "team_mention") and author == login() and not others_comment(subject):
            return None
        number = f" #{obj['number']}" if obj.get("number") else ""
        if subject.get("type") == "PullRequest" and obj:
            updated = core.parse_utc(note["updated_at"])
            if reason == "review_requested" and reviewed_since(full, obj["number"], updated):
                return None
            facts = pull_facts(full, obj, author)
    if reason == "review_requested" and "renovate" in author:
        return Item("GitHub", key, f'{repo}{number} "{title}"', "renovate", [url], facts, "Renovate")
    if reason == "review_requested":
        line = f'Review requested: {repo}{number} "{title}"' + (f" by {author}" if author else "")
        return Item("GitHub", key, line, "review", [url], facts)
    return Item("GitHub", key, f'{VERBS[reason]}: {repo}{number} "{title}"', "github", [url], facts)


def pull_facts(repo: str, pull: dict, author: str) -> list[str]:
    """The facts of a pull request: its author, size, checks and description."""
    return [
        f"author: {author}",
        f"{pull.get('changed_files')} file(s), +{pull.get('additions')} -{pull.get('deletions')}",
        checks_summary(repo, pull["head"]["sha"]),
        "description: " + " ".join((pull.get("body") or "").split())[:DESCRIPTION_CUT],
    ]


def approval_repos(state: dict) -> tuple[set[str], str]:
    """Repositories that asked the owner to approve a deployment, plus known ones, and the time of this scan.

    The notifications are scanned since the last scan (30 days the first time), not all over again each run.
    The caller saves the scan time together with the repositories, so a failure in between loses nothing.
    """
    repos = set(state.get("deploy_repos", []))
    moment = core.now()
    last = state.get("approvals_since")
    since = datetime.fromisoformat(last) - core.OVERLAP if last else moment - FIRST_SCAN
    for note in core.gh_list(f"notifications?all=true&since={core.utc(since)}&per_page=50"):
        if note.get("reason") == "approval_requested":
            repos.add(note["repository"]["full_name"])
    return repos, moment.isoformat()


def check_deployments(state: dict, seen: dict) -> list[Item]:
    """Deployments a colleague started that wait for an approval the owner can give, and reminders.

    Every waiting run is looked at once. Runs that the owner or a bot started are kept for the morning
    summary, not reported: the owner knows their own, and bot runs are not urgent. A colleague's run is
    reported when it is first seen waiting, and once more if it still waits after REMIND_AFTER. A run
    that stops waiting is forgotten, and one whose updated time changed while it waits (it passed a gate and
    waits at the next) is looked at again, so its next gate (prod after dev) counts as new. A repository that
    no longer exists is dropped; one that fails otherwise is skipped this time, and the source fails
    only when every repository fails.

    Raises:
        SourceError: No repository could be read.
    """
    repos, scanned = approval_repos(state)
    state["deploy_repos"] = sorted(set(state.get("deploy_repos", [])) | repos)
    state["approvals_since"] = scanned
    waiting: dict = state.setdefault("waiting", {})
    scan = Waiting(set(), set())
    items: list[Item] = []
    for repo in sorted(repos):
        try:
            runs = core.gh_get(f"repos/{repo}/actions/runs?status=waiting&per_page=50").get(
                "workflow_runs", []
            )
        except SourceError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                repos.discard(repo)
            else:
                scan.failed.add(repo)
            continue
        items += repo_runs(repo, runs, seen, waiting, scan.still)
    if repos and scan.failed == repos:
        raise SourceError(f"no repository could be read ({len(scan.failed)} failed)")
    state["deploy_repos"] = sorted(repos)
    return items + forget_and_remind(seen, waiting, scan)


def repo_runs(repo: str, runs: list[dict], seen: dict, waiting: dict, still: set[str]) -> list[Item]:
    """The items of one repository's waiting runs."""
    newest = newest_runs(runs)
    items: list[Item] = []
    for run in runs:
        key = f"run:{repo}:{run['id']}"
        still.add(key)
        if run["id"] not in newest:
            waiting.pop(key, None)
            seen.setdefault(key, core.now().isoformat())
            continue
        stored = waiting.get(key)
        if stored and stored.get("updated") is None:
            stored["updated"] = run.get("updated_at")
        elif stored and stored["updated"] != run.get("updated_at"):
            items += waiting_again(repo, run, key, seen, waiting, still)
            continue
        if stored is None and key not in seen:
            items += new_waiting_run(repo, run, key, seen, waiting, still)
    return items


def newest_runs(runs: list[dict]) -> set[int]:
    """Ids of the newest waiting run per workflow and branch; an older one was replaced by a later push.

    An older run is kept as seen, so it is not reported when the newer one stops waiting first.
    """
    newest: dict[tuple, int] = {}
    for run in runs:
        group = (run.get("workflow_id"), run.get("head_branch"))
        newest[group] = max(newest.get(group, 0), run["id"])
    return set(newest.values())


def new_waiting_run(repo: str, run: dict, key: str, seen: dict, waiting: dict, still: set[str]) -> list[Item]:
    """Look at a run seen waiting for the first time: keep it if the owner can approve it; report others'."""
    try:
        pending = core.gh_get(f"repos/{repo}/actions/runs/{run['id']}/pending_deployments")
    except SourceError:
        still.discard(key)
        return []
    envs = [p["environment"]["name"] for p in pending if p.get("current_user_can_approve")]
    if not envs:
        seen[key] = core.now().isoformat()
        return []
    actor = (run.get("triggering_actor") or run.get("actor") or {}).get("login", "")
    who = "bot" if actor.endswith("[bot]") else "me" if actor == login() else "colleague"
    waiting[key] = {
        "repo": repo,
        "envs": envs,
        "actor": actor,
        "who": who,
        "url": run["html_url"],
        "created": core.parse_utc(run["created_at"]).isoformat(),
        "first_seen": core.now().isoformat(),
        "reminded": False,
        "what": (run.get("display_title") or (run.get("head_commit") or {}).get("message", ""))[:WHAT_CUT],
        "branch": run.get("head_branch", ""),
        "updated": run.get("updated_at"),
    }
    return [deployment_item(key, waiting[key], reminder=False)] if who == "colleague" else []


def waiting_again(repo: str, run: dict, key: str, seen: dict, waiting: dict, still: set[str]) -> list[Item]:
    """A known run whose updated time changed: new again when it waits for other environments (the next gate).

    Otherwise only the time is kept.
    """
    old = waiting.pop(key)
    seen.pop(key, None)
    seen.pop(key + ":reminder", None)
    items = new_waiting_run(repo, run, key, seen, waiting, still)
    if key in waiting and set(waiting[key]["envs"]) == set(old["envs"]):
        waiting[key] = {**old, "updated": run.get("updated_at")}
        return []
    return items


def forget_and_remind(seen: dict, waiting: dict, scan: Waiting) -> list[Item]:
    """Forget runs that stopped waiting (not of a repository that failed to answer), remind colleague runs."""
    for key in [k for k in seen if k.startswith("run:") and k.split(":")[1] not in scan.failed]:
        if key.removesuffix(":reminder") not in scan.still:
            del seen[key]
    items: list[Item] = []
    for key in list(waiting):
        run = waiting[key]
        if key not in scan.still:
            if run["repo"] not in scan.failed:
                del waiting[key]
            continue
        due = core.now() - datetime.fromisoformat(run["first_seen"]) >= REMIND_AFTER
        if run["who"] == "colleague" and not run["reminded"] and due:
            run["reminded"] = True
            items.append(deployment_item(key + ":reminder", run, reminder=True))
    return items


def deployment_item(key: str, run: dict, *, reminder: bool) -> Item:
    """The item for a colleague's waiting deployment."""
    name = run["repo"].split("/", 1)[1]
    still = "still " if reminder else ""
    title = f"{run['actor']} {still}waits for your approval: {', '.join(run['envs'])} in {name}"
    facts = [f"deploys: {run['what']}", f"branch: {run['branch']}", f"waiting since {run['created'][:16]}"]
    bundle = f"deploy:{title}|{run['branch']}"
    return Item("GitHub", key, title, "deployment", [run["url"]], facts, bundle=bundle)


def github_done(entry: dict) -> bool:
    """Whether a sent GitHub item needs nothing more.

    Every pull request or issue it names is closed, or the owner reviewed it since (a review request).
    """
    refs = entry.get("refs") or [""]
    return all(github_ref_done(ref, entry["kind"], datetime.fromisoformat(entry["batch"])) for ref in refs)


def github_ref_done(ref: str, kind: str, since: datetime) -> bool:
    """Whether one pull request or issue link needs nothing more."""
    match = re.match(r"https?://[^/]+/([^/]+/[^/]+)/(pull|issues)/(\d+)", ref)
    if not match:
        return False
    repo, number = match.group(1), int(match.group(3))
    try:
        obj = core.gh_get(f"repos/{repo}/issues/{number}")
    except SourceError:
        return False
    if obj.get("state") == "closed":
        return True
    return kind == "review" and reviewed_since(repo, number, since)


def ghe_logins(text: str) -> list[tuple[str, str]]:
    """(address, login) for the first addresses of the support mailbox's people in a GitHub or Copilot text.

    The managed login is guessed from the address (dots become hyphens), as for jane.colleague@example.com
    and "jane-colleague"; the account check says when no such account exists. Text without "GitHub" or
    "Copilot" gives none, and so does a profile without a support mailbox or its people domain. The mailbox's
    own address (its name at that domain) and the owner's are left out.
    """
    box = get_profile().mailbox
    if box is None or not box.people_domain or not GH_TOPIC.search(text):
        return []
    domain = box.people_domain.lower()
    owner = get_profile().owner.address.lower()
    not_people = {box.name.lower(), *([owner.rpartition("@")[0]] if owner.endswith(f"@{domain}") else [])}
    found: list[tuple[str, str]] = []
    for local in re.findall(rf"\b([a-z0-9][a-z0-9._-]*)@{re.escape(domain)}\b", text, re.IGNORECASE):
        address = local.lower()
        name = address.replace(".", "-").replace("_", "-")
        if address in not_people or not GHE_LOGIN.match(name) or any(name == pair[1] for pair in found):
            continue
        found.append((f"{address}@{domain}", name))
    return found[:ACCOUNT_CHECKS]


def gh_lookup(path: str) -> tuple[dict | None, str]:
    """GET a GitHub API path: (the object, "") on success ({} for an empty 204), else (None, its message).

    The API's own message is taken from the JSON body: gh's last error line is often only a hint about token
    scopes, even when the real answer is "Not Found".
    """
    host = get_profile().github.host
    try:
        done = subprocess.run(
            [core.PROGRAMS.gh, "api", "--hostname", host, path],
            capture_output=True,
            text=True,
            timeout=core.TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"gh did not finish: {exc}"
    try:
        body = json.loads(done.stdout) if done.stdout.strip() else {}
    except json.JSONDecodeError:
        body = {}
    if done.returncode == 0:
        return body, ""
    message = body.get("message") if isinstance(body, dict) else None
    return None, str(message or (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[0])[:200]


def account_check(address: str, name: str) -> str:
    """One line on the managed account for an address: whether it exists, its Copilot seat, its licence.

    The licence is read from membership in the mailbox's organization, which the GitHub Enterprise licence
    package gives. The seat is checked only when the mailbox names an enterprise, the licence only when it
    names an organization.
    """
    profile = get_profile()
    box = profile.mailbox
    enterprise, org = (box.enterprise, box.org) if box else ("", "")
    head = f'{address} (login "{name}", guessed from the address)'
    user, err = gh_lookup(f"/users/{name}")
    if user is None:
        if err == "Not Found":
            return f"{head}: no account with this login on {profile.github.host}; the real login may differ."
        return f"{head}: could not check ({err})."
    parts = [f"account on {profile.github.host} since {str(user.get('created_at', '?'))[:10]}"]
    if enterprise:
        parts.append(seat_phrase(*gh_lookup(f"/enterprises/{enterprise}/members/{name}/copilot")))
    if org:
        parts.append(licence_phrase(org, *gh_lookup(f"/orgs/{org}/members/{name}")))
    return f"{head}: " + "; ".join(parts) + "."


def licence_phrase(org: str, member: dict | None, err: str) -> str:
    """The licence part of an account check: membership in the organization the licence gives."""
    if member is not None:
        return f"member of {org} (the GitHub Enterprise licence gives that)"
    if "not a member" in err:
        return f"not a member of {org} (GitHub Enterprise licence not delivered, or not synced yet)"
    return f"licence not checked ({err})"


def seat_phrase(seat: dict | None, err: str) -> str:
    """The Copilot seat part of an account check."""
    seats = (seat or {}).get("seats") or []
    if seats:
        first = seats[0]
        team = (first.get("assigning_team") or {}).get("slug", "?")
        signed_in = str(first.get("last_authenticated_at") or "never")[:10]
        used = str(first.get("last_activity_at") or "never")[:10]
        cancel = first.get("pending_cancellation_date")
        ending = f", cancellation pending on {cancel}" if cancel else ""
        return (
            f"Copilot {first.get('plan_type', '?')} seat since {str(first.get('created_at', '?'))[:10]} "
            f"(team {team}), last Copilot sign-in {signed_in}, last use {used}{ending}"
        )
    if seat is not None or err.startswith("No seat found"):
        return "no Copilot seat"
    return f"Copilot seat not checked ({err})"
