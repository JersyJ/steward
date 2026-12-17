import os
import subprocess
from pathlib import Path

import pytest

from steward import cli
from steward.profile import PROFILE_ENV, get_profile

PROFILE = """private_words = ["Jane Colleague"]

[owner]
name = "Ann Example"
short_name = "Ann"
address = "ann@example.com"
"""


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, example_profile: Path) -> Path:
    example_profile.write_text(PROFILE)
    get_profile.cache_clear()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    return work


def leaks(*args: str) -> int:
    return cli.main(["leaks", *args])


def test_each_word_is_printed_with_file_and_line(folder: Path, capsys: pytest.CaptureFixture[str]):
    Path("notes.md").write_text("Fine.\nAsk JANE colleague.\nMail Ann@Example.com\n")
    assert leaks("notes.md") == 1
    assert capsys.readouterr().out.splitlines() == [
        "notes.md:2: jane colleague",
        "notes.md:3: ann",
        "notes.md:3: ann@example.com",
        "notes.md:3: example.com",
    ]


def test_clean_files_pass(folder: Path, capsys: pytest.CaptureFixture[str]):
    Path("clean.py").write_text("print('hello')\n")
    assert leaks("clean.py") == 0
    assert capsys.readouterr().out == ""


def test_binary_files_are_left_out(folder: Path):
    Path("icon.png").write_bytes(b"\x89PNG\0Ann Example")
    assert leaks("icon.png") == 0


def test_only_the_authors_list_of_pyproject_is_left_out(folder: Path, capsys: pytest.CaptureFixture[str]):
    text = '[project]\nauthors = [\n    { name = "Ann Example" }\n]\ndescription = "For Jane Colleague"\n'
    Path("pyproject.toml").write_text(text)
    Path("other.toml").write_text(text)
    assert leaks("pyproject.toml", "other.toml") == 1
    assert capsys.readouterr().out.splitlines() == [
        "pyproject.toml:5: jane colleague",
        "other.toml:3: ann",
        "other.toml:3: ann example",
        "other.toml:5: jane colleague",
    ]


def test_a_commit_message_is_scanned_as_git_stores_it(folder: Path, capsys: pytest.CaptureFixture[str]):
    lines = [
        "Fix the tests",
        "",
        "Asked by Jane Colleague.",
        "# Please enter the commit message. Ann Example",
        "# ------------------------ >8 ------------------------",
        "-Ann Example",
    ]
    Path("COMMIT_EDITMSG").write_text("\n".join(lines) + "\n")
    Path("message.txt").write_text("\n".join(lines) + "\n")
    assert leaks("COMMIT_EDITMSG", "message.txt") == 1
    assert capsys.readouterr().out.splitlines() == [
        "COMMIT_EDITMSG:3: jane colleague",
        "message.txt:3: jane colleague",
        "message.txt:4: ann",
        "message.txt:4: ann example",
        "message.txt:6: ann",
        "message.txt:6: ann example",
    ]


def test_all_files_scans_what_git_tracks(folder: Path, capsys: pytest.CaptureFixture[str]):
    subprocess.run(["git", "init", "-q"], check=True)
    Path("tracked.md").write_text("Jane Colleague\n")
    Path("untracked.md").write_text("Jane Colleague\n")
    subprocess.run(["git", "add", "tracked.md"], check=True)
    assert leaks("--all-files") == 1
    assert capsys.readouterr().out == "tracked.md:1: jane colleague\n"


def test_without_a_profile_it_skips(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv(PROFILE_ENV, str(folder / "none.toml"))
    Path("notes.md").write_text("Jane Colleague\n")
    assert leaks("notes.md") == 0
    assert capsys.readouterr().out.startswith("steward leaks: skipped, no profile at ")


def test_an_invalid_profile_fails(folder: Path, example_profile: Path):
    example_profile.write_text("[owner]\n")
    get_profile.cache_clear()
    Path("notes.md").write_text("text\n")
    assert leaks("notes.md") == 2


@pytest.mark.parametrize("args", [(), ("missing.md",)])
def test_no_files_or_an_unreadable_one_fails(folder: Path, args: tuple[str, ...]):
    assert leaks(*args) != 0
