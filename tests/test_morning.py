import json
import stat
import subprocess
from pathlib import Path

import pytest

from steward import cli, morning
from steward.config import Settings
from steward.morning import EXIT_NEEDS_A_LOOK, Morning, m365_signed_in, refresh_arm_tokens
from steward.pim import PimError
from steward.profile import PimActivation, Profile

SIGNED_IN = json.dumps({"bearers": {"https://ic3.example": 3000, "https://outlook.example": 1200}})
ARM_TOKEN = {"target": "https://management.core.windows.net//.default", "secret": "arm-secret"}
GRAPH_TOKEN = {"target": "https://graph.microsoft.com/.default", "secret": "graph-secret"}


class Programs:
    """Fake programs: `failing` exit 1 when run quietly; interactive runs exit with `interactive`."""

    def __init__(
        self,
        failing: frozenset[str] = frozenset(),
        interactive: int = 0,
        m365: str = SIGNED_IN,
        missing: frozenset[str] = frozenset(),
    ) -> None:
        self.failing = failing
        self.interactive = interactive
        self.m365 = m365
        self.missing = missing
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = " ".join(Path(argv[0]).name if index == 0 else part for index, part in enumerate(argv))
        quiet = bool(kwargs.get("capture_output"))
        self.calls.append((command, quiet))
        if Path(argv[0]).name in self.missing:
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        if not quiet:
            return subprocess.CompletedProcess(argv, self.interactive, None, None)
        if command in self.failing:
            return subprocess.CompletedProcess(argv, 1, "", "error")
        out = {"m365 teams browser": self.m365, "gcloud config get-value account": "ann@example.com\n"}
        return subprocess.CompletedProcess(argv, 0, out.get(command, "token-never-shown"), "")


def make(
    tmp_path: Path,
    profile: Profile,
    programs: Programs,
    activated: list[str] | None = None,
    *,
    failing_pim: bool = False,
) -> Morning:

    def activate(activation: PimActivation) -> None:
        if activated is not None:
            activated.append(activation.group)
        if failing_pim:
            raise PimError("not active after 15 minutes")

    cache = tmp_path / "msal_token_cache.json"
    cache.write_text(json.dumps({"AccessToken": {"a": ARM_TOKEN, "g": GRAPH_TOKEN}, "RefreshToken": {}}))
    return Morning(profile, tmp_path / "m365", tmp_path / "agent.env", activate, cache, programs)


def test_all_fine_says_so(tmp_path: Path, profile: Profile, capsys: pytest.CaptureFixture[str]):
    programs, activated = Programs(), []
    assert make(tmp_path, profile, programs, activated).all() == 0
    out = capsys.readouterr().out
    assert "All set for today." in out
    assert "signed in as ann@example.com" in out
    assert "dropped 1 cached Resource Manager token(s)" in out
    assert "token-never-shown" not in out
    assert all(quiet for _, quiet in programs.calls)
    assert activated == [activation.group for activation in profile.pim.morning]


def test_missing_sign_ins_run_interactively(tmp_path: Path, profile: Profile):
    programs = Programs(failing=frozenset({"ssh-add -l", "gcloud auth print-access-token"}))
    assert make(tmp_path, profile, programs).all() == 0
    assert [command for command, quiet in programs.calls if not quiet] == ["ssh-add", "gcloud auth login"]


def test_failures_are_listed_and_later_steps_still_run(
    tmp_path: Path, profile: Profile, capsys: pytest.CaptureFixture[str]
):
    programs = Programs(
        failing=frozenset({"ssh-add -l", "gcloud auth print-access-token"}), interactive=1, m365="{}"
    )
    assert make(tmp_path, profile, programs, failing_pim=True).all() == EXIT_NEEDS_A_LOOK
    group = profile.pim.morning[0].group
    assert f"Needs a look: ssh key, gcloud, pim {group}, m365" in capsys.readouterr().out


def test_missing_programs_need_a_look_and_the_summary_still_prints(
    tmp_path: Path, profile: Profile, capsys: pytest.CaptureFixture[str]
):
    programs = Programs(missing=frozenset({"gcloud", "m365"}))
    morning_ = make(tmp_path, profile, programs)

    def no_az(activation: PimActivation) -> None:
        raise FileNotFoundError(2, "No such file or directory", "az")

    morning_.activate = no_az
    assert morning_.all() == EXIT_NEEDS_A_LOOK
    out = capsys.readouterr().out
    group = profile.pim.morning[0].group
    assert f"Needs a look: gcloud, pim {group}, m365" in out
    assert "not started: [Errno 2] No such file or directory" in out


def test_the_command_needs_no_servicenow_host(
    profile: Profile, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    for name in ("SNOW_INSTANCE", "STEWARD_SNOW_INSTANCE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(morning.MorningSettings, "model_config", {**Settings.model_config, "env_file": None})
    monkeypatch.setattr(morning, "pim_session", lambda client: None)
    runs: list[bool] = []

    def run_all(self: Morning, *, pim: bool = True) -> int:
        runs.append(pim)
        return 0

    monkeypatch.setattr(Morning, "all", run_all)
    assert cli.main(["morning", "--no-pim"]) == 0
    assert runs == [False]
    assert "not valid" not in capsys.readouterr().err


def test_no_pim_skips_the_activations_and_the_token_refresh(
    tmp_path: Path, profile: Profile, capsys: pytest.CaptureFixture[str]
):
    activated: list[str] = []
    assert make(tmp_path, profile, Programs(), activated).all(pim=False) == 0
    assert activated == []
    assert "Azure token refresh" not in capsys.readouterr().out


def test_the_token_refresh_drops_only_resource_manager_tokens(tmp_path: Path):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"AccessToken": {"a": ARM_TOKEN, "g": GRAPH_TOKEN}, "Account": {"x": {}}}))
    cache.chmod(0o644)
    assert refresh_arm_tokens(cache) == 1
    assert json.loads(cache.read_text()) == {"AccessToken": {"g": GRAPH_TOKEN}, "Account": {"x": {}}}
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert [path.name for path in tmp_path.iterdir()] == ["cache.json"]


def test_a_missing_token_cache_needs_a_look(tmp_path: Path, profile: Profile, capsys):
    morning = make(tmp_path, profile, Programs())
    morning.token_cache = tmp_path / "missing.json"
    assert morning.all() == EXIT_NEEDS_A_LOOK
    assert "Needs a look: azure token refresh" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("state", "problem"),
    [
        (SIGNED_IN, None),
        ("not json", "not readable: run m365 teams browser"),
        ("[]", "not readable: run m365 teams browser"),
        (json.dumps({"bearers": {"https://other": 10}}), "signed out: open the Teams browser and sign in"),
        (
            json.dumps({"bearers": {"https://graph.example": 0}}),
            "signed out: open the Teams browser and sign in",
        ),
    ],
)
def test_the_m365_browser_state_is_read(state: str, problem: str | None):
    assert m365_signed_in(state) == problem
