import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx2
from pydantic import ValidationError

from steward.config import Settings
from steward.pim import HTTP_TIMEOUT, PimError, pim_session
from steward.profile import PimActivation, Profile, get_profile
from steward.runner import ssh_agent

TOKEN_CACHE = Path.home() / ".azure/msal_token_cache.json"
"""az's token cache."""

ARM_TOKEN_TARGET = "management.core.windows.net"
"""The scope of az's Azure Resource Manager access tokens."""

PRIVATE_FILE = 0o600

M365_BEARERS = ("https://ic3", "https://outlook", "https://graph")
"""The m365 browser's tokens that Teams and mail need."""

EXIT_NEEDS_A_LOOK = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 127
"""The exit code a shell gives a program it cannot find."""

Run = Callable[..., subprocess.CompletedProcess[str]]


def refresh_arm_tokens(cache: Path) -> int:
    """Drop az's cached Resource Manager access tokens and return how many.

    az keeps the token it got before a PIM activation, which lacks the new role for up to an hour. Without
    it, the next az command gets a new one with its refresh token; no browser. The cache is rewritten
    atomically and stays readable by its owner only. Tokens are never printed.
    """
    data = json.loads(cache.read_text(encoding="utf-8"))
    tokens = data.get("AccessToken", {})
    old = [key for key, token in tokens.items() if ARM_TOKEN_TARGET in token.get("target", "")]
    for key in old:
        del tokens[key]
    handle, temporary = tempfile.mkstemp(dir=cache.parent)
    try:
        os.fchmod(handle, PRIVATE_FILE)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out)
        Path(temporary).replace(cache)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return len(old)


def m365_signed_in(state: str) -> str | None:
    """Why the m365 browser is not ready, from `m365 teams browser` output, or None when it is signed in."""
    try:
        bearers = json.loads(state).get("bearers", {})
    except ValueError, AttributeError:
        return "not readable: run m365 teams browser"
    left = [seconds for url, seconds in bearers.items() if url.startswith(M365_BEARERS)]
    if not left or min(left) <= 0:
        return "signed out: open the Teams browser and sign in"
    return None


class MorningSettings(Settings):
    """The settings `steward morning` reads (m365 and SSH agent file), without requiring a ServiceNow host.

    snow is optional, so the morning sign-ins must work when SNOW_INSTANCE is not set.
    """

    snow_instance: str = ""


@dataclass
class Morning:
    """The morning sign-ins for the steward's unattended runs. Each step does nothing when it is already fine.

    Attributes:
        profile: Its PIM activations are the PIM steps.
        m365: The m365 program.
        agent_env: The file the shell writes when it starts the SSH agent.
        activate: Activates one PIM group and waits for it; raises PimError.
        token_cache: az's token cache.
        run: Runs a program.
        failed: The steps that need a look.
    """

    profile: Profile
    m365: Path
    agent_env: Path
    activate: Callable[[PimActivation], None]
    token_cache: Path = TOKEN_CACHE
    run: Run = subprocess.run
    failed: list[str] = field(default_factory=list)

    def all(self, *, pim: bool = True) -> int:
        """Run every step and print the summary; 1 when something needs a look."""
        self.ssh_key()
        self.gcloud()
        if pim and self.profile.pim.morning:
            for activation in self.profile.pim.morning:
                self.pim(activation)
            self.azure_tokens()
        self.m365_browser()
        _step("Summary")
        if self.failed:
            print(f"Needs a look: {', '.join(self.failed)}")
            return EXIT_NEEDS_A_LOOK
        print("All set for today.")
        return 0

    def _quiet(self, argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """Run a program and keep its output, which may hold a token, out of the terminal.

        A program that cannot be started exits with 127 and its error as stderr, as in a shell.
        """
        try:
            return self.run(argv, capture_output=True, text=True, check=False, env=env)
        except OSError as error:
            return subprocess.CompletedProcess(argv, EXIT_NOT_FOUND, "", str(error))

    def _interactive(self, argv: list[str], env: dict[str, str] | None = None) -> bool:
        """Run a program in this terminal, for a passphrase or a browser sign-in; False if it cannot start."""
        try:
            return self.run(argv, check=False, env=env).returncode == 0
        except OSError as error:
            print(f"not started: {error}")
            return False

    def ssh_key(self) -> None:
        """Load the signing key into the agent unless it is there."""
        _step("SSH signing key")
        env = {**os.environ, **ssh_agent(self.agent_env)}
        if self._quiet(["ssh-add", "-l"], env).returncode == 0:
            print("loaded")
        elif not self._interactive(["ssh-add"], env):
            self.failed.append("ssh key")

    def gcloud(self) -> None:
        """Sign gcloud in unless it has a valid login."""
        _step("Google Cloud (gcloud)")
        if self._quiet(["gcloud", "auth", "print-access-token"]).returncode == 0:
            account = self._quiet(["gcloud", "config", "get-value", "account"]).stdout.strip()
            print(f"signed in as {account}")
        elif not self._interactive(["gcloud", "auth", "login"]):
            self.failed.append("gcloud")

    def pim(self, activation: PimActivation) -> None:
        """Activate one PIM group of the profile."""
        _step(f"PIM {activation.group} ({activation.tenant}, {activation.hours} h)")
        try:
            self.activate(activation)
        except (PimError, httpx2.HTTPError, OSError, ValueError) as error:
            print(f"error: {error}")
            self.failed.append(f"pim {activation.group}")

    def azure_tokens(self) -> None:
        """Make az fetch Resource Manager tokens that carry the roles just activated."""
        _step("Azure token refresh")
        try:
            dropped = refresh_arm_tokens(self.token_cache)
        except (OSError, ValueError, AttributeError) as error:
            print(f"error: {error}")
            self.failed.append("azure token refresh")
            return
        print(f"dropped {dropped} cached Resource Manager token(s); the next az command fetches new ones")

    def m365_browser(self) -> None:
        """Check that the m365 browser is signed in; it renews its tokens itself."""
        _step("Microsoft 365 browser (m365)")
        done = self._quiet([str(self.m365), "teams", "browser"])
        if done.returncode == EXIT_NOT_FOUND:
            problem: str | None = f"not started: {done.stderr}"
        else:
            problem = m365_signed_in(done.stdout)
        if problem:
            print(problem)
            self.failed.append("m365")
        else:
            print("signed in (the Teams browser renews its tokens itself)")


def _step(title: str) -> None:
    print(f"\n== {title}", flush=True)


def add_command(commands: argparse._SubParsersAction) -> None:
    """Register `steward morning`."""
    morning = commands.add_parser(
        "morning",
        help="The morning sign-ins for the steward's unattended runs: SSH key, gcloud, PIM, m365.",
        description="Each step does nothing when it is already fine. Browser steps open the browser and wait "
        "for you. The PIM groups are pim.morning of the profile. Exits with 1 when something needs a look.",
    )
    morning.add_argument("--no-pim", action="store_true", help="Skip the PIM activations.")
    morning.set_defaults(handler=_morning)


def _morning(args: argparse.Namespace) -> int:
    try:
        settings = MorningSettings()
    except ValidationError as error:
        print(f"The settings are not valid:\n{error}", file=sys.stderr)
        return EXIT_USAGE
    with httpx2.Client(timeout=HTTP_TIMEOUT) as client:
        pim = pim_session(client)

        def activate(activation: PimActivation) -> None:
            pim.activate(activation.group, activation.tenant, activation.hours, activation.reason, yes=True)

        morning = Morning(get_profile(), settings.m365, settings.ssh_agent_env, activate)
        return morning.all(pim=not args.no_pim)
