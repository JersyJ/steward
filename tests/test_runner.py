import json
import os
import signal
import socket
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import claude_stream, copilot_stream, write_copilot_config
from steward import runner as runner_module
from steward.config import PROJECT_DIR, Settings
from steward.runner import (
    DRAFT_PR_RULES,
    GITHUB_TOKEN,
    INCOMPLETE,
    RUNNERS,
    ClaudeRunner,
    CopilotRunner,
    Finished,
    RunResult,
    checked,
    describe_arguments,
    github_token,
    installed_version,
    run,
    ssh_agent,
    unexpected_tools,
)
from steward.tools import SENDS, Mode, allowed_tools, work_denials

GONE_WAIT = 3.0
"""Seconds to wait for a killed process to disappear."""


def values_after(argv: list[str], flag: str) -> list[str]:
    start = argv.index(flag) + 1
    end = next((i for i in range(start, len(argv)) if argv[i].startswith("--")), len(argv))
    return argv[start:end]


def flag_values(argv: list[str], flag: str) -> list[str]:
    return [arg.split("=", 1)[1] for arg in argv if arg.startswith(f"{flag}=")]


def allowed_view(runner, mode: Mode) -> list[str]:
    return [*runner.builtin_tools, *(runner.tool_name(tool) for tool in allowed_tools(mode))]


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError, IndexError:
        return False
    return state != "Z"


def gone(pid: int) -> bool:
    deadline = time.monotonic() + GONE_WAIT
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not alive(pid)


class TestClaudeCommand:
    def test_prompt_is_not_on_argv(self, settings: Settings):
        argv = ClaudeRunner(settings).command(Mode.READ, "id-1", resume=False)
        assert argv[:4] == [str(settings.claude), "-p", "--session-id", "id-1"]
        assert "--" not in argv

    def test_new_session_or_resume(self, settings: Settings):
        runner = ClaudeRunner(settings)
        assert values_after(runner.command(Mode.READ, "id-1", resume=False), "--session-id") == ["id-1"]
        assert values_after(runner.command(Mode.READ, "id-1", resume=True), "--resume") == ["id-1"]

    def test_restricted_with_only_m365_and_snow(self, settings: Settings):
        argv = ClaudeRunner(settings).command(Mode.READ, "id", resume=False)
        assert "--restricted" in argv
        assert "--strict-mcp-config" in argv
        assert values_after(argv, "--permission-mode") == ["dontAsk"]
        servers = json.loads(values_after(argv, "--mcp-config")[0])["mcpServers"]
        assert set(servers) == {"m365", "snow"}
        assert servers["snow"]["args"][-2:] == ["--read-only", "mcp"]

    def test_sends_and_drafts_blocked_and_never_allowed(self, settings: Settings):
        runner = ClaudeRunner(settings)
        sends = {runner.tool_name(tool) for tool in SENDS}
        argv = runner.command(Mode.READ, "id", resume=False)
        disallowed = set(values_after(argv, "--disallowedTools"))
        allowed = set(values_after(argv, "--allowedTools"))
        assert sends <= disallowed
        assert "mcp__m365__mail_draft" in disallowed
        assert not sends & allowed

    def test_work_mode_is_his_normal_setup_in_auto_mode(self, settings: Settings):
        argv = ClaudeRunner(settings).command(Mode.WORK, "id", resume=False)
        for option in ("--restricted", "--tools", "--strict-mcp-config", "--mcp-config", "--allowedTools"):
            assert option not in argv
        assert values_after(argv, "--permission-mode") == ["auto"]
        assert values_after(argv, "--permission-prompts") == ["none"]
        assert "--dangerously-skip-permissions" not in argv

    def test_work_mode_denies_the_sends_and_the_risky_commands(self, settings: Settings):
        runner = ClaudeRunner(settings)
        argv = runner.command(Mode.WORK, "id", resume=False)
        extra = json.loads(values_after(argv, "--settings")[0])
        denied = extra["permissions"]["deny"]
        assert denied[: len(work_denials(settings.m365, settings.snow))] == work_denials(
            settings.m365, settings.snow
        )
        assert {runner.tool_name(tool) for tool in SENDS} <= set(denied)
        assert {"Bash(gh pr merge *)", "Bash(tofu apply *)", "Bash(/bin/m365 * send *)"} <= set(denied)
        assert extra["permissions"]["ask"] == list(DRAFT_PR_RULES)
        gate = extra["hooks"]["PermissionRequest"][0]
        assert gate["matcher"] == "Bash"
        assert gate["hooks"][0]["command"].endswith("-I -m steward.workgate")
        [send_check] = extra["hooks"]["PreToolUse"]
        assert send_check["matcher"] == "Bash"
        assert send_check["hooks"][0]["command"].endswith("-I -m steward.workgate send")

    def test_resume_work_has_the_runs_setup(self, settings: Settings):
        runner = ClaudeRunner(settings)
        run_argv = runner.command(Mode.WORK, "s-1", resume=True)
        resumed = runner.resume_work("s-1")
        assert resumed == [
            str(settings.claude),
            "--resume",
            "s-1",
            "--permission-mode",
            "auto",
            "--settings",
            values_after(run_argv, "--settings")[0],
        ]

    def test_work_mode_file_tools_cannot_write_the_steward_or_its_state(self, settings: Settings):
        argv = ClaudeRunner(settings).command(Mode.WORK, "id", resume=False)
        denied = json.loads(values_after(argv, "--settings")[0])["permissions"]["deny"]
        expected = {
            f"Edit(/{PROJECT_DIR}/**)",
            f"Edit(/{settings.state_dir}/*.db)",
            f"Edit(/{settings.state_dir}/*.db-wal)",
            f"Edit(/{settings.state_dir}/*.db-shm)",
            "Edit(~/.config/**)",
            "Edit(~/.claude/**)",
        }
        assert expected <= set(denied)

    def test_read_mode_has_no_shell_and_no_work_gate(self, settings: Settings):
        argv = ClaudeRunner(settings).command(Mode.READ, "id", resume=False)
        assert "Bash" not in values_after(argv, "--tools")[0]
        assert "steward.workgate" not in values_after(argv, "--settings")[0]

    def test_web_fetch_only_for_settings_domains(self, settings: Settings):
        write_copilot_config(settings, ["https://web.archive.org"], [])
        runner = ClaudeRunner(settings.model_copy(update={"web_domains": ("learn.microsoft.com",)}))
        allowed = values_after(runner.command(Mode.READ, "id", resume=False), "--allowedTools")
        assert [rule for rule in allowed if rule.startswith("WebFetch")] == [
            "WebFetch(domain:learn.microsoft.com)"
        ]

    def test_needs_no_environment(self, settings: Settings):
        assert ClaudeRunner(settings).environment() == {}


class TestSshAgent:
    def test_reads_the_socket_as_the_shell_writes_it(self, tmp_path: Path):
        path = tmp_path / "a.sock"
        with socket.socket(socket.AF_UNIX) as listening:
            listening.bind(str(path))
            agent_env = tmp_path / "agent.env"
            agent_env.write_text(
                f"SSH_AUTH_SOCK={path}; export SSH_AUTH_SOCK;\nSSH_AGENT_PID=1; export SSH_AGENT_PID;\n"
            )
            assert ssh_agent(agent_env) == {"SSH_AUTH_SOCK": str(path)}

    def test_nothing_without_the_file_or_a_live_socket(self, tmp_path: Path):
        agent_env = tmp_path / "agent.env"
        assert ssh_agent(agent_env) == {}
        agent_env.write_text(f"SSH_AUTH_SOCK={tmp_path / 'gone'}; export SSH_AUTH_SOCK;\n")
        assert ssh_agent(agent_env) == {}


class TestGithubToken:
    def test_reads_the_token_from_gh(self, tmp_path: Path):
        gh = tmp_path / "gh"
        gh.write_text('#!/bin/sh\n[ "$*" = "auth token" ] && echo gho_example\n')
        gh.chmod(0o755)
        assert github_token(gh) == {GITHUB_TOKEN: "gho_example"}

    def test_nothing_when_gh_fails_or_is_missing(self, tmp_path: Path):
        gh = tmp_path / "gh"
        gh.write_text("#!/bin/sh\necho not logged in\nexit 1\n")
        gh.chmod(0o755)
        assert github_token(gh) == {}
        assert github_token(tmp_path / "missing") == {}


class TestClaudeParse:
    def test_reads_the_failed_mcp_servers(self, settings: Settings):
        output = claude_stream(
            ["Read"], [], servers={"m365": "connected", "github": "failed", "drive": "pending"}
        )
        assert ClaudeRunner(settings).parse(output).failed_servers == ("github",)
        assert ClaudeRunner(settings).parse(claude_stream(["Read"], [])).failed_servers == ()

    def test_reads_session_version_tools_and_calls(self, settings: Settings):
        output = claude_stream(
            ["Read", "mcp__m365__mail_find"], [("mcp__m365__mail_find", True)], text="answer"
        )
        result = ClaudeRunner(settings).parse(output)
        assert (result.session_id, result.text, result.version) == ("s-1", "answer", "2.1.347")
        assert result.visible_tools == {"Read", "mcp__m365__mail_find"}
        assert [(call.name, call.ok, call.denied) for call in result.calls] == [
            ("mcp__m365__mail_find", True, False)
        ]
        assert result.error is None

    def test_marks_denied_calls(self, settings: Settings):
        output = claude_stream(["WebFetch"], [("WebFetch", False), ("Read", True)], denied=(0,))
        assert [call.denied for call in ClaudeRunner(settings).parse(output).calls] == [True, False]

    @pytest.mark.parametrize("tools", [None, []])
    def test_missing_or_empty_tool_list_is_unknown(self, settings: Settings, tools):
        assert ClaudeRunner(settings).parse(claude_stream(tools, [])).visible_tools is None

    def test_error_result_and_noise(self, settings: Settings):
        output = "not json\n[1]\n" + claude_stream([], [], text="boom", error=True)
        assert ClaudeRunner(settings).parse(output).error == "boom"

    def test_output_without_result_is_incomplete(self, settings: Settings):
        assert ClaudeRunner(settings).parse(claude_stream(["Read"], [], finished=False)).error == INCOMPLETE
        assert ClaudeRunner(settings).parse("").error == INCOMPLETE


class TestCopilotCommand:
    def test_prompt_is_not_on_argv(self, settings: Settings):
        argv = CopilotRunner(settings).command(Mode.READ, "id-2", resume=False)
        assert argv[:3] == [str(settings.copilot), "--session-id", "id-2"]
        assert not any(arg.startswith("--prompt") for arg in argv)

    def test_new_session_or_resume(self, settings: Settings):
        runner = CopilotRunner(settings)
        assert values_after(runner.command(Mode.READ, "id-2", resume=False), "--session-id") == ["id-2"]
        resumed = runner.command(Mode.READ, "id-2", resume=True)
        assert values_after(resumed, "--resume") == ["id-2"]
        assert "--session-id" not in resumed

    def test_fixed_tool_list_and_denies(self, settings: Settings):
        write_copilot_config(settings, [], ["m365", "snow", "azure-mcp", "other"])
        runner = CopilotRunner(settings)
        argv = runner.command(Mode.READ, "id", resume=False)
        assert set(values_after(argv, "--available-tools")) == set(allowed_view(runner, Mode.READ))
        assert values_after(argv, "--deny-tool") == ["shell", "write"]
        disabled = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--disable-mcp-server"]
        assert disabled == ["azure-mcp", "other"]

    def test_work_mode_uses_workgate_plugin_and_denies(self, settings: Settings):
        runner = CopilotRunner(settings)
        argv = runner.command(Mode.WORK, "id", resume=False)
        assert "--plugin-dir" in argv and str(runner.workgate_plugin_dir) in argv
        assert "--allow-all-tools" in argv
        denied = set(values_after(argv, "--deny-tool"))
        assert {"m365(mail_send)", "m365(teams_send)", "snow(snow_send)", "write(~/.config/**)"} <= denied
        runner.prepare(Mode.WORK)
        hooks = json.loads((runner.workgate_plugin_dir / "hooks/hooks.json").read_text())
        assert "copilot-work" in hooks["hooks"]["preToolUse"][0]["bash"]

    def test_optional_m365_and_snow_disabled_omits_mcp_and_allow_tool(self, settings: Settings):
        bare = settings.model_copy(update={"m365_enabled": False, "snow_instance": ""})
        argv = CopilotRunner(bare).command(Mode.READ, "id", resume=False)
        assert "--additional-mcp-config" not in argv and "--allow-tool" not in argv
        assert set(values_after(argv, "--available-tools")) == {"skill", "web_fetch"}

    @pytest.mark.parametrize("mode", sorted(CopilotRunner.modes))
    def test_loads_no_custom_instructions(self, settings: Settings, mode: Mode):
        write_copilot_config(settings, [], ["m365", "snow"])
        assert "--no-custom-instructions" in CopilotRunner(settings).command(mode, "id", resume=False)

    def test_mcp_whitelist_matches_read_mode(self, settings: Settings):
        argv = CopilotRunner(settings).command(Mode.READ, "id", resume=False)
        servers = json.loads(values_after(argv, "--additional-mcp-config")[0])["mcpServers"]
        assert "mail_draft" not in servers["m365"]["tools"]
        assert "mail_send" not in servers["m365"]["tools"]
        assert servers["snow"]["tools"] == ["snow_get", "snow_query", "snow_ci", "snow_status"]
        assert servers["snow"]["args"][-2:] == ["--read-only", "mcp"]

    def test_web_domains_allowed_and_other_approvals_denied(self, settings: Settings):
        urls = ["https://web.archive.org", "https://learn.microsoft.com/x", "https://$a.example.net", 7]
        write_copilot_config(settings, urls, [])
        runner = CopilotRunner(settings.model_copy(update={"web_domains": ("learn.microsoft.com",)}))
        argv = runner.command(Mode.READ, "id", resume=False)
        assert flag_values(argv, "--allow-url") == ["learn.microsoft.com"]
        assert flag_values(argv, "--deny-url") == ["https://$a.example.net", "https://web.archive.org"]
        assert "web_fetch" in values_after(argv, "--available-tools")

    @pytest.mark.parametrize("content", ["{broken", '{"allowedUrls": "github.com"}', "[]"])
    def test_unreadable_approvals_remove_web_fetch(self, settings: Settings, content: str):
        (settings.copilot_home / "settings.json").write_text(content)
        argv = CopilotRunner(settings).command(Mode.READ, "id", resume=False)
        assert "web_fetch" not in values_after(argv, "--available-tools")

    def test_missing_user_config_disables_and_denies_nothing(self, settings: Settings):
        argv = CopilotRunner(settings).command(Mode.READ, "id", resume=False)
        assert "--disable-mcp-server" not in argv
        assert not flag_values(argv, "--deny-url")
        assert "web_fetch" in values_after(argv, "--available-tools")

    def test_environment_points_at_copilot_home(self, settings: Settings):
        assert CopilotRunner(settings).environment() == {"COPILOT_HOME": str(settings.copilot_home)}


class TestCopilotParse:
    def test_reads_session_version_tools_and_calls(self, settings: Settings):
        output = copilot_stream(
            ["view", "m365-mail_find"], [("bash", False), ("m365-mail_find", True)], denied=(0,)
        )
        result = CopilotRunner(settings).parse(output)
        assert (result.session_id, result.version, result.error) == ("s-2", "1.0.108", None)
        assert result.visible_tools == {"view", "m365-mail_find"}
        assert [(call.name, call.ok, call.denied) for call in result.calls] == [
            ("bash", False, True),
            ("m365-mail_find", True, False),
        ]

    def test_truncated_or_missing_tool_list_is_unknown(self, settings: Settings):
        runner = CopilotRunner(settings)
        assert runner.parse(copilot_stream(["view"], [], truncated=True)).visible_tools is None
        assert runner.parse(copilot_stream(None, [])).visible_tools is None

    def test_exit_code_and_missing_result(self, settings: Settings):
        runner = CopilotRunner(settings)
        assert runner.parse(copilot_stream(["view"], [], exit_code=1)).error == "copilot exited with code 1"
        assert runner.parse(copilot_stream(["view"], [], exit_code=None)).error == INCOMPLETE


def test_unexpected_tools(settings: Settings):
    runner = ClaudeRunner(settings)
    assert unexpected_tools(runner, Mode.READ, frozenset({"Skill", "Read", "Bash"})) == ["Bash", "Read"]
    assert unexpected_tools(runner, Mode.READ, None) == ["<tool list not reported>"]


def test_checked_rejects_unexpected_or_missing_tools(settings: Settings):
    runner = ClaudeRunner(settings)
    fine = RunResult("s", "ok", frozenset(allowed_view(runner, Mode.READ)))
    assert checked(runner, Mode.READ, fine) == fine
    assert "Bash" in (
        checked(runner, Mode.READ, replace(fine, visible_tools=frozenset({"Bash"}))).error or ""
    )
    assert checked(runner, Mode.READ, replace(fine, visible_tools=None)).error


def test_checked_lets_a_work_run_see_his_whole_setup(settings: Settings):
    runner = ClaudeRunner(settings)
    result = RunResult("s", "ok", frozenset({"Bash", "mcp__m365__mail_read", "mcp__plugin_x__y"}))
    assert checked(runner, Mode.WORK, result) == result


def test_runners_default_to_copilot(settings: Settings):
    assert list(RUNNERS) == ["copilot", "claude"]
    assert RUNNERS["claude"](settings).name == "claude"


class TestInstalledVersion:
    def fake_cli(self, settings: Settings, output: str, code: int = 0) -> ClaudeRunner:
        settings.claude.write_text(f"#!/bin/sh\necho '{output}'\nexit {code}\n")
        settings.claude.chmod(0o755)
        return ClaudeRunner(settings)

    def test_reads_semantic_version(self, settings: Settings):
        assert installed_version(self.fake_cli(settings, "2.1.347 (Claude Code)")) == "2.1.347"

    def test_failure_or_no_version_is_empty(self, settings: Settings):
        assert installed_version(self.fake_cli(settings, "2.1.347", code=1)) == ""
        assert installed_version(self.fake_cli(settings, "no version here")) == ""
        assert installed_version(CopilotRunner(settings)) == ""


class TestExecute:
    def test_returns_output_and_code(self, tmp_path: Path):
        done = runner_module.execute([sys.executable, "-c", "print('hi')"], 10, cwd=tmp_path)
        assert (done.code, done.stdout) == (0, "hi\n")

    def test_passes_stdin(self, tmp_path: Path):
        script = "import sys; print(sys.stdin.read().upper())"
        done = runner_module.execute([sys.executable, "-c", script], 10, stdin="text")
        assert done.stdout == "TEXT\n"

    def test_passes_environment(self, tmp_path: Path):
        script = "import os; print(os.environ['STEWARD_TEST'])"
        done = runner_module.execute(
            [sys.executable, "-c", script], 10, cwd=tmp_path, env={"STEWARD_TEST": "yes"}
        )
        assert done.stdout == "yes\n"

    def test_timeout_kills_the_whole_group_and_keeps_output(self, tmp_path: Path):
        script = (
            "import subprocess, time; child = subprocess.Popen(['sleep', '30']); "
            "print(child.pid, flush=True); time.sleep(30)"
        )
        done = runner_module.execute([sys.executable, "-c", script], 1, cwd=tmp_path)
        assert done.code is None
        assert gone(int(done.stdout))

    def test_interrupt_kills_the_whole_group(self, tmp_path: Path):
        pid_file = tmp_path / "pid"
        script = (
            "import os, signal, subprocess, time; child = subprocess.Popen(['sleep', '30']); "
            f"open({str(pid_file)!r}, 'w').write(str(child.pid)); "
            "os.kill(os.getppid(), signal.SIGUSR1); time.sleep(30)"
        )

        def interrupt(signum, frame):
            raise KeyboardInterrupt

        previous = signal.signal(signal.SIGUSR1, interrupt)
        try:
            with pytest.raises(KeyboardInterrupt):
                runner_module.execute([sys.executable, "-c", script], 10, cwd=tmp_path)
        finally:
            signal.signal(signal.SIGUSR1, previous)
        assert gone(int(pid_file.read_text()))

    def test_broken_utf8_is_replaced(self, tmp_path: Path):
        script = 'import sys; sys.stdout.buffer.write(b\'{"a": "\\xc5\')'
        done = runner_module.execute([sys.executable, "-c", script], 10, cwd=tmp_path)
        assert done.code == 0
        assert done.stdout.endswith("�")


class TestRun:
    @pytest.fixture
    def workdir(self, settings: Settings) -> Settings:
        settings.workdir.mkdir()
        return settings

    def fake(self, monkeypatch: pytest.MonkeyPatch, code: int | None, stdout: str, stderr: str = ""):
        seen: dict = {}

        def execute(argv, timeout, *, cwd=None, env=None, stdin=None):
            seen.update(argv=argv, cwd=cwd, env=env, stdin=stdin)
            return Finished(code, stdout, stderr)

        monkeypatch.setattr(runner_module, "execute", execute)
        return seen

    def test_clean_run_in_workdir_with_environment_and_stdin(
        self, workdir: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        runner = CopilotRunner(workdir)
        seen = self.fake(monkeypatch, 0, copilot_stream(allowed_view(runner, Mode.READ), [], text="ok"))
        result = run(runner, "my prompt over stdin", Mode.READ, "id", resume=False)
        assert (result.text, result.error) == ("ok", None)
        assert seen["cwd"] == workdir.workdir
        assert seen["env"] == {"COPILOT_HOME": str(workdir.copilot_home)}
        assert seen["stdin"] == "my prompt over stdin"
        assert "my prompt over stdin" not in seen["argv"]

    def test_resumed_run_takes_the_installed_version(
        self, workdir: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        runner = CopilotRunner(workdir)
        stream = copilot_stream(allowed_view(runner, Mode.READ), [], text="ok")
        resumed = "\n".join(line for line in stream.splitlines() if "session.start" not in line)

        def execute(argv, timeout, *, cwd=None, env=None, stdin=None):
            if argv[-1] == "--version":
                return Finished(0, "GitHub Copilot CLI 1.0.108\n", "")
            return Finished(0, resumed, "")

        monkeypatch.setattr(runner_module, "execute", execute)
        result = run(runner, "x", Mode.READ, "id", resume=True)
        assert (result.version, result.error) == ("1.0.108", None)

    def test_exit_code_uses_stderr(self, workdir: Settings, monkeypatch: pytest.MonkeyPatch):
        self.fake(monkeypatch, 3, "", "bad flag")
        result = run(ClaudeRunner(workdir), "x", Mode.READ, "id", resume=False)
        assert (result.error, result.session_id) == ("bad flag", "id")

    def test_exit_zero_without_result_is_incomplete(self, workdir: Settings, monkeypatch: pytest.MonkeyPatch):
        self.fake(monkeypatch, 0, claude_stream(["Read"], [], finished=False))
        assert run(ClaudeRunner(workdir), "x", Mode.READ, "id", resume=False).error == INCOMPLETE

    def test_timeout(self, workdir: Settings, monkeypatch: pytest.MonkeyPatch):
        self.fake(monkeypatch, None, "")
        assert "did not finish" in (
            run(CopilotRunner(workdir), "x", Mode.READ, "id", resume=False).error or ""
        )

    @pytest.mark.parametrize(("mode", "limit"), [(Mode.READ, "timeout"), (Mode.WORK, "work_timeout")])
    def test_work_runs_have_their_own_timeout(
        self, workdir: Settings, monkeypatch: pytest.MonkeyPatch, mode: Mode, limit: str
    ):
        seen = {}

        def execute(argv, timeout, *, cwd=None, env=None, stdin=None):
            if argv[-1] != "--version":
                seen["timeout"] = timeout
            return Finished(None, "", "")

        monkeypatch.setattr(runner_module, "execute", execute)
        result = run(ClaudeRunner(workdir), "x", mode, "id", resume=False)
        expected = getattr(workdir, limit)
        assert seen["timeout"] == expected
        assert result.error == f"claude did not finish in {expected:.0f} s"

    def test_a_given_timeout_replaces_the_work_timeout(
        self, workdir: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        seen = {}

        def execute(argv, timeout, *, cwd=None, env=None, stdin=None):
            if argv[-1] != "--version":
                seen["timeout"] = timeout
            return Finished(None, "", "")

        monkeypatch.setattr(runner_module, "execute", execute)
        result = run(ClaudeRunner(workdir), "x", Mode.WORK, "id", resume=False, timeout=workdir.timeout)
        assert seen["timeout"] == workdir.timeout
        assert result.error == f"claude did not finish in {workdir.timeout:.0f} s"

    def test_only_work_runs_get_the_shell_environment(
        self, workdir: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        seen = self.fake(monkeypatch, 0, claude_stream(["Read"], []))
        monkeypatch.setattr(runner_module, "ssh_agent", lambda path: {"SSH_AUTH_SOCK": str(path)})
        monkeypatch.setattr(runner_module, "github_token", lambda gh: {GITHUB_TOKEN: str(gh)})
        monkeypatch.setenv("PATH", "/usr/bin")
        settings = workdir.model_copy(update={"work_path": (Path("/a/bin"), Path("/b/bin"))})
        run(ClaudeRunner(settings), "x", Mode.WORK, "id", resume=False)
        assert seen["env"] == {
            "PATH": os.pathsep.join(["/a/bin", "/b/bin", "/usr/bin"]),
            GITHUB_TOKEN: str(settings.gh),
            "SSH_AUTH_SOCK": str(settings.ssh_agent_env),
        }
        run(ClaudeRunner(settings), "x", Mode.READ, "id", resume=False)
        assert seen["env"] == {}

    def test_missing_cli(self, workdir: Settings):
        result = run(ClaudeRunner(workdir), "x", Mode.READ, "id", resume=False)
        assert "could not start" in (result.error or "")
        assert not workdir.claude.exists()


class TestLimits:
    def test_turn_and_credit_limits(self, settings: Settings):
        assert values_after(ClaudeRunner(settings).command(Mode.READ, "id", resume=False), "--max-turns") == [
            str(settings.max_turns)
        ]
        assert values_after(ClaudeRunner(settings).command(Mode.WORK, "id", resume=False), "--max-turns") == [
            str(settings.work_turns)
        ]
        assert flag_values(
            CopilotRunner(settings).command(Mode.READ, "id", resume=False), "--max-ai-credits"
        ) == [str(settings.max_credits)]
        for is_error in ("true", "false"):
            output = claude_stream(["Read"], []).replace(
                '"subtype": "success"', '"subtype": "error_max_turns"'
            )
            output = output.replace('"is_error": false', f'"is_error": {is_error}')
            assert ClaudeRunner(settings).parse(output).error == runner_module.TURN_LIMIT


def test_argument_redaction_and_unfinished_calls(settings: Settings):
    text = describe_arguments(
        {"ref": "m:1", "body": "Hi Jane", "to": ["a@example.com"], "subject": "Salary", "url": "u" * 200}
    )
    assert text == "ref='m:1', body=<7 chars>, to=<17 chars>, subject=<6 chars>, url=<200 chars>"
    assert describe_arguments(None) == ""
    output = claude_stream(["Read"], [("Read", True)], finished=False).replace(
        '{"type": "user"', '{"type": "ignored"'
    )
    assert [(c.name, c.outcome) for c in ClaudeRunner(settings).parse(output).calls] == [
        ("Read", "unfinished")
    ]
    cop = copilot_stream(["view"], [("view", True)]).replace(
        '"type": "tool.execution_complete"', '"type": "x"'
    )
    assert [(c.name, c.outcome, c.arguments) for c in CopilotRunner(settings).parse(cop).calls] == [
        ("view", "unfinished", "ref='m:0'")
    ]
