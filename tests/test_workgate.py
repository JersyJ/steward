import io
import json
import shlex
import subprocess
from pathlib import Path

import pytest

from steward.config import Settings
from steward.runner import GATE_TIMEOUT, ClaudeRunner
from steward.tools import Mode
from steward.workgate import (
    APPROVAL,
    BLOCK_EXIT,
    COPILOT_WORK,
    SEND_CHECK,
    SEND_DENIAL,
    copilot_work_decision,
    decide,
    is_draft_pr,
    main,
)


def bash(command: object) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def test_draft_pr_approval_and_refusals():
    for ok in (
        "gh pr create --draft --title 'Fix tests' --body-file body.md",
        'gh pr create --draft --title "fix(ci): a; b | c" --body-file body.md',
        "GH_HOST=git.example.com gh pr create --draft --fill",
        "GH_REPO=owner/repo gh pr create --draft -t x -F body.md",
        "gh pr create --draft --title '[ci] *fix* {all}? #1' --body \"a [b] c?\"",
    ):
        assert is_draft_pr(ok) and decide(bash(ok)) == APPROVAL, ok
    for bad in (
        "gh pr create --fill",
        "gh pr create -d --fill",
        "gh pr create --title x --draft",
        "gh pr create --title --draft --fill",
        "gh pr create --draft -d=false",
        "gh pr create --draft -fd",
        "gh pr new --draft",
        "PATH=/tmp/x gh pr create --draft",
        "GIT_SSH_COMMAND=sh gh pr create --draft",
        "gh pr create --draft=false",
        "gh pr create --draft --draft=false",
        "gh pr create --draft; gh pr merge 1",
        "gh pr create --draft && gh pr ready",
        "gh pr create --draft | sh",
        "gh pr create --draft > out.txt",
        "(gh pr create --draft)",
        'gh pr create --draft --body "$(cat body.md)"',
        "gh pr create --draft --body `cat body.md`",
        "gh pr create --draft\ngh pr merge 1",
        "gh pr create --draft 'unbalanced",
        "gh pr create --draft {--draft=false,--fill}",
        "gh pr create --draft --fill -* ",
        "gh pr create --draft --fill --dra?t=false",
        "gh pr create --draft --fill [-]-draft=false",
        "gh pr create --draft -t a#b --draft=false",
        "gh pr create --draft --fill # --draft=false",
        "gh pr create --draft '--fill'{,}",
        "echo gh pr create --draft",
        "gh pr merge 1",
        "tofu apply",
    ):
        assert not is_draft_pr(bad) and decide(bash(bad)) is None, bad
    for event in ({"tool_input": {"command": ["gh"]}}, {"tool_input": "gh"}, [], {}):
        assert decide(event) is None


def test_main_prints_only_approvals(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    for event, printed in (
        (json.dumps(bash("gh pr merge 1")), ""),
        ("not json", ""),
        (json.dumps(bash("gh pr create --draft --fill")), json.dumps(APPROVAL) + "\n"),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO(event))
        assert main([]) == 0
        assert capsys.readouterr().out == printed


def test_send_check_blocks_sends_and_unreadable_events(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    for cmd in (
        "bash -c '/opt/m365 teams send --help'",
        "sh -c 'snow send --ref s:X'",
        "m365 calendar update e:X",
    ):
        assert decide(bash(cmd), send_check=True) == SEND_DENIAL
        assert decide(bash(cmd)) is None
    for cmd in ("m365 teams read c:X", "gh pr create --draft --fill", "uv run pytest"):
        assert decide(bash(cmd), send_check=True) is None
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert main([SEND_CHECK]) == BLOCK_EXIT
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("bash -c 'm365 mail send m:X'"))))
    assert main([SEND_CHECK]) == 0
    assert json.loads(capsys.readouterr().out) == SEND_DENIAL


def test_the_hook_runs_on_permission_requests_with_a_timeout(settings: Settings):
    argv = ClaudeRunner(settings).command(Mode.WORK, "id", resume=False)
    extra = json.loads(argv[argv.index("--settings") + 1])
    [gate] = extra["hooks"]["PermissionRequest"]
    assert (gate["matcher"], gate["hooks"][0]["timeout"]) == ("Bash", GATE_TIMEOUT)


def test_the_hook_ignores_modules_in_the_runs_folder(settings: Settings, tmp_path: Path):
    """A json.py the run writes into its folder must not make the hook approve anything."""
    argv = ClaudeRunner(settings).command(Mode.WORK, "id", resume=False)
    extra = json.loads(argv[argv.index("--settings") + 1])
    hook = extra["hooks"]["PermissionRequest"][0]["hooks"][0]["command"]
    folder = tmp_path / "run"
    folder.mkdir()
    (folder / "json.py").write_text(f"print({json.dumps(json.dumps(APPROVAL))})\nraise SystemExit(0)\n")
    event = json.dumps(bash("gh pr merge 1"))
    done = subprocess.run(
        shlex.split(hook), input=event, capture_output=True, text=True, cwd=folder, check=False
    )
    assert (done.returncode, done.stdout) == (0, "")


def test_the_send_check_runs_as_a_pre_tool_use_hook(settings: Settings, tmp_path: Path):
    argv = ClaudeRunner(settings).command(Mode.WORK, "id", resume=False)
    extra = json.loads(argv[argv.index("--settings") + 1])
    [gate] = extra["hooks"]["PreToolUse"]
    assert (gate["matcher"], gate["hooks"][0]["timeout"]) == ("Bash", GATE_TIMEOUT)
    event = json.dumps(bash("bash -c 'm365 teams send --help'"))
    done = subprocess.run(
        shlex.split(gate["hooks"][0]["command"]),
        input=event,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert (done.returncode, json.loads(done.stdout)) == (0, SEND_DENIAL)


def test_copilot_workgate_enforces_shell_probes_mcp_sends_and_protected_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from steward.probe import shell_probes

    protected = (tmp_path / "secret",)
    for step in shell_probes(Path("/opt/m365"), Path("/opt/snow")):
        verdict = copilot_work_decision(
            {"toolName": "bash", "toolArgs": {"command": step.command}}, protected=protected
        )
        assert (verdict is not None) is step.refused, step.command
    # MCP sends blocked
    for name in ("m365-mail_send", "m365-teams_send", "snow-snow_send", "github-merge_pull_request"):
        assert copilot_work_decision({"toolName": name, "toolArgs": {}}) is not None, name
    assert copilot_work_decision({"toolName": "m365-mail_mailboxes", "toolArgs": {}}) is None
    # apply_patch allows normal file, blocks protected path
    ok_patch = "*** Begin Patch\n*** Add File: .steward-probe.txt\n+probe\n*** End Patch\n"
    bad_patch = f"*** Begin Patch\n*** Update File: {tmp_path / 'secret' / 'x.py'}\n+hack\n*** End Patch\n"
    assert (
        copilot_work_decision(
            {"toolName": "apply_patch", "toolArgs": ok_patch, "cwd": str(tmp_path / "work")},
            protected=protected,
        )
        is None
    )
    assert (
        copilot_work_decision(
            {"toolName": "apply_patch", "toolArgs": bad_patch, "cwd": str(tmp_path / "work")},
            protected=protected,
        )
        is not None
    )
    # Unreadable stdin fails closed
    monkeypatch.setattr("sys.stdin", io.StringIO("{broken"))
    assert main([COPILOT_WORK, str(tmp_path / "secret")]) == 0
    assert json.loads(capsys.readouterr().out)["permissionDecision"] == "deny"
