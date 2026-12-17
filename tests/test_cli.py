import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from steward import cli
from steward.db import LocalDB, ProbeEntry
from steward.inbox.accounts import hash_token
from steward.inbox.models import ITEM_ID
from steward.probe import ProbeReport
from steward.profile import get_profile
from steward.tools import Mode

WINDOWS_HANDLER = Path(__file__).parents[1] / "deploy/windows/steward-url.ps1"
POWERSHELL = shutil.which("powershell.exe")
LAUNCH = "Start-Process -FilePath 'wt.exe' -ArgumentList"


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SNOW_INSTANCE", "snow.example.com")
    monkeypatch.setenv("STEWARD_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("STEWARD_COPILOT_HOME", str(tmp_path / "copilot"))
    cli.get_settings.cache_clear()
    return tmp_path / "state" / "steward.db"


def fake_probe(failing: set[tuple[str, Mode]]):
    def probe(runner, mode):
        problems = ("broken",) if (runner.name, mode) in failing else ()
        return ProbeReport(runner.name, mode, "1.0", "f", problems)

    return probe


def test_all_pass(environment: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setattr(cli, "probe", fake_probe(set()))
    assert cli.main(["probe"]) == 0
    db = LocalDB(environment)
    for mode in ("read", "work"):
        assert db.get_probe("copilot", mode) == ProbeEntry("1.0", "f")
    assert capsys.readouterr().out.count("passed") == 2


def test_one_failure_fails_and_keeps_going(environment: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli, "probe", fake_probe({("copilot", Mode.READ)}))
    assert cli.main(["probe"]) == cli.EXIT_FAILED
    db = LocalDB(environment)
    assert db.get_probe("copilot", "read") is None
    assert db.get_probe("copilot", "work") == ProbeEntry("1.0", "f")


def test_selected_runner_and_mode(environment: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli, "probe", fake_probe(set()))
    assert cli.main(["probe", "--runner", "claude", "--mode", "work"]) == 0
    db = LocalDB(environment)
    assert db.get_probe("claude", "work") == ProbeEntry("1.0", "f")
    assert db.get_probe("copilot", "read") is None


def test_invalid_setting_is_reported(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setenv("STEWARD_TIMEOUT", "0")
    cli.get_settings.cache_clear()
    assert cli.main(["probe"]) == cli.EXIT_USAGE
    assert "timeout" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["run"], ["continue", "2026-12-15T09:30#7"]])
def test_a_broken_profile_stops_run_and_continue(
    environment: Path, example_profile: Path, capsys: pytest.CaptureFixture[str], command: list[str]
):
    example_profile.write_text("[owner]\n")
    get_profile.cache_clear()
    assert cli.main(command) == cli.EXIT_USAGE
    assert "is not valid" in capsys.readouterr().err


def test_make_token_prints_matching_token_and_hash(capsys: pytest.CaptureFixture[str]):
    assert cli.main(["make-token"]) == 0
    lines = capsys.readouterr().out.splitlines()
    raw = lines[0].split(": ", 1)[1].strip()
    digest = lines[1].split(":", 1)[1].strip()
    assert hash_token(raw) == digest


def test_profile_flag_selects_profile_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    custom = tmp_path / "custom.toml"
    custom.write_text('[owner]\nname = "Custom User"\nshort_name = "Custom"\naddress = "c@example.com"\n')
    assert cli.main(["--profile", str(custom), "watch", "mutes"]) == 0
    assert get_profile().owner.short_name == "Custom"
    assert "Mutes: none" in capsys.readouterr().out


def test_link_validation():
    for url in (
        "steward://continue?steward=work&item=2026-12-15T09%3A30%237",
        "steward://continue?steward=work&item=2026-12-15T09:30%237",
        "steward://continue/?steward=work&item=2026-12-15T09%3A30%237/",
        "steward://continue?steward=work&item=2026-12-15T09:30#7",
    ):
        assert cli.link_target(url) == ("work", "2026-12-15T09:30#7"), url
    for bad in (
        "",
        "2026-12-15T09:30#7",
        "steward://continue?item=2026-12-15T09%3A30%237",
        "steward://continue?steward=BAD&item=2026-12-15T09%3A30%237",
        "steward://continue?steward=work&item=2026-12-15T09%3A30%237%0A",
        "steward://continue?steward=work&item=2026-12-15T09%3A30%237;new-tab",
        "steward://continue?steward=work&item=2026-12-15T09%3A30%237%22%20-x",
        "steward://continue?steward=work&item=2026-12-15T09%3A30%237&item=2026-12-15T09%3A30%238",
        "steward://continue?steward=work&item=$(id)",
        "steward://investigate?steward=work&item=2026-12-15T09%3A30%237",
        "STEWARD://CONTINUE?steward=work&item=2026-12-15T09%3A30%237",
        "https://continue?steward=work&item=2026-12-15T09%3A30%237",
    ):
        assert cli.link_target(bad) is None, bad


def test_open_runs_continue_and_refuses_bad_links(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(cli.os, "execv", lambda program, argv: calls.append((program, argv)))
    monkeypatch.setattr(cli.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_shell="/usr/bin/zsh"))
    assert cli.main(["open", "steward://continue?steward=work&item=$(id)"]) == cli.EXIT_USAGE
    assert calls == [] and "Not a valid steward://continue" in capsys.readouterr().err
    assert cli.main(["open", "steward://continue?steward=work&item=2026-12-15T09%3A30%237"]) == 0
    assert calls == [
        (
            "/usr/bin/zsh",
            [
                "/usr/bin/zsh",
                "-l",
                "-i",
                "-c",
                cli.LOGIN_HOP,
                cli.sys.executable,
                "work",
                "2026-12-15T09:30#7",
            ],
        )
    ]


def test_login_hop_passes_steward_and_item_id_as_data(tmp_path: Path):
    program = tmp_path / "program"
    program.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    program.chmod(0o755)
    run = subprocess.run(
        ["/bin/sh", "-c", cli.LOGIN_HOP, str(program), "work", "2026-12-15T09:30#7"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout.splitlines() == [
        "-m",
        "steward.cli",
        "continue",
        "--steward",
        "work",
        "2026-12-15T09:30#7",
    ]


def test_windows_handler_uses_the_item_id_pattern():
    assert ITEM_ID in WINDOWS_HANDLER.read_text()


@pytest.mark.skipif(POWERSHELL is None, reason="Windows PowerShell is not reachable")
def test_windows_handler_opens_only_valid_items(tmp_path: Path):
    source = WINDOWS_HANDLER.read_text()
    assert LAUNCH in source
    script = tmp_path / "steward-url.ps1"
    script.write_text(
        source.replace("@DISTRO@", "Distro")
        .replace("@STEWARD@", "/home/user/steward/.venv/bin/steward")
        .replace(LAUNCH, "Write-Output -InputObject")
    )
    win_path = subprocess.run(
        ["wslpath", "-w", str(script)], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert POWERSHELL is not None
    base = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", win_path]
    ok = subprocess.run(
        [*base, "steward://continue?steward=work&item=2026-12-15T09%3A30%237"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.split()[-2:] == ["open", "steward://continue?steward=work&item=2026-12-15T09:30#7"]
    for bad in (
        ("steward://continue?steward=work&item=2026-12-15T09%3A30%237;new-tab cmd",),
        ("steward://continue?steward=work&item=2026-12-15T09%3A30%237%0A",),
        ("steward://continue?steward=work&item=%ZZ",),
        ("steward://continue?steward=work&item=2026-12-15T09%3A30%237", "-x"),
    ):
        run = subprocess.run([*base, *bad], capture_output=True, text=True, check=False)
        assert (run.returncode, run.stdout) == (2, ""), bad
