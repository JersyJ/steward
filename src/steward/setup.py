import argparse
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from steward.config import PROJECT_DIR
from steward.profile import get_profile

UNITS = PROJECT_DIR / "deploy/systemd"
"""The systemd user unit template of the laptop (`steward@.service`)."""

UNIT_TEMPLATE = "steward@{steward_id}.service"
WANTS_DIR = "default.target.wants"

CHECKOUT = "steward"
"""The folder in the home folder that the systemd units run the steward from."""

COPILOT_AGENT = ".agent.md"
"""Copilot CLI's agent files end with it; Claude Code's are plain markdown."""

EXIT_CONFLICT = 1
EXIT_USAGE = 2

Run = Callable[..., subprocess.CompletedProcess[str]]


class State(StrEnum):
    """Where a link of the setup stands."""

    DONE = "in place"
    MISSING = "to create"
    CONFLICT = "CONFLICT"


@dataclass(frozen=True)
class Link:
    """A symbolic link the setup makes.

    Attributes:
        path: Where the link goes.
        target: What it points to.
        unit: The link puts a systemd unit in place.
    """

    path: Path
    target: Path
    unit: bool = False

    @property
    def state(self) -> State:
        """In place when the link already points to the target; a conflict when anything else is there."""
        if self.path.is_symlink():
            return State.DONE if self.path.resolve() == self.target.resolve() else State.CONFLICT
        return State.CONFLICT if self.path.exists() else State.MISSING


def plan(home: Path, brain: Path, units: Path = UNITS) -> list[Link]:
    """Every link that wires the brain and the units into the assistants and systemd.

    The identity layer goes to Claude Code and Copilot CLI, each skill folder to both, `<name>.md` agents to
    Claude Code and `<name>.agent.md` agents to Copilot CLI, and the units to the systemd user folder.
    """
    identity = brain / "assistant/CLAUDE.md"
    links = [
        Link(home / ".claude/CLAUDE.md", identity),
        Link(home / ".copilot/copilot-instructions.md", identity),
    ]
    for skill in _entries(brain / "skills"):
        if skill.is_dir():
            links += [Link(home / f".{cli}/skills" / skill.name, skill) for cli in ("claude", "copilot")]
    for agent in _entries(brain / "assistant/agents"):
        if agent.is_file() and agent.suffix == ".md":
            cli = "copilot" if agent.name.endswith(COPILOT_AGENT) else "claude"
            links.append(Link(home / f".{cli}/agents" / agent.name, agent))
    links += [Link(home / ".config/systemd/user" / unit.name, unit, unit=True) for unit in _entries(units)]
    return links


def _entries(folder: Path) -> list[Path]:
    """The folder's entries in name order, without hidden ones and caches; none when it is missing."""
    if not folder.is_dir():
        return []
    return sorted(entry for entry in folder.iterdir() if not entry.name.startswith((".", "__")))


def unit_name(steward_id: str) -> str:
    """The systemd template instance unit for `steward_id`, e.g. `steward@work.service`."""
    return UNIT_TEMPLATE.format(steward_id=steward_id)


def enabled(home: Path, steward_id: str = "default") -> dict[str, bool]:
    """Whether `steward@<steward_id>.service` is enabled, read from the symlink systemctl enable creates."""
    user = home / ".config/systemd/user"
    unit = unit_name(steward_id)
    return {unit: (user / WANTS_DIR / unit).is_symlink()}


def systemctl_commands(steward_id: str = "default") -> list[list[str]]:
    """The systemctl commands that load `steward@.service` and enable the profile's instance."""
    return [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", unit_name(steward_id)],
    ]


def checkout_problem(project: Path, home: Path) -> str | None:
    """Why the systemd units would not run this checkout, or None when it is the one they run."""
    expected = home / CHECKOUT
    if project.resolve() == expected.resolve():
        return None
    return (
        f"The systemd units run the steward from {expected}, but this checkout is {project}: clone it there."
    )


def setup(
    links: Sequence[Link],
    *,
    apply: bool,
    steward_id: str = "default",
    run: Run = subprocess.run,
) -> int:
    """Print every link and its state; with `apply`, create the missing ones and enable the instance unit."""
    for link in links:
        print(f"{link.state:<10} {link.path} -> {link.target}")
    conflicts = [link for link in links if link.state is State.CONFLICT]
    missing = [link for link in links if link.state is State.MISSING]
    commands = [" ".join(argv) for argv in systemctl_commands(steward_id)]
    if not apply:
        if missing:
            print(f"\n{len(missing)} links to create. Then: {' && '.join(commands)}")
        print("Run again with --yes to apply.")
    else:
        for link in missing:
            link.path.parent.mkdir(parents=True, exist_ok=True)
            link.path.symlink_to(link.target)
            print(f"linked     {link.path}")
        if all(link.state is State.DONE for link in links if link.unit):
            for argv in systemctl_commands(steward_id):
                if run(argv, check=False).returncode != 0:
                    print(f"{' '.join(argv)} failed.", file=sys.stderr)
                    return EXIT_CONFLICT
            print(f"Unit enabled. Start it with: systemctl --user start {unit_name(steward_id)}")
    if conflicts:
        print(
            f"\n{len(conflicts)} conflicts: move those files away, then run steward setup again.",
            file=sys.stderr,
        )
        return EXIT_CONFLICT
    return 0


def add_command(commands: argparse._SubParsersAction) -> None:
    """Register `steward setup`."""
    command = commands.add_parser(
        "setup",
        help="Link the brain's identity layer, skills and agents into Claude Code and Copilot CLI, and "
        "steward@.service into the user systemd folder.",
        description="Without --yes it only lists the links and their state. With --yes it creates the "
        "missing links, then runs systemctl --user daemon-reload and enables steward@<id>.service.",
    )
    command.add_argument("--yes", action="store_true", help="Create the links and enable the unit.")
    command.set_defaults(handler=_setup)


def _setup(args: argparse.Namespace) -> int:
    profile = get_profile()
    brain = profile.brain.path
    if not (brain / "assistant/CLAUDE.md").is_file():
        print(
            f"{brain} has no assistant/CLAUDE.md: run steward brain init first, or set brain.path.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    problem = checkout_problem(PROJECT_DIR, Path.home())
    if problem:
        print(f"{problem} Run steward setup from there.", file=sys.stderr)
        return EXIT_USAGE
    return setup(plan(Path.home(), brain), apply=args.yes, steward_id=profile.steward.id)
