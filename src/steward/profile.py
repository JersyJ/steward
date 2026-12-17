import os
import tomllib
from datetime import time
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

PROFILE_ENV = "STEWARD_PROFILE"
"""Environment variable that points to a profile file."""

STATE_ENV = "STEWARD_STATE"
"""Environment variable that moves a steward's local state folder, for tests and custom setups."""

DEFAULT_PROFILE = Path.home() / ".config/steward/profile.toml"
"""Default profile location: outside the repository, so nothing personal is ever committed."""

DEFAULT_STATE_ROOT = Path.home() / ".local/state/steward"
"""Root folder holding per-steward state folders (<root>/<steward.id>/steward.db and work/)."""

STEWARD_SLUG = r"^[a-z0-9][a-z0-9-]{0,31}$"
"""Pattern of a steward slug, e.g. 'work' or 'personal'."""

INBOX_WS_URL = r"^(wss://[a-z0-9.-]+(:[0-9]+)?(/[^\s]*)?)?$"
"""WebSocket endpoint of the inbox app; TLS is mandatory."""

MAX_PIM_HOURS = 8
"""The longest PIM activation the morning sign-ins ask for."""


def _expand_path(value: object) -> object:
    """Expand '~' on string or Path values."""
    return Path(value).expanduser() if isinstance(value, str | Path) else value


class ProfileError(Exception):
    """The profile file is missing or does not validate; the message says what to fix."""


class Section(BaseModel):
    """A part of the profile: read-only, and an unknown key is an error instead of a silent typo."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class StewardConfig(Section):
    """Identity, inbox connection and concurrency settings of one steward instance.

    Attributes:
        id: Short slug unique per user on the inbox, e.g. 'work' or 'personal'.
        label: Display label shown in the inbox and push notifications; defaults to capitalized `id`.
        inbox_url: WebSocket URL of the inbox (wss://.../api/ws).
        token_file: File holding this steward's bearer token (mode 600), kept out of profile.toml.
        state_dir: Override for this steward's local state directory (default ~/.local/state/steward/<id>).
        check_interval_minutes: How often `steward run` runs Steward Watch during working hours.
        max_presses: Maximum button presses executed concurrently on this laptop.
        max_work: Maximum @ai work runs executed concurrently on this laptop.
    """

    id: str = Field(default="default", pattern=STEWARD_SLUG)
    label: str = Field(default="", max_length=40)
    inbox_url: str = Field(default="", pattern=INBOX_WS_URL)
    token_file: Path | None = None
    state_dir: Path | None = None
    check_interval_minutes: int = Field(default=5, ge=1, le=60)
    max_presses: int = Field(default=2, ge=1, le=8)
    max_work: int = Field(default=1, ge=1, le=4)

    @field_validator("token_file", "state_dir", mode="before")
    @classmethod
    def _expand(cls, value: object) -> object:
        return _expand_path(value)

    @property
    def display_label(self) -> str:
        """Human-readable steward label."""
        return self.label or self.id.capitalize()

    @property
    def resolved_state_dir(self) -> Path:
        """Local state dir: STEWARD_STATE env, else profile state_dir, else ~/.local/state/steward/<id>."""
        override = os.environ.get(STATE_ENV)
        if override:
            return Path(override).expanduser()
        if self.state_dir is not None:
            return self.state_dir
        return DEFAULT_STATE_ROOT / self.id

    def read_token(self) -> str:
        """Read the bearer token from `token_file`, or '' when unset or missing."""
        if self.token_file is None:
            return ""
        try:
            return self.token_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""


class Tools(Section):
    """Optional tool path and ServiceNow settings for this profile.

    Attributes:
        snow_instance: ServiceNow host (e.g. servicenow.example.com); empty when not used.
        snow: Path to the snow executable.
        snow_config: Path to snow's instance TOML config.
        m365: Path to the m365 executable.
        runner: Default read-mode runner ('copilot' or 'claude').
    """

    snow_instance: str = ""
    snow: Path | None = None
    snow_config: Path | None = None
    m365_enabled: bool = True
    m365: Path | None = None
    runner: Literal["copilot", "claude"] | None = None
    work_runner: Literal["copilot", "claude"] | None = None

    @field_validator("snow", "snow_config", "m365", mode="before")
    @classmethod
    def _expand(cls, value: object) -> object:
        return _expand_path(value)


class Owner(Section):
    """The person the steward works for.

    Attributes:
        name: Full name as mail and Teams show it.
        short_name: Name used in prompts and messages, for example in "Picked up by Ann's steward".
        address: Work mail address.
        teams_id: Teams user id (8:orgid:…), as `m365 teams read --full` prints it after `id=`; @ai requests
            count only with this sender id.
        time_zone: IANA time zone of the working day.
    """

    name: str = Field(min_length=1)
    short_name: str = Field(min_length=1)
    address: str = Field(pattern=r"^[^@\s]+@[^@\s]+$")
    teams_id: str = ""
    time_zone: str = "UTC"

    @field_validator("time_zone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        """Refuse a time zone that zoneinfo does not know."""
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class Brain(Section):
    """The local knowledge base.

    Attributes:
        path: The brain folder; it has no remote and is never pushed.
        skip_projects: Repository and project folder names that history search, consolidation and the
            repository survey leave out (personal or old work). A name must match the whole folder name.
            The brain itself is never left out of history search and consolidation, which need its
            sessions; the survey leaves it out by itself.
    """

    path: Path = Path.home() / "brain"
    skip_projects: tuple[str, ...] = ()

    @property
    def skipped(self) -> tuple[str, ...]:
        """skip_projects without the brain's own folder, for history search and consolidation."""
        return tuple(name for name in self.skip_projects if name != self.path.name)

    @field_validator("path", mode="before")
    @classmethod
    def _expand(cls, value: object) -> object:
        """Accept "~/brain"."""
        return Path(value).expanduser() if isinstance(value, str | Path) else value


class GitHub(Section):
    """The GitHub host whose notifications, reviews and deployments Steward Watch reads.

    Attributes:
        host: github.com or a GitHub Enterprise host.
        login: The owner's login there.
    """

    host: str = "github.com"
    login: str = ""


class Mail(Section):
    """Which mail in the owner's own mailbox is left out.

    Attributes:
        skip: Regular expressions; mail whose sender or subject matches one is not the owner's work.
        automated_domains: Sender domains whose mail is automated and never an item.
    """

    skip: tuple[str, ...] = ()
    automated_domains: tuple[str, ...] = ("github.com", "service-now.com")


class SupportMailbox(Section):
    """A shared support mailbox the owner answers for, with GitHub Enterprise account checks.

    Attributes:
        name: The mailbox as `m365 mail` names it.
        label: The name the steward's prompts and the inbox use for it.
        senders: Names the mailbox sends as; their mails are answers, not requests.
        answered_by: Names whose message in a thread means the request is answered.
        skill: The brain skill folder whose files the planner reads for these requests.
        people_domain: Mail domain of the people whose managed GitHub accounts a request may be about.
        enterprise: GitHub Enterprise slug for Copilot seat checks.
        org: Organization whose membership the Enterprise licence gives.
    """

    name: str = Field(min_length=1)
    label: str = Field(min_length=1)
    senders: tuple[str, ...] = ()
    answered_by: tuple[str, ...] = ()
    skill: str = ""
    people_domain: str = ""
    enterprise: str = ""
    org: str = ""


class AlertChannel(Section):
    """A Teams channel whose posts are monitoring alerts.

    Attributes:
        product: The product the alerts are about.
        page: The brain page on that product, read as context for an investigation.
    """

    product: str = Field(min_length=1)
    page: str = ""


class Alerts(Section):
    """Monitoring alerts.

    Attributes:
        senders: Mail senders of alert mails.
        channels: Teams channel name to its product and brain page.
    """

    senders: tuple[str, ...] = ()
    channels: dict[str, AlertChannel] = {}


class Requests(Section):
    """The owner's own "@ai" requests in Teams.

    Attributes:
        chats: Chat or channel ref (c:…) to a label; only these are read, one read per chat per check.
        acknowledgement: The fixed reply that tells the chat the steward picked a request up; empty means
            "Picked up by <short name>'s steward".
    """

    chats: dict[str, str] = {}
    acknowledgement: str = ""


class Hours(Section):
    """The working day of Steward Watch, in the owner's time zone.

    Attributes:
        start: First check of the day, with the morning summary.
        evening: The end-of-day list.
        last_run: The last check of the day.
    """

    start: time = time(8, 0)
    evening: time = time(18, 0)
    last_run: time = time(18, 55)


class PimTenant(Section):
    """A Microsoft Entra tenant whose PIM roles `steward pim` lists and activates.

    Attributes:
        kind: "groups" for PIM for Groups (activated in the portal), "resources" for PIM for Azure
            resources (activated through the ARM API).
        subscription: A subscription the az login of this tenant can read; az is selected by it.
        domain: The tenant's domain, for `az login --tenant`.
        account: The account to sign in with.
        prefix: Only groups whose name starts with it are listed (groups tenants).
        pim_suffix: The end of a PIM group's name (groups tenants), e.g. "-pim".
        access_suffix: Optional end of an access-package group name that infers eligibility for the matching
            PIM group (e.g. `<name>-access` -> `<name>-pim`).
        audit: Whether the tenant's audit log is read for the end time of an activation.
    """

    kind: Literal["groups", "resources"]
    subscription: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    account: str = Field(min_length=1)
    prefix: str = ""
    pim_suffix: str = ""
    access_suffix: str = ""
    audit: bool = False


class PimActivation(Section):
    """A PIM group the morning sign-ins activate.

    Attributes:
        group: The group's name.
        tenant: The key of its tenant in `pim.tenants`.
        hours: How long the activation lasts.
        reason: The justification PIM records.
    """

    group: str = Field(min_length=1)
    tenant: str = Field(min_length=1)
    hours: int = Field(ge=1, le=MAX_PIM_HOURS)
    reason: str = Field(min_length=1)


class Pim(Section):
    """PIM tenants and the morning activations.

    Attributes:
        tenants: Name to tenant.
        morning: What `steward morning` activates, smallest role and fewest hours first.
    """

    tenants: dict[str, PimTenant] = {}
    morning: tuple[PimActivation, ...] = ()

    @model_validator(mode="after")
    def _activatable(self) -> Pim:
        """Refuse a morning activation that `steward morning` cannot make.

        Its tenant must be in `tenants`, be a groups tenant (a resources role needs a scope), and have a
        pim_suffix, without which no group counts as a PIM group.
        """
        for activation in self.morning:
            tenant = self.tenants.get(activation.tenant)
            if tenant is None:
                raise ValueError(
                    f"pim.morning {activation.group}: no tenant {activation.tenant!r} in pim.tenants"
                )
            if tenant.kind != "groups":
                raise ValueError(
                    f"pim.morning {activation.group}: tenant {activation.tenant!r} is not a groups tenant"
                )
            if not tenant.pim_suffix:
                raise ValueError(
                    f"pim.morning {activation.group}: tenant {activation.tenant!r} has no pim_suffix"
                )
        return self


class Profile(Section):
    """Everything personal about a steward setup, read from one TOML file outside the repository.

    Attributes:
        steward: Steward identity, inbox WebSocket URL, token file and concurrency settings.
        tools: Optional CLI paths and ServiceNow settings for this profile.
        owner: The person the steward works for.
        brain: The local knowledge base.
        github: The GitHub host and login.
        mail: Own-mailbox filters.
        mailbox: The shared support mailbox, if there is one.
        alerts: Monitoring alert senders and channels.
        requests: Where "@ai" requests are read and how they are acknowledged.
        hours: The working day.
        pim: PIM tenants and morning activations.
        private_words: More words the leak scan refuses in commits, such as colleague and customer names.
    """

    steward: StewardConfig = StewardConfig()
    tools: Tools = Tools()
    owner: Owner
    brain: Brain = Brain()
    github: GitHub = GitHub()
    mail: Mail = Mail()
    mailbox: SupportMailbox | None = None
    alerts: Alerts = Alerts()
    requests: Requests = Requests()
    hours: Hours = Hours()
    pim: Pim = Pim()
    private_words: tuple[str, ...] = ()

    @property
    def acknowledgement(self) -> str:
        """The fixed reply to an "@ai" request."""
        return self.requests.acknowledgement or f"Picked up by {self.owner.short_name}'s steward"

    @property
    def zone(self) -> ZoneInfo:
        """The owner's time zone."""
        return ZoneInfo(self.owner.time_zone)

    def leak_words(self) -> frozenset[str]:
        """Words that identify this setup and must never reach a commit, lower-cased, blanks dropped.

        Names, addresses and their domains, ids, chat refs, hosts, tenants, subscriptions, PIM groups and
        accounts, the support mailbox's label and GitHub names, alert channels, ServiceNow host, and
        private_words. The mailbox's own name and senders are left out: they are often plain words such as
        "Support"; put a colleague's name in private_words.
        """
        words = {self.owner.name, self.owner.short_name, self.owner.address, self.owner.teams_id}
        words |= {_domain(self.owner.address), self.github.login}
        if self.github.host != "github.com":
            words.add(self.github.host)
        if self.tools.snow_instance:
            words.add(self.tools.snow_instance)
        if self.mailbox:
            box = self.mailbox
            words |= {box.label, box.people_domain, box.enterprise, box.org}
        words |= set(self.alerts.channels) | set(self.requests.chats) | set(self.requests.chats.values())
        for tenant in self.pim.tenants.values():
            words |= {tenant.subscription, tenant.domain, tenant.account, _domain(tenant.account)}
        words |= {activation.group for activation in self.pim.morning}
        words |= set(self.private_words)
        return frozenset(word.strip().lower() for word in words if len(word.strip()) > 2)


def _domain(address: str) -> str:
    """The domain of a mail address, or "" without one."""
    return address.rpartition("@")[2] if "@" in address else ""


def profile_path() -> Path:
    """The profile file: STEWARD_PROFILE when set, else ~/.config/steward/profile.toml."""
    return Path(os.environ.get(PROFILE_ENV) or DEFAULT_PROFILE).expanduser()


def select_profile(path: Path | None) -> None:
    """Activate a specific profile file for this process (and its child subprocesses)."""
    if path is not None:
        os.environ[PROFILE_ENV] = str(path.expanduser())
    get_profile.cache_clear()


def find_profile_by_steward_id(steward_id: str, config_dir: Path | None = None) -> Path | None:
    """Find the profile file under `~/.config/steward/` whose `[steward].id` matches `steward_id`."""
    folder = (config_dir or DEFAULT_PROFILE.parent).expanduser()
    if not folder.is_dir():
        return None
    direct = folder / f"{steward_id}.toml"
    candidates = [direct] if direct.is_file() else []
    candidates += sorted(p for p in folder.glob("*.toml") if p != direct)
    for candidate in candidates:
        try:
            loaded = load_profile(candidate)
        except ProfileError:
            continue
        if loaded.steward.id == steward_id:
            return candidate
    return None


def load_profile(path: Path | None = None) -> Profile:
    """Read and validate the profile.

    Raises:
        ProfileError: The file is missing, is not TOML, or does not validate.
    """
    path = path or profile_path()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProfileError(f"No profile at {path}: copy profile.example.toml there and fill it in.") from exc
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"The profile {path} cannot be read: {exc}") from exc
    try:
        return Profile.model_validate(data)
    except ValidationError as exc:
        raise ProfileError(f"The profile {path} is not valid:\n{exc}") from exc


@lru_cache(maxsize=1)
def get_profile() -> Profile:
    """The profile, read once per process."""
    return load_profile()
