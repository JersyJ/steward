import subprocess
from pathlib import Path

import pytest

from steward import cli
from steward.brain import init
from steward.profile import Profile
from steward.setup import UNITS, State, plan, setup, unit_name

UNIT_FILES = ("steward@.service",)


class Systemctl:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, "", "")


@pytest.fixture
def brain(tmp_path: Path) -> Path:
    folder = tmp_path / "brain"
    init(folder, home=tmp_path, run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "", ""))
    (folder / "skills/review").mkdir()
    (folder / "skills/review/SKILL.md").write_text("---\nname: review\n---\n")
    (folder / "skills/__pycache__").mkdir()
    return folder


def test_setup_dry_run_apply_idempotent_and_conflict_safe(
    tmp_path: Path, brain: Path, capsys: pytest.CaptureFixture[str]
):
    home = tmp_path / "home"
    sc = Systemctl()
    assert setup(plan(home, brain), apply=False, steward_id="work", run=sc) == 0
    assert not home.exists() and sc.calls == []

    # Existing user file and conflicting unit symlink are never overwritten; systemctl skips on unit conflict
    own = home / ".claude/CLAUDE.md"
    own.parent.mkdir(parents=True)
    own.write_text("my own rules")
    unit = home / ".config/systemd/user/steward@.service"
    unit.parent.mkdir(parents=True)
    unit.symlink_to(tmp_path / "elsewhere")
    assert setup(plan(home, brain), apply=True, steward_id="work", run=sc) == 1
    assert own.read_text() == "my own rules" and unit.readlink() == tmp_path / "elsewhere" and sc.calls == []
    own.unlink()
    unit.unlink()

    # Clean apply creates all links and enables steward@work.service; second run is idempotent
    assert setup(plan(home, brain), apply=True, steward_id="work", run=sc) == 0
    assert all(link.state is State.DONE for link in plan(home, brain))
    assert sc.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", unit_name("work")],
    ]
    capsys.readouterr()
    assert setup(plan(home, brain), apply=True, steward_id="work", run=Systemctl()) == 0
    assert "linked" not in capsys.readouterr().out


def test_setup_cli_checks_checkout_and_systemd_template(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    assert cli.main(["setup"]) == cli.EXIT_USAGE
    init(profile.brain.path, home=tmp_path, run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0))
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert cli.main(["setup", "--yes"]) == cli.EXIT_USAGE
    assert "this checkout is" in capsys.readouterr().err
    template = (UNITS / "steward@.service").read_text()
    assert "/home/" not in template
    assert (
        "ExecStart=%h/.local/bin/uv run --project %h/steward steward --profile %h/.config/steward/%i.toml run"
        in template
    )
