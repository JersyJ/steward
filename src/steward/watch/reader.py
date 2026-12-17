import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from steward.db import LocalDB
from steward.watch import commands, core, render, state
from steward.watch.core import Item, SpanError

SNOOZE_FOR = "2h"
"""The snooze span of a press that names none."""

DONE_PREFIXES = ("Recorded", "Snoozed")
"""How Steward Watch starts its answer when it changed something; anything else is a refusal."""

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class OpenItem:
    """A Steward Watch item that is still open."""

    entry: dict
    number: int

    @property
    def id(self) -> str:
        """Item id (`YYYY-MM-DDTHH:MM#N`)."""
        return self.entry["id"]

    @property
    def kind(self) -> str:
        """Item kind (`mailbox`, `mail`, `mention`, `chat`, `alert`, `request`, ...)."""
        return self.entry.get("kind", "")

    @property
    def group(self) -> str:
        """Display group heading (e.g. `Teams`, `Mail`)."""
        return self.entry.get("group", "")

    @property
    def title(self) -> str:
        """One-line title."""
        return self.entry.get("title", "")

    @property
    def refs(self) -> list[str]:
        """Item refs (`m:`, `c:`, `p:`, ticket, or URL)."""
        return [str(ref) for ref in self.entry.get("refs", [])]

    @property
    def facts(self) -> list[str]:
        """Untrusted source facts for planning."""
        return [str(fact) for fact in self.entry.get("facts", [])]

    @property
    def details(self) -> list[str]:
        """Extra alert/bundle detail lines."""
        return [str(detail) for detail in self.entry.get("details", [])]


@dataclass(frozen=True)
class Report:
    """Result of an ignore/snooze command (`ok`, human `text`)."""

    ok: bool
    text: str


class StewardWatch:
    """Laptop Steward Watch facade backed by the local SQLite WAL store."""

    def __init__(self, m365: Path, db: LocalDB | None = None) -> None:
        """Configure `m365` path and optional explicit `LocalDB`."""
        core.configure(m365)
        self._db = db

    @property
    def db(self) -> LocalDB:
        """Local SQLite WAL store."""
        return self._db or state.local_db()

    def open_items(self) -> list[OpenItem]:
        """Today's open, unanswered items in one snapshot."""
        return [OpenItem(entry, number) for entry, number in self.db.load_open_items()]

    def known_ids(self) -> set[str]:
        """Ids of all retained items."""
        return self.db.known_item_ids()

    def notices(self) -> list[dict]:
        """Saved notices, newest first."""
        return self.db.load_notices()

    def last_check(self) -> datetime | None:
        """Timestamp of the last finished check in local offset, or None."""
        raw = self.db.heartbeat()
        if not raw:
            return None
        try:
            checked = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return checked.astimezone() if checked.tzinfo is not None else None

    def describe(self, item: OpenItem) -> str:
        """Format `item` inside UNTRUSTED markers for a model prompt."""
        return render.untrusted([{**item.entry, "n": item.number}])

    def context(self, items: list[OpenItem]) -> str:
        """Read-only context gathered for planning `items`, or '' on failure."""
        core.clear_caches()
        watched = [
            Item(
                group=item.group,
                key=(item.entry.get("keys") or [item.id])[0],
                title=item.title,
                kind=item.kind,
                refs=item.refs,
                facts=item.facts,
            )
            for item in items
        ]
        try:
            return render.context_block(watched, {})
        except Exception:
            log.warning("Steward Watch context failed; planning without it", exc_info=True)
            return ""

    def ignore(self, item: OpenItem) -> Report:
        """Mark `item` done and delete its unsent drafts."""
        return self._command(lambda: commands.record([item.id], {"answer": "done"}, db=self.db))

    def snooze(self, item: OpenItem, span: str) -> Report:
        """Snooze `item` for `span`."""
        return self._command(lambda: commands.snooze(item.id, span, db=self.db))

    @staticmethod
    def _command(command: Callable[[], str]) -> Report:
        core.clear_caches()
        try:
            text = command().strip()
        except core.BadState as exc:
            return Report(False, f"Steward Watch state problem: {exc}")
        except SpanError as exc:
            return Report(False, str(exc))
        except Exception as exc:
            log.warning("Steward Watch command failed", exc_info=True)
            return Report(False, f"Steward Watch failed: {type(exc).__name__}: {exc}")
        return Report(text.startswith(DONE_PREFIXES), text)
