import datetime as dt
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from steward import cli
from steward.brain import (
    MARKER,
    TEMPLATE,
    BrainError,
    Consolidation,
    Prompt,
    Repo,
    clean_remote,
    init,
    repo_table,
    search,
    survey,
)
from steward.profile import PROFILE_ENV, Profile, get_profile

DAY_MS = 1_797_323_400_000
"""2026-12-15 in milliseconds."""


@pytest.fixture(autouse=True)
def git_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Git in tmp folders only: a test identity, no signing, no global or system config, and none of the
    variables a git hook sets, which would point git at the outer repository."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").write_text("[user]\n\tname = Ann Example\n\temail = ann@example.com\n")


def git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(folder), *args], capture_output=True, text=True, check=True
    ).stdout


def commit_all(folder: Path, message: str = "Start") -> None:
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", message)


def test_init_copies_the_template_and_makes_a_repository(tmp_path: Path):
    home = tmp_path / "home"
    folder = home / "notes"
    init(folder, home=home)
    copied = sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if ".git" not in path.parts)
    expected = sorted(str(path.relative_to(TEMPLATE)) for path in TEMPLATE.rglob("*"))
    assert copied == expected
    assert git(folder, "branch", "--show-current").strip() == "main"
    claude = (folder / "assistant/CLAUDE.md").read_text()
    assert "@~/notes/index.md" in claude
    assert "~/brain" not in claude


def test_init_accepts_an_empty_folder_and_refuses_a_used_one(tmp_path: Path):
    folder = tmp_path / "brain"
    folder.mkdir()
    init(folder, home=tmp_path)
    with pytest.raises(BrainError, match="not an empty folder"):
        init(folder, home=tmp_path)
    file = tmp_path / "file"
    file.write_text("x")
    with pytest.raises(BrainError, match="not an empty folder"):
        init(file, home=tmp_path)


def test_the_init_command_reports_a_used_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    (tmp_path / "x").write_text("x")
    assert cli.main(["brain", "init", str(tmp_path)]) == cli.EXIT_USAGE
    assert "not an empty folder" in capsys.readouterr().err


def write_stores(home: Path, windows: Path) -> None:
    (home / ".claude").mkdir(parents=True)
    history = [
        {"display": "fix the deploy workflow", "timestamp": DAY_MS, "project": "/work/api"},
        {"display": "rename the old thesis chapter", "timestamp": DAY_MS, "project": "/work/old-thesis"},
        {"display": "fix the lessons page workflow", "timestamp": DAY_MS, "project": "/work/brain"},
        {"display": "", "timestamp": DAY_MS, "project": "/work/api"},
    ]
    lines = [json.dumps(entry) for entry in history]
    (home / ".claude/history.jsonl").write_text("\n".join([*lines, "not json"]) + "\n")
    store = windows / "someone/AppData/Roaming/Code/User/workspaceStorage/abc"
    (store / "chatSessions").mkdir(parents=True)
    (store / "workspace.json").write_text(json.dumps({"folder": "file:///c%3A/work/site"}))
    session = {"requests": [{"message": {"text": "Deploy the site"}, "timestamp": DAY_MS - 86_400_000}]}
    (store / "chatSessions/one.json").write_text(json.dumps(session))
    (home / ".copilot").mkdir()
    with sqlite3.connect(home / ".copilot/session-store.db") as db:
        db.execute("create table sessions (id text, cwd text, repository text)")
        db.execute("create table turns (session_id text, user_message text, timestamp text)")
        db.execute("insert into sessions values ('s', '/work/cli', 'org/cli')")
        db.execute("insert into turns values ('s', 'deploy it again', '2026-12-16T08:00:00')")


def test_history_reads_all_three_assistants_newest_first(tmp_path: Path):
    home, windows = tmp_path / "home", tmp_path / "windows"
    write_stores(home, windows)
    hits = search("deploy", home, ["old-thesis"], windows_users=windows)
    assert [(hit.tool, hit.repo) for hit in hits] == [
        ("copilot-cli", "cli"),
        ("claude-code", "api"),
        ("vscode-copilot", "site"),
    ]
    assert search("thesis", home, ["old-thesis"], windows_users=windows) == []
    assert len(search("deploy", home, [], repo="API", windows_users=windows)) == 1
    assert len(search("deploy", home, [], since="2026-12-16", windows_users=windows)) == 1


def test_history_skips_whole_project_names_only(tmp_path: Path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    entry = {"display": "run the build", "timestamp": DAY_MS, "project": "/work/rebuild-x"}
    (home / ".claude/history.jsonl").write_text(json.dumps(entry) + "\n")
    assert len(search("build", home, ["build"], windows_users=tmp_path / "none")) == 1
    assert search("build", home, ["rebuild-x"], windows_users=tmp_path / "none") == []


def test_a_prompt_line_is_one_short_line():
    line = Prompt("2026-12-15", "claude-code", "api", "first\n\nsecond " + "x" * 500).line()
    assert line.startswith("2026-12-15 | claude-code | api | first second x")
    assert len(line) == len("2026-12-15 | claude-code | api | ") + 400


def test_the_history_command_uses_the_profile_skip_list(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    path = Path(os.environ[PROFILE_ENV])
    path.write_text(path.read_text().replace('["old-thesis"]', '["old-thesis", "brain"]'))
    get_profile.cache_clear()
    home = tmp_path / "home"
    write_stores(home, tmp_path / "windows")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("steward.brain.WINDOWS_USERS", tmp_path / "none")
    assert cli.main(["brain", "history", "thesis|workflow"]) == 0
    out = capsys.readouterr().out
    assert "fix the deploy workflow" in out
    assert "fix the lessons page workflow" in out
    assert "thesis chapter" not in out
    assert "-- 2 matches, showing 2" in out


@pytest.mark.parametrize(
    ("url", "clean"),
    [
        ("https://user:token@example.com/org/repo.git", "https://example.com/org/repo"),
        ("git@example.com:org/repo.git", "example.com:org/repo"),
        ("https://example.com/org/repo", "https://example.com/org/repo"),
    ],
)
def test_remotes_lose_their_credentials(url: str, clean: str):
    assert clean_remote(url) == clean


def test_repos_lists_git_folders_busiest_first(tmp_path: Path):
    for name, commits in (("quiet", 1), ("busy", 2), ("old-thesis", 3)):
        folder = tmp_path / name
        folder.mkdir()
        git(folder, "init", "-q")
        (folder / "README.md").write_text(f"intro\n# The {name} | tool\n")
        for number in range(commits):
            (folder / "f").write_text(str(number))
            commit_all(folder, f"c{number}")
    git(tmp_path / "busy", "remote", "add", "origin", "https://user:token@example.com/org/busy.git")
    (tmp_path / "plain").mkdir()
    hidden = tmp_path / ".plugin"
    hidden.mkdir()
    git(hidden, "init", "-q")
    (hidden / "f").write_text("x")
    commit_all(hidden)
    repos = survey(tmp_path, {"old-thesis"}, tmp_path)
    today = dt.date.today().isoformat()
    assert repos == [
        Repo(2, today, "~/busy", "https://example.com/org/busy", "The busy - tool"),
        Repo(1, today, "~/quiet", "none", "The quiet - tool"),
    ]
    table = repo_table(repos).splitlines()
    assert table[0] == "| Commits (90 d) | Last commit | Folder | Remote | README title |"
    assert table[2] == f"| 2 | {today} | `~/busy` | https://example.com/org/busy | The busy - tool |"


def make_brain(tmp_path: Path) -> Path:
    brain = tmp_path / "brain"
    init(brain, home=tmp_path)
    commit_all(brain)
    return brain


def write_session(home: Path, project: str, *messages: tuple[str, str]) -> None:
    folder = home / ".claude/projects" / project
    folder.mkdir(parents=True, exist_ok=True)
    entries = [
        {
            "timestamp": "2026-12-15T09:00:00Z",
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        }
        for role, text in messages
    ]
    entries.append(
        {
            "type": "queue-operation",
            "operation": "enqueue",
            "content": "and the tests",
            "timestamp": "2026-12-15T09:05:00Z",
        }
    )
    (folder / "s1.jsonl").write_text("\n".join(json.dumps(entry) for entry in entries) + "\n")


def test_the_session_digest_keeps_prompts_and_replies_without_harness_text(tmp_path: Path):
    home = tmp_path / "home"
    write_session(
        home,
        "-work-api",
        ("user", "Fix it <system-reminder>hidden</system-reminder>"),
        ("assistant", "Done."),
    )
    write_session(home, "-work-old-thesis", ("user", "Private"))
    write_session(home, "-work-earlier", ("user", f"{MARKER} Ann"))
    consolidation = Consolidation(tmp_path / "brain", "Ann", ["old-thesis"], home)
    out = tmp_path / "sessions.md"
    assert consolidation.session_digest(dt.date(2026, 12, 15), out) == 1
    text = out.read_text()
    assert "===== session -work-api / s1 =====" in text
    assert "Ann: Fix it\n" in text
    assert "assistant: Done." in text
    assert "Ann: and the tests" in text
    assert "hidden" not in text
    assert "Private" not in text


def test_consolidation_skips_the_last_folder_name_only(tmp_path: Path):
    home = tmp_path / "home"
    write_session(home, "-home-ann-rebuild-x", ("user", "Fix the pipeline"))
    write_session(home, "-home-ann-build", ("user", "Private"))
    consolidation = Consolidation(tmp_path / "brain", "Ann", ["build"], home)
    out = tmp_path / "sessions.md"
    assert consolidation.session_digest(dt.date(2026, 12, 15), out) == 1
    text = out.read_text()
    assert "Fix the pipeline" in text
    assert "Private" not in text


class FakeCli:
    """Runs git for real and stands in for headless copilot/claude, writing `edits` into its folder."""

    def __init__(self, edits: dict[str, str]) -> None:
        self.edits = edits
        self.argv: list[str] = []
        self.stdin: str = ""

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] not in {"claude", "copilot"}:
            check = kwargs.pop("check", False)
            return subprocess.run(argv, check=check, **kwargs)
        self.argv = argv
        self.stdin = str(kwargs.get("input", ""))
        folder = Path(str(kwargs["cwd"]))
        for name, text in self.edits.items():
            (folder / name).write_text(text)
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_consolidation_commits_on_a_review_branch_and_never_on_main(tmp_path: Path):
    brain = make_brain(tmp_path)
    main_before = git(brain, "rev-parse", "main")
    cli_runner = FakeCli({"lessons.md": "# Lessons\n\nA new lesson.\n"})
    consolidation = Consolidation(brain, "Ann", [], tmp_path / "home", cli_runner)
    work = tmp_path / "work"
    work.mkdir()
    branch = consolidation.propose("prompt", dt.date(2026, 12, 15), work)
    assert branch is not None
    assert branch.startswith("consolidate/")
    assert git(brain, "rev-parse", "main") == main_before
    assert git(brain, "branch", "--show-current").strip() == "main"
    assert git(brain, "diff", "--name-only", f"main...{branch}").split() == ["lessons.md"]
    assert git(brain, "worktree", "list").count("\n") == 1
    assert cli_runner.argv[0] == "copilot" and cli_runner.stdin == "prompt"
    assert "write" in cli_runner.argv[cli_runner.argv.index("--allow-tool") + 1 :]


def test_no_edits_leave_no_branch(tmp_path: Path):
    brain = make_brain(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    assert Consolidation(brain, "Ann", [], tmp_path, FakeCli({})).propose("p", dt.date.today(), work) is None
    assert git(brain, "branch", "--list", "consolidate/*") == ""


def test_uncommitted_inbox_notes_stop_the_consolidation(tmp_path: Path):
    brain = make_brain(tmp_path)
    (brain / "inbox/note.md").write_text("remember this")
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(BrainError, match="uncommitted notes"):
        Consolidation(brain, "Ann", [], tmp_path, FakeCli({"x.md": "x"})).propose("p", dt.date.today(), work)
    assert git(brain, "branch", "--list", "consolidate/*") == ""


def test_the_prompt_names_the_owner_and_the_inbox_notes(tmp_path: Path):
    brain = make_brain(tmp_path)
    (brain / "inbox/note.md").write_text("remember this")
    consolidation = Consolidation(brain, "Ann", [], tmp_path)
    notes = consolidation.inbox_notes()
    assert [note.name for note in notes] == ["note.md"]
    text = consolidation.prompt(dt.date(2026, 12, 15), tmp_path / "w", "", tmp_path / "s.md", notes)
    assert text.startswith(f"{MARKER} Ann in {tmp_path / 'w' / 'brain'}")
    assert f"- {tmp_path / 'w' / 'brain' / 'inbox' / 'note.md'}" in text
    assert "-m steward.cli brain history" in text
    assert os.sep + "brain" in text
