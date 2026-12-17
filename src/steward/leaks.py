import argparse
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from steward.profile import ProfileError, get_profile, profile_path

EXIT_LEAK = 1
EXIT_USAGE = 2

AUTHORS_FILE = "pyproject.toml"
"""The file whose authors list may name the owner: it is the only text the scan leaves out."""

AUTHORS_KEY = "authors"

BINARY_PROBE = 8000
"""Bytes read for a NUL, as git does, to tell a binary file from text."""

MESSAGE_FILE = "COMMIT_EDITMSG"
"""The commit message file the commit-msg hook passes; git drops its comment lines and the diff below the
scissors line from the stored message, so the scan does too."""

COMMENT = "#"

SCISSORS = "# ------------------------ >8 ------------------------"


@dataclass(frozen=True)
class Hit:
    """A profile word found in a file.

    Attributes:
        path: The file.
        line: The line number, from 1.
        word: The profile word, lower-cased.
    """

    path: Path
    line: int
    word: str


def tracked_files() -> list[Path]:
    """Every file git tracks in the current folder's repository, relative to the current folder."""
    listed = subprocess.run(["git", "ls-files", "-z"], capture_output=True, check=True, text=True).stdout
    return [Path(name) for name in listed.split("\0") if name]


def scan(paths: Iterable[Path], words: frozenset[str]) -> Iterator[Hit]:
    """The hits of `words` in the files, case-insensitive.

    Binary files, the authors list and the parts of a commit message that git does not store are left out.

    Raises:
        OSError: A file cannot be read.
    """
    ordered = sorted(words)
    for path in paths:
        data = path.read_bytes()
        if b"\0" in data[:BINARY_PROBE]:
            continue
        in_authors = False
        message = path.name == MESSAGE_FILE
        for number, line in enumerate(data.decode(errors="replace").splitlines(), start=1):
            if message and line == SCISSORS:
                break
            if message and line.startswith(COMMENT):
                continue
            if path.name == AUTHORS_FILE and line.lstrip().startswith(AUTHORS_KEY):
                in_authors = True
            if in_authors:
                in_authors = "]" not in line
                continue
            lowered = line.lower()
            yield from (Hit(path, number, word) for word in ordered if word in lowered)


def run_leaks(args: argparse.Namespace) -> int:
    """`steward leaks`: print each profile word found in the files; exit 1 on any.

    Without a profile file, as in CI, there is nothing to look for: it says so and passes.
    """
    if not profile_path().exists():
        print(f"steward leaks: skipped, no profile at {profile_path()}")
        return 0
    try:
        words = get_profile().leak_words()
    except ProfileError as error:
        print(error, file=sys.stderr)
        return EXIT_USAGE
    paths = list(args.files)
    if args.all_files:
        try:
            paths += tracked_files()
        except (OSError, subprocess.CalledProcessError) as error:
            print(f"steward leaks: git ls-files failed: {error}", file=sys.stderr)
            return EXIT_USAGE
    if not paths:
        print("steward leaks: give files or --all-files", file=sys.stderr)
        return EXIT_USAGE
    found = False
    try:
        for hit in scan(dict.fromkeys(paths), words):
            print(f"{hit.path}:{hit.line}: {hit.word}")
            found = True
    except OSError as error:
        print(f"steward leaks: {error}", file=sys.stderr)
        return EXIT_LEAK
    return EXIT_LEAK if found else 0
