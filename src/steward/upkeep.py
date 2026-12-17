import hashlib
import logging
import os
import shutil
import subprocess
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from steward.config import Settings
from steward.db import LocalDB
from steward.inbox.models import NoticeKind
from steward.probe import PROBE_FOLDER, RunRefused, probe, probe_passed, save_probe
from steward.runner import Runner, installed_version, ssh_agent
from steward.tools import Mode

HOUR = 3600.0
DAY = 24 * HOUR

CHECK_EVERY = 10 * 60.0
"""Seconds between two checks of the signing key and the CLI versions."""

PROBE_RETRY = HOUR
"""Seconds before a failed automatic probe of the same runner and version is tried again."""

HOUSEKEEPING_EVERY = DAY
"""Seconds between two housekeeping rounds; the first runs when the daemon starts."""

WORK_FOLDER_AGE = 30 * DAY
"""Seconds after its last change that a work run's folder is deleted, unless an open item refers to it."""

COPILOT_SESSION_AGE = 30 * DAY
"""Seconds after its last change that a Copilot session of the steward is deleted."""

SENT_LOG_AGE = 90 * DAY
"""Seconds an entry of `sent_log` is kept (at least 30 days for Teams self-post filtering)."""

SESSION_STATE = "session-state"
"""The folder in Copilot's home that holds one folder per session."""

STEWARD_SESSION_VERSION = 5
"""The UUID version of the steward's item sessions (`session_id`). Copilot gives its own sessions version 4
ids, so only version 5 folders are the steward's; the other sessions in the folder are the owner's."""

SSH_ADD = "ssh-add"
SSH_ADD_TIMEOUT = 10.0

SIGNING_KEY = "ssh-agent"
"""The key of the signing key's notice."""

SIGNING_KEY_MISSING = "Signing key not loaded: open a shell, or run . ~/.ssh/agent.env && ssh-add"

NOTICE_ID_LENGTH = 16

log = logging.getLogger(__name__)


def notice_id(key: str) -> str:
    """A stable notice id for one of the worker's own problems, in the form the inbox takes."""
    return hashlib.sha256(f"steward-worker:{key}".encode()).hexdigest()[:NOTICE_ID_LENGTH]


@dataclass(frozen=True)
class Notice:
    """A problem the worker found on the laptop, shown above the inbox's list like Steward Watch's notices.

    Attributes:
        id: Stable while the problem lasts, so a dismissed notice stays dismissed.
        at: When the problem was first seen.
        text: What is wrong and what to do.
    """

    id: str
    at: datetime
    text: str

    def entry(self) -> dict:
        """The notice in the shape of a Steward Watch notice in notices.json."""
        return {"id": self.id, "at": self.at.isoformat(), "kind": NoticeKind.PROBLEM.value, "text": self.text}


@dataclass(frozen=True)
class ProbeTarget:
    """A runner the worker uses and the modes it runs it in."""

    runner: Runner
    modes: tuple[Mode, ...]


@dataclass(frozen=True)
class ProbeAttempt:
    """The last automatic probe of a runner in one mode: its version, when it ended, and whether it passed."""

    version: str
    at: float
    passed: bool


@dataclass(frozen=True)
class Removed:
    """What one housekeeping round removed, by kind."""

    work_folders: int = 0
    copilot_sessions: int = 0
    sent_rows: int = 0


def probe_targets(runner: Runner, claude: Runner) -> list[ProbeTarget]:
    """The runners and modes the worker uses.

    `runner` makes the read-mode runs (planning, Investigate, notes, alerts), and Claude Code the work runs
    of @ai requests.
    """
    if runner.name == claude.name:
        return [ProbeTarget(claude, (Mode.READ, Mode.WORK))]
    return [ProbeTarget(runner, (Mode.READ,)), ProbeTarget(claude, (Mode.WORK,))]


def signing_key_loaded(agent_env: Path) -> bool:
    """Whether the SSH agent named in `agent_env` runs and holds a key, by `ssh-add -l` against its socket."""
    socket = ssh_agent(agent_env).get("SSH_AUTH_SOCK")
    if socket is None:
        return False
    try:
        done = subprocess.run(
            [SSH_ADD, "-l"],
            env={**os.environ, "SSH_AUTH_SOCK": socket},
            capture_output=True,
            timeout=SSH_ADD_TIMEOUT,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


def last_change(path: Path) -> float:
    """The newest modification time of `path` and everything under it, symlinks not followed."""
    newest = path.lstat().st_mtime
    for folder, folders, files in os.walk(path):
        for name in (*folders, *files):
            try:
                newest = max(newest, (Path(folder) / name).lstat().st_mtime)
            except OSError:
                continue
    return newest


class Upkeep:
    """The worker's own upkeep: the signing key, automatic probes after a CLI update, and housekeeping.

    `tick` does all three and is meant for a background thread; `due` says when the next tick is due.
    Problems become notices, which the worker sends with Steward Watch's.
    """

    def __init__(
        self,
        settings: Settings,
        targets: list[ProbeTarget],
        clock: Callable[[], float],
        kept_folders: Callable[[], set[Path]],
    ) -> None:
        """Watch `targets`; `kept_folders` gives the work folders that open items still refer to."""
        self.settings = settings
        self.targets = targets
        self.clock = clock
        self.kept_folders = kept_folders
        self._lock = threading.Lock()
        self._notices: dict[str, Notice] = {}
        self._attempts: dict[str, ProbeAttempt] = {}
        self._last_tick: float | None = None
        self._last_housekeeping: float | None = None
        self._signing = False

    def due(self) -> bool:
        """Whether the next tick is due: at the first call, then every CHECK_EVERY seconds."""
        now = self.clock()
        if self._last_tick is not None and now - self._last_tick < CHECK_EVERY:
            return False
        self._last_tick = now
        return True

    def tick(self) -> None:
        """Check the signing key and the CLI versions, and keep house once a day; failures are logged."""
        for step in (self.check_signing, self.check_probes, self._housekeeping_if_due):
            try:
                step()
            except Exception:
                log.exception("upkeep step %s failed", step.__name__)

    def notices(self) -> list[dict]:
        """The worker's open problems, newest first, in the shape of Steward Watch's notices."""
        with self._lock:
            notices = sorted(self._notices.values(), key=lambda notice: notice.at, reverse=True)
        return [notice.entry() for notice in notices]

    def _raise(self, key: str, text: str, ident: str = "") -> None:
        """Show the problem `key` with `text` under the notice id of `ident` (default: `key`).

        It keeps its first time while the text stays the same.
        """
        with self._lock:
            known = self._notices.get(key)
            if known is None or known.text != text:
                at = datetime.fromtimestamp(self.clock(), UTC).astimezone()
                self._notices[key] = Notice(notice_id(ident or key), at, text)

    def _clear(self, key: str) -> None:
        """Stop showing the problem `key`."""
        with self._lock:
            self._notices.pop(key, None)

    def check_signing(self) -> bool:
        """Check that the SSH agent holds the signing key, and show or clear the notice; whether it does."""
        self._signing = signing_key_loaded(self.settings.ssh_agent_env)
        if self._signing:
            self._clear(SIGNING_KEY)
        else:
            self._raise(SIGNING_KEY, SIGNING_KEY_MISSING)
        return self._signing

    def require_signing(self) -> None:
        """Check the signing key before a run that commits.

        Raises:
            RunRefused: The key is not loaded, so the run's commits could not be signed.
        """
        if not self.check_signing():
            raise RunRefused(SIGNING_KEY_MISSING)

    def check_probes(self) -> None:
        """Probe each runner and mode the daemon uses whose installed version has not passed the probe.

        A runner, mode and version is probed at most once while it passes, and after a failure again no
        sooner than PROBE_RETRY seconds later. A work-mode probe waits while the signing key is not loaded,
        since its signed commit would fail.
        """
        db_path = self.settings.db_path
        for target in self.targets:
            runner = target.runner
            version = installed_version(runner)
            if not version:
                continue
            for mode in target.modes:
                key = f"probe:{runner.name}:{mode}"
                attempt = self._attempts.get(key)
                if attempt is not None and attempt.version != version:
                    self._clear(key)
                if probe_passed(db_path, runner, mode, version):
                    self._clear(key)
                elif (
                    attempt is not None
                    and attempt.version == version
                    and (attempt.passed or self.clock() - attempt.at < PROBE_RETRY)
                ):
                    continue
                elif mode is Mode.WORK and not self._signing:
                    log.info("the automatic probe of %s %s waits for the signing key", runner.name, version)
                else:
                    self._probe(runner, mode, version, key)

    def _probe(self, runner: Runner, mode: Mode, version: str, key: str) -> None:
        """Probe `runner` in `mode`, record it as `steward probe` does, and show or clear the notice."""
        log.info("automatic probe of %s %s in %s mode", runner.name, version, mode)
        try:
            report = probe(runner, mode)
            save_probe(self.settings.db_path, report)
            problems = report.problems
        except Exception as problem:
            log.exception("the automatic probe of %s in %s mode failed", runner.name, mode)
            problems = (f"The probe failed to run: {type(problem).__name__}",)
        self._attempts[key] = ProbeAttempt(version, self.clock(), not problems)
        if problems:
            log.warning("the automatic probe of %s %s in %s mode failed", runner.name, version, mode)
            checks = "\n".join(f"- {line}" for line in problems)
            text = (
                f"Automatic probe failed: {runner.name} {version} in {mode} mode; its {mode} runs stay "
                f"refused.\n{checks}"
            )
            self._raise(key, text, f"{key}:{version}")
        else:
            log.info("the automatic probe of %s %s in %s mode passed", runner.name, version, mode)
            self._clear(key)

    def _housekeeping_if_due(self) -> None:
        """Keep house at the first tick, then every HOUSEKEEPING_EVERY seconds."""
        now = self.clock()
        if self._last_housekeeping is not None and now - self._last_housekeeping < HOUSEKEEPING_EVERY:
            return
        self._last_housekeeping = now
        self.housekeeping()

    def housekeeping(self) -> Removed:
        """Delete old work folders, steward Copilot sessions, and old SQLite sent_log rows; log the counts."""
        now = self.clock()
        db_path = self.settings.db_path
        sent_rows = LocalDB(db_path).prune_sent_log(_moment(now - SENT_LOG_AGE)) if db_path.exists() else 0
        removed = Removed(
            work_folders=self._prune_work_folders(now),
            copilot_sessions=self._prune_copilot_sessions(now),
            sent_rows=sent_rows,
        )
        log.info(
            "housekeeping removed %d work folders, %d Copilot sessions, %d sent_log rows",
            removed.work_folders,
            removed.copilot_sessions,
            removed.sent_rows,
        )
        return removed

    def _prune_work_folders(self, now: float) -> int:
        """Delete the work runs' folders unchanged for WORK_FOLDER_AGE, except the probe's and kept ones."""
        root = self.settings.work_root
        if not root.is_dir():
            return 0
        kept = {folder.resolve() for folder in self.kept_folders()}
        folders = [
            folder
            for folder in root.iterdir()
            if folder.name != PROBE_FOLDER and folder.is_dir() and not folder.is_symlink()
        ]
        return sum(
            _delete(folder)
            for folder in folders
            if folder.resolve() not in kept and now - last_change(folder) > WORK_FOLDER_AGE
        )

    def _prune_copilot_sessions(self, now: float) -> int:
        """Delete the steward's Copilot sessions unchanged for COPILOT_SESSION_AGE; the owner's own stay."""
        root = self.settings.copilot_home / SESSION_STATE
        if not root.is_dir():
            return 0
        sessions = [
            folder
            for folder in root.iterdir()
            if _steward_session(folder.name) and folder.is_dir() and not folder.is_symlink()
        ]
        return sum(_delete(folder) for folder in sessions if now - last_change(folder) > COPILOT_SESSION_AGE)


def _steward_session(name: str) -> bool:
    """Whether a Copilot session folder's name is a session id of the steward's items."""
    try:
        session = uuid.UUID(name)
    except ValueError:
        return False
    return str(session) == name and session.version == STEWARD_SESSION_VERSION


def _moment(timestamp: float) -> datetime:
    """A Unix time as an aware datetime."""
    return datetime.fromtimestamp(timestamp, UTC)


def _delete(folder: Path) -> int:
    """Delete `folder` with its contents; 1 when it is gone, 0 when it could not be deleted."""
    try:
        shutil.rmtree(folder)
    except OSError:
        log.warning("could not delete %s", folder, exc_info=True)
        return 0
    return 1
