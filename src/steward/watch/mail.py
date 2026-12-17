import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

from steward.profile import get_profile
from steward.watch import core
from steward.watch.core import Item, MailThread, SourceError

MAILBOX_GROUP = "Support mailbox"
"""The list heading of the support mailbox's items; the inbox gives it the mail icon."""

AUTOMATED_LOCAL = re.compile(
    r"no-?reply|do-?not-?reply|notifications?|mailer-daemon|postmaster|bounces?|servicenow|alerts?\b",
    re.IGNORECASE,
)
HR_WORDS = re.compile(
    r"\b(hr|human resources|salary|salaries|payslips?|pay slips?|payroll|compensation|"
    r"mzd[ayě]|mzdov\w*|výplat\w*)\b",
    re.IGNORECASE,
)
REPLY_PREFIX = re.compile(r"^((re|fw|fwd|sv|vs|aw|vb)\s*:\s*)+", re.IGNORECASE)
MAIL_TEXT = 1500
THREAD_MAILS = 3
PAGE = 50
MAX_LISTED = 200
"""Mails one source lists per check at most, in pages of PAGE."""


@dataclass(frozen=True)
class MailRow:
    """One mail from `m365 mail list --json`."""

    ref: str
    sender: str
    subject: str
    kind: str = "mail"
    protected: bool = False


def _short_time(stamp: object) -> str:
    if not isinstance(stamp, str) or not stamp:
        return "-"
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp[:16]
    return moment.strftime("%a %H:%M")


def my_answers() -> tuple[str, ...]:
    """Whose newest mail closes a thread in the owner's own inbox: the owner's."""
    return (get_profile().owner.name,)


def mailbox_answers() -> tuple[str, ...]:
    """Whose newest mail closes a thread of the support mailbox."""
    box = get_profile().mailbox
    return box.answered_by if box else ()


def mailbox_phrase() -> str:
    """How messages name the support mailbox, for example "Support mailbox"."""
    box = get_profile().mailbox
    return f"{box.name} mailbox" if box else "support mailbox"


def thread_state(ref: str, answered_by: tuple[str, ...]) -> tuple[bool, list[str]]:
    """Whether the mail's thread is answered (its newest mail is from one of `answered_by`), and its facts."""
    thread = mail_thread(ref)
    answered = bool(thread.last_from) and any(
        thread.last_from.strip().startswith(name) for name in answered_by
    )
    return answered, thread.facts


def mail_thread(ref: str) -> MailThread:
    """The mail's thread, read once per check or command."""
    thread = core.THREAD_CACHE.get(ref)
    if thread is None:
        thread = read_thread(ref)
        core.THREAD_CACHE[ref] = thread
    return thread


def answering(kind: str) -> tuple[str, ...]:
    """Whose newest mail closes a thread of this item kind: the owner's in the inbox, else the mailbox's."""
    return my_answers() if kind == "mail" else mailbox_answers()


def read_thread(ref: str) -> MailThread:
    """Read a mail thread from structured `m365 mail thread --json` output."""
    data = core.m365_json("mail", "thread", ref)
    if not isinstance(data, list):
        raise SourceError("unexpected output from mail thread")
    if not data:
        return MailThread()
    mails = [m for m in data if isinstance(m, dict) and m.get("ref")]
    if not mails:
        return MailThread()
    last = mails[-1]
    last_sender = str(last.get("sender", ""))
    facts = [f"thread: {len(mails)} mail(s), newest {_short_time(last.get('received'))} from {last_sender}"]
    facts += [
        f"mail {m['ref']} {_short_time(m.get('received'))} from {m.get('sender', '')}: "
        f'"{core.clean(str(m.get("body", "")).splitlines(), MAIL_TEXT)}"'
        for m in mails[-THREAD_MAILS:]
    ]
    return MailThread(last_sender, facts, [str(m["ref"]) for m in mails])


def check_mailbox(since: datetime, seen: dict) -> list[Item]:
    """Mails in the support mailbox received since then whose thread is not answered yet; none without one."""
    box = get_profile().mailbox
    if box is None:
        return []
    items: list[Item] = []
    for rows in mail_pages(since, "-m", box.name):
        for row in rows:
            if row.sender.strip() in box.senders or row.ref in seen:
                continue
            answered, facts = thread_state(row.ref, box.answered_by)
            if answered:
                seen[row.ref] = core.now().isoformat()
                continue
            title = f"{row.sender}: {row.subject[: core.SUBJECT_CUT]}"
            items.append(Item(MAILBOX_GROUP, row.ref, title, "mailbox", [row.ref], facts))
    return items


def mail_pages(since: datetime, *where: str) -> Iterator[list[MailRow]]:
    """Inbox mails received since then via `m365 mail list --json`, a page at a time, newest first."""
    for offset in range(0, MAX_LISTED, PAGE):
        data = core.m365_json(
            "mail", "list", *where, "--since", core.stamp(since), "-n", str(PAGE), "--offset", str(offset)
        )
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise SourceError("unexpected output from mail list")
        items = data["items"]
        if not items:
            return
        rows = [
            MailRow(
                ref=str(entry["ref"]),
                sender=str(entry.get("sender", "")),
                subject=str(entry.get("subject", "")),
                kind=str(entry.get("kind", "mail")),
                protected=bool(entry.get("protected", False)),
            )
            for entry in items
            if isinstance(entry, dict) and entry.get("ref")
        ]
        if not rows:
            raise SourceError("unexpected output from mail list")
        yield rows
        if not data.get("has_more"):
            return


def mail_headers(ref: str) -> dict[str, str]:
    """Sender and recipients from `m365 mail read --json`; the body is never kept."""
    data = core.m365_json("mail", "read", ref)
    if not isinstance(data, dict):
        raise SourceError("unexpected output from mail read")
    sender = str(data.get("sender", ""))
    email = str(data.get("sender_email", ""))
    from_val = f"{sender} <{email}>" if email else sender
    return {"From": from_val, "To": str(data.get("to", ""))}


def automated(sender: str) -> bool:
    """Whether a "From:" value ("Name <address>") is a system, not a person, by its local part or domain."""
    match = re.search(r"<([^>]+)>\s*$", sender)
    address = (match.group(1) if match else sender).strip().lower()
    local, _, domain = address.partition("@")
    if not domain:
        return False
    domains = get_profile().mail.automated_domains
    return bool(AUTOMATED_LOCAL.search(local)) or any(
        domain == d or domain.endswith("." + d) for d in domains
    )


def to_me(to: str) -> bool:
    """Whether a "To:" value (names or addresses split by "; ") names the owner."""
    owner = get_profile().owner
    mine = (owner.name.casefold(), owner.address.casefold())
    return any(part.strip().casefold() in mine for part in to.split(";"))


def not_mine(text: str) -> bool:
    """Whether a text matches one of the profile's mail skip patterns: work that is not the owner's."""
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in get_profile().mail.skip)


def skipped_mail(sender: str, subject: str, *, kind: str = "mail", protected: bool = False) -> bool:
    """Whether a listed mail is left out before it is read."""
    profile = get_profile()
    senders = profile.mailbox.senders if profile.mailbox else ()
    if sender.strip() in (profile.owner.name, *senders) or sender.startswith("to "):
        return True
    if kind != "mail" or protected:
        return True
    text = f"{sender} {subject}"
    return bool(HR_WORDS.search(text)) or not_mine(text)


def check_mail(since: datetime, seen: dict) -> list[Item]:
    """Mails in the owner's own inbox received since then that a person wrote to them, not answered yet."""
    items: list[Item] = []
    for rows in mail_pages(since):
        for row in rows:
            if row.ref in seen:
                continue
            if skipped_mail(row.sender, row.subject, kind=row.kind, protected=row.protected):
                seen[row.ref] = core.now().isoformat()
                continue
            headers = mail_headers(row.ref)
            if automated(headers.get("From", "")) or not to_me(headers.get("To", "")):
                seen[row.ref] = core.now().isoformat()
                continue
            answered, facts = thread_state(row.ref, my_answers())
            for other in [ref for ref in mail_thread(row.ref).refs if ref != row.ref]:
                seen.setdefault(other, core.now().isoformat())
            if answered or not_mine(" ".join(facts)):
                seen[row.ref] = core.now().isoformat()
                continue
            title = f"{row.sender}: {row.subject[: core.SUBJECT_CUT]}"
            items.append(Item("Mail", row.ref, title, "mail", [row.ref], facts))
    return items


def mailbox_drafts(since: str) -> list[tuple[str, str]]:
    """(ref, subject) of the support mailbox's drafts since '7d' or 'YYYY-MM-DD HH:MM', newest first."""
    box = get_profile().mailbox
    if box is None:
        return []
    data = core.m365_json("mail", "list", "--mailbox", box.name, "--folder", "drafts", "--since", since)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return []
    return [
        (str(entry["ref"]), str(entry.get("subject", "")))
        for entry in data["items"]
        if isinstance(entry, dict) and entry.get("ref")
    ]


def thread_subject(title: str) -> str:
    """The subject of a mailbox item without sender, reply prefixes and "(N mails)", for grouping a thread."""
    subject = re.sub(r" \(\d+ mails\)$", "", title.split(": ", 1)[-1])
    return REPLY_PREFIX.sub("", subject).strip().lower()
