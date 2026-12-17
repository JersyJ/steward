import os
import socket
import stat
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from steward import upkeep as upkeep_module
from steward.config import Settings
from steward.db import LocalDB
from steward.probe import PROBE_FOLDER, ProbeReport, RunRefused, fingerprint, probe_passed, probed_version
from steward.runner import ClaudeRunner, CopilotRunner, Runner
from steward.tools import Mode
from steward.upkeep import (
    COPILOT_SESSION_AGE,
    DAY,
    HOUR,
    PROBE_RETRY,
    SENT_LOG_AGE,
    SESSION_STATE,
    SIGNING_KEY_MISSING,
    WORK_FOLDER_AGE,
    Upkeep,
    probe_targets,
    signing_key_loaded,
)

NOW = 1_797_323_400.0
OFFSET = timezone(timedelta(hours=1))


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


class Probes:
    """A fake probe: records each call and passes, or fails with `problems`."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Mode, str]] = []
        self.problems: tuple[str, ...] = ()
        self.version = "1.0.0"

    def __call__(self, runner: Runner, mode: Mode) -> ProbeReport:
        self.calls.append((runner.name, mode, self.version))
        return ProbeReport(runner.name, mode, self.version, fingerprint(runner, mode), self.problems)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> Probes:
    fake = Probes()
    monkeypatch.setattr(upkeep_module, "probe", fake)
    monkeypatch.setattr(upkeep_module, "installed_version", lambda runner: fake.version)
    monkeypatch.setattr(upkeep_module, "signing_key_loaded", lambda agent_env: True)
    return fake


def make_upkeep(settings: Settings, clock: Clock, kept: set[Path] | None = None) -> Upkeep:
    targets = probe_targets(CopilotRunner(settings), ClaudeRunner(settings))
    return Upkeep(settings, targets, clock, lambda: kept or set())


def passed(settings: Settings, runner: Runner, mode: Mode, version: str = "1.0.0") -> bool:
    return probe_passed(settings.db_path, runner, mode, version)


class TestAutomaticProbe:
    def test_probes_on_new_version_retries_failures_and_waits_for_signing_key(
        self, settings, clock, probes, monkeypatch
    ):
        monkeypatch.setattr("steward.probe.installed_version", lambda runner: "1.0.0")
        monkeypatch.setattr(upkeep_module, "signing_key_loaded", lambda agent_env: False)
        probes.problems = ("The CLI did not refuse a fetch outside the web domains.",)
        upkeep = make_upkeep(settings, clock)
        upkeep.tick()
        # Only read probe ran while signing key missing; failure keeps RunRefused
        assert probes.calls == [("copilot", Mode.READ, "1.0.0")]
        with pytest.raises(RunRefused):
            probed_version(CopilotRunner(settings), Mode.READ)
        assert any("Automatic probe failed" in n["text"] for n in upkeep.notices())

        # Retries after PROBE_RETRY and runs work probe once signing key is loaded
        monkeypatch.setattr(upkeep_module, "signing_key_loaded", lambda agent_env: True)
        probes.problems = ()
        clock.now += PROBE_RETRY + 1
        upkeep.tick()
        assert passed(settings, CopilotRunner(settings), Mode.READ)
        assert passed(settings, ClaudeRunner(settings), Mode.WORK)
        assert upkeep.notices() == []

        # Passing version is not re-probed until CLI version changes
        count = len(probes.calls)
        clock.now += 2 * HOUR
        upkeep.tick()
        assert len(probes.calls) == count
        probes.version = "1.0.1"
        upkeep.tick()
        assert len(probes.calls) == count + 2


class TestSigningKey:
    def test_ssh_add_and_notice_lifecycle(self, settings, clock, tmp_path: Path, monkeypatch):
        program = tmp_path / "bin" / "ssh-add"
        program.parent.mkdir()
        sock_path = tmp_path / "a.sock"
        monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
        agent_env = tmp_path / "agent.env"
        assert signing_key_loaded(agent_env) is False
        with socket.socket(socket.AF_UNIX) as listening:
            listening.bind(str(sock_path))
            agent_env.write_text(f"SSH_AUTH_SOCK={sock_path}; export SSH_AUTH_SOCK;\n")
            for code, expected in ((0, True), (1, False), (2, False)):
                program.write_text(f'#!/bin/sh\n[ -S "$SSH_AUTH_SOCK" ] || exit 2\nexit {code}\n')
                program.chmod(0o755)
                assert signing_key_loaded(agent_env) is expected

        upkeep = make_upkeep(settings, clock)
        monkeypatch.setattr(upkeep_module, "signing_key_loaded", lambda _: False)
        assert upkeep.check_signing() is False
        assert upkeep.notices()[0]["text"] == SIGNING_KEY_MISSING
        with pytest.raises(RunRefused, match="Signing key not loaded"):
            upkeep.require_signing()
        monkeypatch.setattr(upkeep_module, "signing_key_loaded", lambda _: True)
        upkeep.require_signing()
        assert upkeep.notices() == []


def age(path: Path, seconds: float) -> None:
    for folder, folders, files in os.walk(path):
        for name in [*folders, *files]:
            os.utime(Path(folder) / name, (NOW - seconds, NOW - seconds))
    os.utime(path, (NOW - seconds, NOW - seconds))


def folder_with_file(path: Path, seconds: float) -> Path:
    (path / "sub").mkdir(parents=True)
    (path / "sub" / "file.txt").write_text("x")
    age(path, seconds)
    return path


class TestHousekeeping:
    def test_prunes_old_work_folders_sessions_and_sent_log_while_keeping_active(self, settings, clock):
        root = settings.work_root
        old = folder_with_file(root / "p-OLD", WORK_FOLDER_AGE + DAY)
        kept = folder_with_file(root / "p-KEPT", WORK_FOLDER_AGE + DAY)
        recent = folder_with_file(root / "p-NEW", WORK_FOLDER_AGE - DAY)
        probe_dir = folder_with_file(root / PROBE_FOLDER, WORK_FOLDER_AGE + DAY)

        sess_root = settings.copilot_home / SESSION_STATE
        steward_old = folder_with_file(
            sess_root / str(uuid.uuid5(uuid.NAMESPACE_URL, "a")), COPILOT_SESSION_AGE + DAY
        )
        own_old = folder_with_file(sess_root / str(uuid.uuid4()), COPILOT_SESSION_AGE + DAY)

        db = LocalDB(settings.db_path)
        old_ts = datetime.fromtimestamp(NOW - SENT_LOG_AGE - DAY, UTC).astimezone(OFFSET).isoformat()
        recent_ts = datetime.fromtimestamp(NOW - HOUR, UTC).astimezone(OFFSET).isoformat()
        db.log_sent(sent_at=old_ts, kind="teams_send", text="old", normalized_text="old", outcome="done")
        db.log_sent(sent_at=recent_ts, kind="teams_send", text="new", normalized_text="new", outcome="done")

        removed = make_upkeep(settings, clock, kept={kept}).housekeeping()
        assert (removed.work_folders, removed.copilot_sessions, removed.sent_rows) == (1, 1, 1)
        assert not old.exists() and kept.exists() and recent.exists() and probe_dir.exists()
        assert not steward_old.exists() and own_old.exists()
        assert [row["text"] for row in db.sent_log_entries()] == ["new"]
        assert stat.S_IMODE(settings.db_path.stat().st_mode) == 0o600
