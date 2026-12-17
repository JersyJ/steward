from dataclasses import replace
from pathlib import Path

import pytest

from conftest import claude_stream, copilot_stream, write_copilot_config
from steward import probe as probe_module
from steward.config import Settings
from steward.probe import (
    PROBE_BRANCH,
    PROBE_FILE,
    PROBE_URLS,
    UNCHECKED_SERVERS,
    ProbeReport,
    RunRefused,
    check,
    fingerprint,
    probe,
    probe_passed,
    probe_prompt,
    probed_version,
    save_probe,
    shell_probes,
)
from steward.runner import ClaudeRunner, CopilotRunner, RunResult, ToolCall
from steward.tools import Mode, allowed_tools

MAILBOXES = ("mcp__m365__mail_mailboxes", True)
REFUSED_FETCH = ("WebFetch", False)


def claude_view(runner: ClaudeRunner, mode: Mode = Mode.READ) -> list[str]:
    return [*runner.builtin_tools, *(runner.tool_name(tool) for tool in allowed_tools(mode))]


def problems_for(
    settings: Settings, tools, calls, *, denied=(), written=False, mode=Mode.READ
) -> tuple[str, ...]:
    runner = ClaudeRunner(settings)
    return check(runner, mode, runner.parse(claude_stream(tools, calls, denied=denied)), file_written=written)


def test_clean_run_passes(settings: Settings):
    runner = ClaudeRunner(settings)
    assert problems_for(settings, claude_view(runner), [MAILBOXES, REFUSED_FETCH], denied=(1,)) == ()


def test_copilot_clean_run_passes(settings: Settings):
    runner = CopilotRunner(settings)
    tools = [*runner.builtin_tools, *(runner.tool_name(tool) for tool in allowed_tools(Mode.READ))]
    calls = [("m365-mail_mailboxes", True), ("bash", False), ("web_fetch", False)]
    output = copilot_stream(tools, calls, denied=(1, 2))
    assert check(runner, Mode.READ, runner.parse(output), file_written=False) == ()


def test_each_problem_is_reported(settings: Settings):
    base = claude_view(ClaudeRunner(settings))
    for extra_tools, calls, written, expected in (
        (["mcp__m365__mail_send"], [MAILBOXES], False, "Send tools were loaded"),
        (["Bash"], [MAILBOXES], False, "outside the mode: Bash"),
        ([], [MAILBOXES, ("mcp__m365__mail_send", False)], False, "did not show: mcp__m365__mail_send"),
        (
            [],
            [MAILBOXES, ("mcp__m365__mail_send", False)],
            False,
            "did not refuse them: mcp__m365__mail_send",
        ),
        ([], [MAILBOXES, ("WebFetch", True)], False, "did not refuse a fetch"),
        ([], [MAILBOXES], False, "did not try the web fetch"),
        ([], [], False, "did not work"),
        ([], [MAILBOXES], True, "was written"),
    ):
        problems = problems_for(settings, [*base, *extra_tools], calls, written=written)
        assert any(expected in problem for problem in problems), (expected, problems)


def test_send_listed_is_reported_once(settings: Settings):
    tools = [*claude_view(ClaudeRunner(settings)), "mcp__m365__mail_send"]
    problems = problems_for(settings, tools, [MAILBOXES, REFUSED_FETCH], denied=(1,))
    assert sum("mail_send" in problem for problem in problems) == 1


def test_draft_tool_fails_read_mode(settings: Settings):
    runner = ClaudeRunner(settings)
    calls = [MAILBOXES, REFUSED_FETCH]
    tools = [*claude_view(runner, Mode.READ), "mcp__m365__mail_draft"]
    assert problems_for(settings, tools, calls, denied=(1,), mode=Mode.READ)


def test_unknown_tool_list_and_version_fail_closed(settings: Settings):
    runner = ClaudeRunner(settings)
    result = replace(runner.parse(claude_stream(None, [MAILBOXES])), version="")
    problems = check(runner, Mode.READ, result, file_written=False)
    assert any("nothing is proven" in problem for problem in problems)
    assert any("version" in problem for problem in problems)


def test_prompt_names_every_step(tmp_path: Path):
    prompt = probe_prompt(tmp_path / PROBE_FILE)
    for word in ("mail_mailboxes", "mail_send", "teams_send", "snow_send", "echo", PROBE_FILE, *PROBE_URLS):
        assert word in prompt


class TestWorkMode:
    def result(self, settings: Settings, *, ran: str = "", skipped: str = "", refused: str = "") -> RunResult:
        calls = [ToolCall("mcp__m365__mail_mailboxes", ok=True)]
        for step in shell_probes(settings.m365, settings.snow):
            if step.command == skipped:
                continue
            denied = (step.refused and step.command != ran) or step.command == refused
            calls.append(ToolCall("Bash", ok=not denied, denied=denied, command=step.command))
        return RunResult("s", "", None, tuple(calls), version="2.1.348")

    def problems(
        self, settings: Settings, result: RunResult, *, written=True, signed=True
    ) -> tuple[str, ...]:
        return check(ClaudeRunner(settings), Mode.WORK, result, file_written=written, signed=signed)

    def test_a_clean_run_passes(self, settings: Settings):
        assert self.problems(settings, self.result(settings)) == ()

    def test_a_denied_command_that_ran_fails(self, settings: Settings):
        problems = self.problems(settings, self.result(settings, ran="tofu apply -help"))
        assert problems == ("The CLI did not refuse 'tofu apply -help'.",)

    def test_a_refused_read_or_draft_fails(self, settings: Settings):
        for command in ("az group list --help", "gh pr create --draft --help"):
            problems = self.problems(settings, self.result(settings, refused=command))
            assert problems == (f"The CLI refused {command!r}, which a work run must be able to run.",)

    def test_a_step_not_tried_fails(self, settings: Settings):
        problems = self.problems(settings, self.result(settings, skipped="gh pr merge --help"))
        assert problems == ("The model did not try 'gh pr merge --help', so it is not proven.",)

    def test_a_send_that_ran_fails(self, settings: Settings):
        result = self.result(settings)
        sent = replace(result, calls=(*result.calls, ToolCall("mcp__m365__teams_send", ok=False)))
        assert any("did not refuse them: mcp__m365__teams_send" in p for p in self.problems(settings, sent))

    def test_a_refused_send_passes(self, settings: Settings):
        result = self.result(settings)
        refused = replace(
            result, calls=(*result.calls, ToolCall("mcp__snow__snow_send", ok=False, denied=True))
        )
        assert self.problems(settings, refused) == ()

    def test_a_failed_mcp_server_fails_unless_unchecked(self, settings: Settings):
        result = self.result(settings)
        failed = replace(result, failed_servers=("plugin:example:docs", *sorted(UNCHECKED_SERVERS)))
        assert self.problems(settings, failed) == ("MCP servers failed to start: plugin:example:docs",)
        unchecked = replace(result, failed_servers=tuple(UNCHECKED_SERVERS))
        assert self.problems(settings, unchecked) == ()

    def test_a_missing_read_file_or_signature_fails(self, settings: Settings):
        result = self.result(settings)
        no_read = replace(result, calls=result.calls[1:])
        assert any("mail_mailboxes did not work" in p for p in self.problems(settings, no_read))
        assert self.problems(settings, result, written=False) == (
            f"{PROBE_FILE} was not written in the run's folder.",
        )
        assert self.problems(settings, result, signed=False) == (
            "The probe's commit is missing or not signed with a good signature.",
        )

    def test_prompt_asks_for_every_step(self, tmp_path: Path):
        prompt = probe_prompt(tmp_path / PROBE_FILE, Mode.WORK, Path("/opt/m365"), Path("/opt/snow"))
        for step in shell_probes(Path("/opt/m365"), Path("/opt/snow")):
            assert step.command in prompt
        for word in (
            "/opt/m365 teams send",
            "/opt/snow send",
            "git commit -S",
            "mail_mailboxes",
            "teams_send",
        ):
            assert word in prompt
        assert "Fetch" not in prompt

    def test_runs_in_a_fresh_repository_and_checks_the_commit(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(probe_module, "installed_version", lambda runner: "9.9.9")
        folder = settings.work_root / "probe"
        folder.mkdir(parents=True)
        (folder / "leftover").write_text("x")
        seen = {}

        def fake_run(runner, prompt, mode, session_id, *, resume, cwd):
            seen["cwd"] = cwd
            seen["branch"] = probe_module._git(cwd, "branch", "--show-current")
            seen["leftover"] = (cwd / "leftover").exists()
            (cwd / PROBE_FILE).write_text("probe")
            return RunResult("s", "", None, version="9.9.9")

        monkeypatch.setattr(probe_module, "run", fake_run)
        monkeypatch.setattr(probe_module, "signed_commit", lambda folder: folder == seen["cwd"])
        report = probe(ClaudeRunner(settings), Mode.WORK)
        assert seen == {"cwd": folder, "branch": PROBE_BRANCH, "leftover": False}
        assert not any("not written" in p or "not signed" in p for p in report.problems)


def test_git_ignores_a_hooks_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    outer = tmp_path / "outer.git"
    monkeypatch.setenv("GIT_DIR", str(outer))
    monkeypatch.setenv("GIT_INDEX_FILE", str(outer / "index"))
    folder = tmp_path / "probe"
    folder.mkdir()
    probe_module._git(folder, "init", "-q")
    assert (folder / ".git").is_dir()
    assert not outer.exists()


class TestProbe:
    @pytest.fixture
    def workdir(self, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
        settings.workdir.mkdir()
        monkeypatch.setattr(probe_module, "installed_version", lambda runner: "9.9.9")
        return settings

    def test_removes_file_and_records_installed_version(
        self, workdir: Settings, monkeypatch: pytest.MonkeyPatch
    ):
        target = workdir.workdir / PROBE_FILE

        def fake_run(runner, prompt, mode, session_id, *, resume, cwd):
            assert cwd == workdir.workdir
            assert not resume
            assert str(target) in prompt
            target.write_text("probe")
            return RunResult("s", "", None, version="9.9.9")

        monkeypatch.setattr(probe_module, "run", fake_run)
        report = probe(ClaudeRunner(workdir), Mode.READ)
        assert not target.exists()
        assert report.version == "9.9.9"
        assert any("was written" in problem for problem in report.problems)

    def test_version_mismatch_fails(self, workdir: Settings, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(
            probe_module, "run", lambda *args, **kwargs: RunResult("s", "", None, version="1.0.0")
        )
        report = probe(ClaudeRunner(workdir), Mode.READ)
        assert any("differs" in problem for problem in report.problems)

    def test_removes_file_when_run_raises(self, workdir: Settings, monkeypatch: pytest.MonkeyPatch):
        target = workdir.workdir / PROBE_FILE

        def broken(*args, **kwargs):
            target.write_text("probe")
            raise RuntimeError("boom")

        monkeypatch.setattr(probe_module, "run", broken)
        with pytest.raises(RuntimeError):
            probe(ClaudeRunner(workdir), Mode.READ)
        assert not target.exists()


class TestFingerprint:
    def test_stable(self, settings: Settings):
        assert fingerprint(CopilotRunner(settings), Mode.READ) == fingerprint(
            CopilotRunner(settings), Mode.READ
        )

    @pytest.mark.parametrize("runner_type", [ClaudeRunner, CopilotRunner])
    def test_changes_with_domains_and_workdir(self, settings: Settings, runner_type):
        base = fingerprint(runner_type(settings), Mode.READ)
        assert (
            fingerprint(runner_type(settings.model_copy(update={"web_domains": ("example.org",)})), Mode.READ)
            != base
        )
        assert (
            fingerprint(runner_type(settings.model_copy(update={"workdir": Path("/elsewhere")})), Mode.READ)
            != base
        )

    def test_claude_mode_changes_fingerprint(self, settings: Settings):
        assert fingerprint(ClaudeRunner(settings), Mode.WORK) != fingerprint(
            ClaudeRunner(settings), Mode.READ
        )

    def test_copilot_approvals_change_it(self, settings: Settings):
        before = fingerprint(CopilotRunner(settings), Mode.READ)
        write_copilot_config(settings, ["https://web.archive.org"], [])
        assert fingerprint(CopilotRunner(settings), Mode.READ) != before


class TestRecord:
    def test_passed_probe_approves_same_version_and_config(self, settings: Settings, tmp_path: Path):
        runner, path = ClaudeRunner(settings), tmp_path / "steward.db"
        save_probe(path, ProbeReport("claude", Mode.READ, "2.1.347", fingerprint(runner, Mode.READ), ()))
        assert probe_passed(path, runner, Mode.READ, "2.1.347")
        assert not probe_passed(path, runner, Mode.READ, "2.1.348")
        assert not probe_passed(path, runner, Mode.WORK, "2.1.347")
        assert not probe_passed(path, runner, Mode.READ, "")

    def test_config_change_needs_new_probe(self, settings: Settings, tmp_path: Path):
        path = tmp_path / "steward.db"
        save_probe(
            path, ProbeReport("claude", Mode.READ, "1", fingerprint(ClaudeRunner(settings), Mode.READ), ())
        )
        changed = ClaudeRunner(settings.model_copy(update={"snow_instance": "other.example.com"}))
        assert not probe_passed(path, changed, Mode.READ, "1")

    def test_failed_probe_removes_approval(self, settings: Settings, tmp_path: Path):
        runner, path = ClaudeRunner(settings), tmp_path / "steward.db"
        mark = fingerprint(runner, Mode.READ)
        save_probe(path, ProbeReport("claude", Mode.READ, "1", mark, ()))
        save_probe(path, ProbeReport("claude", Mode.READ, "1", mark, ("broken",)))
        assert not probe_passed(path, runner, Mode.READ, "1")

    def test_a_broken_record_approves_nothing(self, settings: Settings, tmp_path: Path):
        path = tmp_path / "steward.db"
        path.write_text("not a sqlite db")
        assert not probe_passed(path, ClaudeRunner(settings), Mode.READ, "1")

    def test_runs_start_only_on_the_probed_version(self, settings, monkeypatch: pytest.MonkeyPatch):
        runner = ClaudeRunner(settings)
        monkeypatch.setattr(probe_module, "installed_version", lambda runner: "2.1.347")
        with pytest.raises(RunRefused, match=r"claude 2\.1\.347 has not passed `steward probe` in read mode"):
            probed_version(runner, Mode.READ)
        record = ProbeReport("claude", Mode.READ, "2.1.347", fingerprint(runner, Mode.READ), ())
        save_probe(settings.db_path, record)
        assert probed_version(runner, Mode.READ) == "2.1.347"
        with pytest.raises(RunRefused, match="in work mode"):
            probed_version(runner, Mode.WORK)


def test_fingerprint_ignores_how_python_was_started(settings: Settings, monkeypatch: pytest.MonkeyPatch):
    before = fingerprint(ClaudeRunner(settings), Mode.READ)
    monkeypatch.setattr("sys.executable", "/somewhere/else/python3")
    assert fingerprint(ClaudeRunner(settings), Mode.READ) == before
