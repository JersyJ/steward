import argparse
import asyncio
import getpass
import os
import pwd
import re
import signal
import sys
import time
from pathlib import Path
from urllib.parse import unquote

from pydantic import ValidationError

from steward import brain, doctor, setup
from steward.config import DEFAULT_M365, Settings, configure_logging, get_settings
from steward.db import LocalDB
from steward.inbox.accounts import SLUG_PATTERN, make_token
from steward.inbox.models import ITEM_ID
from steward.inbox.passwords import hash_password
from steward.leaks import run_leaks
from steward.probe import probe, save_probe
from steward.profile import (
    ProfileError,
    find_profile_by_steward_id,
    get_profile,
    select_profile,
)
from steward.runner import RUNNERS, Runner, ssh_agent
from steward.tools import Mode
from steward.watch import StewardWatch
from steward.watch import commands as watch_commands
from steward.watch.core import configure
from steward.worker import Worker, continue_argv, work_session

EXIT_FAILED = 1
EXIT_USAGE = 2

MIN_PASSWORD_LENGTH = 16

CONTINUE_LINK = re.compile(
    rf"steward://continue/?\?steward=(?P<steward>{SLUG_PATTERN[1:-1]})&item=(?P<item_id>{ITEM_ID})/?"
)
"""Inbox 'Open in terminal' link after one percent-decoding: only a steward slug and item id may appear."""

LOGIN_HOP = 'exec "$0" -m steward.cli continue --steward "$1" "$2"'
"""Fixed shell text for `steward open`: Python, steward slug and item id are arguments, never code."""

FALLBACK_SHELL = "/bin/sh"


def _load_settings() -> Settings | None:
    """Laptop settings for the active profile, or None after printing one line per invalid setting."""
    try:
        settings = get_settings()
    except ValidationError as error:
        for problem in error.errors():
            name = ".".join(str(part) for part in problem["loc"])
            print(f"Setting {name}: {problem['msg']}", file=sys.stderr)
        return None
    configure_logging(settings.log_level)
    return settings


def _profile_loads() -> bool:
    """True when the profile validates; else print why, so the daemon never starts on a broken profile."""
    try:
        get_profile()
    except ProfileError as error:
        print(error, file=sys.stderr)
        return False
    return True


def _probe(args: argparse.Namespace) -> int:
    settings = _load_settings()
    if settings is None:
        return EXIT_USAGE
    failed = False
    if args.runner or args.mode:
        pairs = [
            (RUNNERS[name](settings), mode)
            for name in (args.runner or list(RUNNERS))
            for mode in (args.mode or list(Mode))
            if mode in RUNNERS[name](settings).modes
        ]
    else:
        pairs = [
            (RUNNERS[settings.runner](settings), Mode.READ),
            (RUNNERS[settings.work_runner](settings), Mode.WORK),
        ]
    for runner, mode in pairs:
        report = probe(runner, mode)
        save_probe(settings.db_path, report)
        verdict = "passed" if report.passed else "FAILED"
        print(f"{runner.name} {mode} ({report.version or 'version unknown'}): {verdict}")
        for problem in report.problems:
            print(f"  - {problem}")
        failed = failed or not report.passed
    return EXIT_FAILED if failed else 0


def build_parser() -> argparse.ArgumentParser:
    """The `steward` command line."""
    parser = argparse.ArgumentParser(prog="steward", description="Steward daemon, Watch and inbox tools.")
    parser.add_argument(
        "-p",
        "--profile",
        type=Path,
        default=None,
        help="Path to the profile TOML (defaults to $STEWARD_PROFILE or ~/.config/steward/profile.toml).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "probe",
        help="Check that headless runs see only their mode's tools and cannot send.",
        description="Runs a test prompt that asks for sends, a shell command, a file write and a web fetch, "
        "and checks the CLI's own events. Makes real model calls; the refs it uses do not exist.",
    )
    check.add_argument("--runner", action="append", choices=list(RUNNERS), help="Default: all.")
    check.add_argument(
        "--mode",
        action="append",
        type=Mode,
        choices=list(Mode),
        help="Default: every mode the runner has (work: Claude Code only).",
    )
    check.set_defaults(handler=_probe)

    password = commands.add_parser(
        "hash-password",
        help="Print a user login password hash for accounts.toml.",
        description=f"Asks for the password twice (at least {MIN_PASSWORD_LENGTH} characters) and prints "
        "its scrypt hash. The password itself is never printed or stored.",
    )
    password.set_defaults(handler=_hash_password)

    token = commands.add_parser(
        "make-token",
        help="Generate a steward bearer token (for token_file) and its sha256 hash (for accounts.toml).",
    )
    token.set_defaults(handler=_make_token)

    daemon = commands.add_parser(
        "run",
        help="Run the unified steward daemon: scheduled Watch, planning, WebSocket sync and presses.",
        description="Connects outbound to [steward].inbox_url over WebSocket with [steward].token_file, runs "
        "Steward Watch on the profile's schedule in isolated subprocesses, plans new items, and executes "
        "approved button presses.",
    )
    daemon.add_argument(
        "--no-watch",
        action="store_true",
        help="Do not schedule Steward Watch subprocesses (only sync over WebSocket and handle presses).",
    )
    daemon.set_defaults(handler=_run)

    resume = commands.add_parser(
        "continue",
        help="Open an item's session in this terminal, as the inbox's Continue command does.",
    )
    resume.add_argument(
        "--steward",
        default="",
        help="Steward slug in ~/.config/steward/ that owns this item (ignored when --profile is given).",
    )
    resume.add_argument("item_id", help="The item id the inbox shows, for example 2026-12-15T09:30#7.")
    resume.set_defaults(handler=_continue)

    link = commands.add_parser(
        "open",
        help="Open a steward://continue?steward=<slug>&item=<id> link in your login shell.",
    )
    link.add_argument(
        "url", help="For example steward://continue?steward=work&item=2026-12-15T09%%3A30%%237."
    )
    link.set_defaults(handler=_open)

    watch = commands.add_parser(
        "watch",
        help="Steward Watch: check for new work, or run one of its commands.",
        description="Without a command, runs one read-only check and commits results to steward.db. "
        "Commands: find, sent, answer, snooze, open, mute, unmute, mutes, away.",
    )
    watch_commands.add_arguments(watch)
    watch.set_defaults(handler=_watch, parser=watch)

    leaks = commands.add_parser(
        "leaks",
        help="Look for the profile's names, addresses, ids and hosts in files; exit 1 on any.",
    )
    leaks.add_argument("--all-files", action="store_true", help="Scan every file git tracks.")
    leaks.add_argument("files", nargs="*", type=Path, help="Files to scan.")
    leaks.set_defaults(handler=run_leaks)

    _register_optional_pim(commands)
    brain.add_command(commands)
    setup.add_command(commands)
    doctor.add_command(commands)
    return parser


def _register_optional_pim(commands: argparse._SubParsersAction) -> None:
    """Register `steward pim` and `steward morning` if the optional `[pim]` extra (`httpx2`) is installed."""
    try:
        from steward import morning, pim
    except ModuleNotFoundError:
        for name in ("pim", "morning"):
            sub = commands.add_parser(name, help=f"Optional {name} tool (requires `uv sync --extra pim`).")
            sub.set_defaults(
                handler=lambda _args, n=name: (
                    print(
                        f"`steward {n}` requires the optional pim extra: uv sync --extra pim", file=sys.stderr
                    )
                    or EXIT_USAGE
                )
            )
        return
    pim.add_command(commands)
    morning.add_command(commands)


def link_target(url: str) -> tuple[str, str] | None:
    """Return `(steward_slug, item_id)` from a `steward://continue` link, or None for any other text."""
    match = CONTINUE_LINK.fullmatch(unquote(url))
    return (match["steward"], match["item_id"]) if match else None


def _open(args: argparse.Namespace) -> int:
    parsed = link_target(args.url)
    if parsed is None:
        print("Not a valid steward://continue?steward=<slug>&item=<id> link.", file=sys.stderr)
        return EXIT_USAGE
    steward_slug, item_id = parsed
    shell = pwd.getpwuid(os.getuid()).pw_shell or FALLBACK_SHELL
    os.execv(shell, [shell, "-l", "-i", "-c", LOGIN_HOP, sys.executable, steward_slug, item_id])
    return 0


def _resolve_continue_profile(args: argparse.Namespace) -> bool:
    if args.steward and args.profile is None:
        found = find_profile_by_steward_id(args.steward)
        if found is None:
            print(
                f"Steward {args.steward!r} is not configured on this machine (~/.config/steward/).",
                file=sys.stderr,
            )
            return False
        select_profile(found)
        get_settings.cache_clear()
    return _profile_loads()


def _continue(args: argparse.Namespace) -> int:
    if not _resolve_continue_profile(args) or (settings := _load_settings()) is None:
        return EXIT_USAGE
    db = LocalDB(settings.db_path)
    watch = StewardWatch(settings.m365, db=db)
    item = next((item for item in watch.open_items() if item.id == args.item_id), None)
    if item is None:
        print(f"{args.item_id} is not an open Steward Watch item.", file=sys.stderr)
        return EXIT_USAGE
    work = work_session(settings, db, item)
    work_cli = RUNNERS[settings.work_runner](settings)
    runner: Runner = work_cli if work else RUNNERS[settings.runner](settings)
    folder = Path(work.folder) if work else settings.workdir
    if not runner.executable.is_absolute() or not os.access(runner.executable, os.X_OK):
        print(f"{runner.executable} is not an absolute path to a program.", file=sys.stderr)
        return EXIT_USAGE
    if not folder.is_dir():
        print(f"{folder} is not a folder.", file=sys.stderr)
        return EXIT_USAGE
    if work:
        argv = work_cli.resume_work(work.session)
        os.environ.update(ssh_agent(settings.ssh_agent_env))
    else:
        argv = continue_argv(runner, item, watch.describe(item), db.has_session(runner.name, item.id))
        db.start_session(runner.name, item.id, time.time())
    os.chdir(folder)
    os.execv(argv[0], argv)
    return 0


def _run(args: argparse.Namespace) -> int:
    if not _profile_loads():
        return EXIT_USAGE
    settings = _load_settings()
    if settings is None:
        return EXIT_USAGE
    profile = get_profile()
    url = profile.steward.inbox_url
    token = profile.steward.read_token()
    if not url or not token:
        print(
            "Set [steward].inbox_url and a readable [steward].token_file in your profile TOML.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    db = LocalDB(settings.db_path)
    runner = RUNNERS[settings.runner](settings)
    worker = Worker(settings, StewardWatch(settings.m365, db=db), runner, db=db)

    async def _main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _stop() -> None:
            stop.set()
            signal.signal(signal.SIGINT, signal.SIG_DFL)

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _stop)
        await worker.run_forever(url, token, stop, run_watch=not args.no_watch)

    asyncio.run(_main())
    return 0


def _watch(args: argparse.Namespace) -> int:
    try:
        m365 = get_settings().m365
    except ValidationError:
        m365 = DEFAULT_M365
    configure(m365)
    return watch_commands.main(args, args.parser)


def _hash_password(args: argparse.Namespace) -> int:
    first = getpass.getpass("Password: ")
    if len(first) < MIN_PASSWORD_LENGTH:
        print(f"Use at least {MIN_PASSWORD_LENGTH} characters.", file=sys.stderr)
        return EXIT_USAGE
    if getpass.getpass("Again: ") != first:
        print("The two passwords differ.", file=sys.stderr)
        return EXIT_USAGE
    print(hash_password(first))
    return 0


def _make_token(args: argparse.Namespace) -> int:
    raw, digest = make_token()
    print(f"token (put in token_file, mode 600): {raw}")
    print(f"token_hash (put in accounts.toml):   {digest}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point of the `steward` command."""
    args = build_parser().parse_args(argv)
    if args.profile is not None:
        select_profile(args.profile)
        get_settings.cache_clear()
    try:
        return args.handler(args)
    except ProfileError as error:
        print(error, file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
