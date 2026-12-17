import argparse
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from steward.config import Settings
from steward.profile import Profile, ProfileError, load_profile, profile_path
from steward.setup import UNITS, Link, State, checkout_problem, enabled, plan

TOOLS = ("claude", "copilot", "uv", "gh", "m365")
OPTIONAL_TOOLS = ("az", "gcloud", "snow")
GH_TIMEOUT = 30.0
EXIT_FAILED = 1

Run = Callable[..., subprocess.CompletedProcess[str]]
Which = Callable[[str], str | None]


@dataclass(frozen=True)
class Check:
    """One line of `steward doctor`.

    Attributes:
        name: What was checked.
        ok: It is fine.
        detail: Where it was found, or what to do.
        optional: A failure is only a note.
    """

    name: str
    ok: bool
    detail: str
    optional: bool = False

    @property
    def result(self) -> str:
        """ok, FAILED, or missing for an optional check."""
        if self.ok:
            return "ok"
        return "missing" if self.optional else "FAILED"


@dataclass
class Doctor:
    """Checks that the laptop is set up for the steward. It only reads.

    Attributes:
        home: The home folder whose links and units are checked.
        which: Finds a program on PATH.
        run: Runs a program.
        settings: Optional custom Settings factory (for tests); defaults to `Settings.from_profile`.
        units: The systemd units of the repository.
    """

    home: Path
    which: Which = shutil.which
    run: Run = subprocess.run
    settings: Callable[[], Settings] | None = None
    units: Path = UNITS

    def checks(self) -> list[Check]:
        """Every check, in the order of the setup steps."""
        checks: list[Check] = []
        try:
            profile: Profile | None = load_profile()
            checks.append(Check("profile", True, str(profile_path())))
        except ProfileError as error:
            profile = None
            checks.append(Check("profile", False, str(error).splitlines()[0]))
        problem = checkout_problem(self.units.parents[1], self.home)
        checks.append(Check("checkout", not problem, problem or str(self.units.parents[1])))
        settings, settings_check = self._settings(profile)
        active_runners = (
            {settings.runner, settings.work_runner} if settings is not None else {"claude", "copilot"}
        )
        m365_on = settings.m365_enabled if settings is not None else True
        gh_on = bool(profile.github.login) if profile is not None else True
        checks += [
            self._tool(
                name,
                settings,
                optional=(
                    (name in {"claude", "copilot"} and name not in active_runners)
                    or (name == "m365" and not m365_on)
                    or (name == "gh" and not gh_on)
                ),
            )
            for name in TOOLS
        ]
        checks += [self._tool(name, settings, optional=True) for name in OPTIONAL_TOOLS]
        if profile is None:
            return [*checks, Check("gh, brain, links", False, "need a valid profile"), settings_check]
        if gh_on:
            checks.append(self._gh(profile.github.host))
        brain = profile.brain.path
        checks.append(
            Check("brain", True, str(brain))
            if (brain / "index.md").is_file()
            else Check("brain", False, f"no index.md in {brain}: run steward brain init")
        )
        links = plan(self.home, brain, self.units)
        checks.append(_links("assistant links", [link for link in links if not link.unit]))
        checks.append(self._units([link for link in links if link.unit], profile.steward.id))
        checks.append(settings_check)
        return checks

    def _settings(self, profile: Profile | None) -> tuple[Settings | None, Check]:
        try:
            if self.settings is not None:
                settings = self.settings()
            elif profile is not None:
                settings = Settings.from_profile(profile)
            else:
                settings = Settings()
        except ValidationError as error:
            names = ", ".join(".".join(str(part) for part in problem["loc"]) for problem in error.errors())
            return None, Check("daemon settings", False, f"invalid: {names}")
        if profile is None:
            return settings, Check("inbox connection", False, "need a valid profile")
        if not profile.steward.inbox_url or not profile.steward.read_token():
            return settings, Check(
                "inbox connection",
                False,
                "set [steward].inbox_url and a readable [steward].token_file in profile",
            )
        return settings, Check("inbox connection", True, profile.steward.inbox_url)

    def _tool(self, name: str, settings: Settings | None, *, optional: bool = False) -> Check:
        """A program on PATH, or at the path the settings give it."""
        configured = getattr(settings, name, None) if settings else None
        if isinstance(configured, Path) and configured.is_absolute() and os.access(configured, os.X_OK):
            return Check(name, True, str(configured), optional)
        found = self.which(name)
        return Check(name, bool(found), found or "not found", optional)

    def _gh(self, host: str) -> Check:
        """Whether gh is signed in to the profile's host; its output names token scopes and is not shown."""
        name = f"gh signed in ({host})"
        try:
            done = self.run(
                ["gh", "auth", "status", "--hostname", host],
                capture_output=True,
                text=True,
                timeout=GH_TIMEOUT,
                check=False,
            )
        except OSError, subprocess.TimeoutExpired:
            return Check(name, False, "gh did not answer")
        return Check(
            name, done.returncode == 0, "" if done.returncode == 0 else f"run gh auth login -h {host}"
        )

    def _units(self, links: list[Link], steward_id: str) -> Check:
        """The systemd unit template linked and the profile's instance enabled."""
        check = _links("systemd units", links)
        off = [unit for unit, on in enabled(self.home, steward_id).items() if not on]
        if check.ok and off:
            return Check("systemd units", False, f"not enabled: {', '.join(off)} (run steward setup --yes)")
        return check


def _links(name: str, links: list[Link]) -> Check:
    """All links in place, or how many are missing and in conflict."""
    missing = sum(link.state is State.MISSING for link in links)
    conflicts = sum(link.state is State.CONFLICT for link in links)
    if missing or conflicts:
        return Check(name, False, f"{missing} to create, {conflicts} in conflict: run steward setup")
    return Check(name, True, f"{len(links)} in place")


def report(checks: list[Check]) -> int:
    """Print the checks as a table; 1 when a check that is not optional failed."""
    width = max(len(check.name) for check in checks)
    print(f"{'Check':<{width}}  {'Result':<7}  Detail")
    for check in checks:
        print(f"{check.name:<{width}}  {check.result:<7}  {check.detail}")
    return EXIT_FAILED if any(not check.ok and not check.optional for check in checks) else 0


def add_command(commands: argparse._SubParsersAction) -> None:
    """Register `steward doctor`."""
    command = commands.add_parser(
        "doctor",
        help="Check the setup: profile, programs, gh sign-in, brain, links, units and worker settings.",
        description="Only reads. Exits with 1 when a check failed; snow is optional.",
    )
    command.set_defaults(handler=lambda args: report(Doctor(Path.home()).checks()))
