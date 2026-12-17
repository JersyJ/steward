import subprocess
from pathlib import Path

import pytest

from steward import cli, doctor
from steward.brain import init
from steward.config import PROJECT_DIR, Settings
from steward.doctor import Check, Doctor, report
from steward.profile import PROFILE_ENV, Profile, get_profile
from steward.setup import WANTS_DIR, plan, setup, unit_name


def which_all(name: str) -> str | None:
    return None if name == "snow" else f"/usr/bin/{name}"


class Gh:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, "token: secret-scopes", "")


def daemon_settings(tmp_path: Path) -> Settings:
    return Settings(
        snow_instance="snow.example.com",
        claude=tmp_path / "missing-claude",
        copilot=tmp_path / "missing-copilot",
        m365=tmp_path / "missing-m365",
        snow=tmp_path / "missing-snow",
    )


def done(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, 0, "", "")


def with_token(profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Profile:
    """Point the test profile's `[steward].token_file` at a real readable token file."""
    token_file = tmp_path / "work.token"
    token_file.write_text("tok-secret-value\n")
    pfile = Path(monkeypatch.setenv.__self__ if False else tmp_path / "profile-ready.toml")
    base = (PROJECT_DIR / "profile.example.toml").read_text()
    base = base.replace('path = "~/brain"', f'path = "{profile.brain.path}"')
    base = base.replace('token_file = "~/.config/steward/work.token"', f'token_file = "{token_file}"')
    pfile.write_text(base)
    monkeypatch.setenv(PROFILE_ENV, str(pfile))
    get_profile.cache_clear()
    return get_profile()


def ready(profile: Profile, tmp_path: Path) -> Path:
    """A brain and a home folder with every link in place and steward@<id>.service enabled."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "steward").symlink_to(PROJECT_DIR)
    init(profile.brain.path, home=tmp_path, run=done)
    setup(plan(home, profile.brain.path), apply=True, steward_id=profile.steward.id, run=done)
    user = home / ".config/systemd/user"
    unit = unit_name(profile.steward.id)
    (user / WANTS_DIR).mkdir(parents=True, exist_ok=True)
    (user / WANTS_DIR / unit).symlink_to(user / "steward@.service")
    return home


def make(tmp_path: Path, home: Path, gh: Gh | None = None, settings: Settings | None = None) -> Doctor:
    return Doctor(home, which_all, gh or Gh(), lambda: settings or daemon_settings(tmp_path))


def results(checks: list[Check]) -> dict[str, str]:
    return {check.name: check.result for check in checks}


def test_doctor_passes_when_ready_and_fails_on_missing_pieces(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    profile = with_token(profile, tmp_path, monkeypatch)
    gh = Gh()
    home = ready(profile, tmp_path)
    capsys.readouterr()
    checks = make(tmp_path, home, gh).checks()
    assert results(checks)["profile"] == "ok" and results(checks)["inbox connection"] == "ok"
    assert results(checks)["snow"] == "missing"
    assert report(checks) == 0 and "secret-scopes" not in capsys.readouterr().out

    # Removing link, unit enablement, and gh auth reports FAILED
    (home / ".claude/CLAUDE.md").unlink()
    (home / ".config/systemd/user" / WANTS_DIR / unit_name(profile.steward.id)).unlink()
    failed = {
        c.name
        for c in Doctor(home, lambda _: None, Gh(returncode=1), lambda: daemon_settings(tmp_path)).checks()
        if c.result == "FAILED"
    }
    assert {"copilot", "gh signed in (github.com)", "assistant links", "systemd units"} <= failed


def test_doctor_reports_missing_profile_and_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv(PROFILE_ENV, str(tmp_path / "none.toml"))
    get_profile.cache_clear()
    home = tmp_path / "home"
    checks = make(tmp_path, home, Gh()).checks()
    assert checks[0].result == "FAILED" and report(checks) == 1
    assert not home.exists()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(doctor.Doctor, "checks", lambda self: [Check("x", self.home == home, "")])
    assert cli.main(["doctor"]) == 0 and not home.exists()
