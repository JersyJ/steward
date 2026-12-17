import logging.config
import os
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

if TYPE_CHECKING:
    from steward.profile import Profile

PROJECT_DIR = Path(__file__).resolve().parents[2]
HOME = Path.home()

DEFAULT_TIMEOUT = 600.0
DEFAULT_MAX_TURNS = 30
DEFAULT_WORK_TIMEOUT = 3600.0
DEFAULT_WORK_TURNS = 200
DEFAULT_WORK_CREDITS = 100
DEFAULT_RUNS_PER_HOUR = 10
DEFAULT_RUNS_PER_DAY = 40
DEFAULT_PLANS_PER_HOUR = 30
DEFAULT_PLANS_PER_DAY = 150
MIN_COPILOT_CREDITS = 30
"""Copilot refuses a lower AI credit cap."""

WORK_FOLDER = "work"
"""The folder in the state folder that holds the work runs' folders."""

DB_FILENAME = "steward.db"
"""The local SQLite WAL database holding Watch and worker state for one steward."""

DEFAULT_M365 = HOME / "m365-cli/.venv/bin/m365"
"""The m365 CLI, installed from its own clone."""

DEFAULT_WEB_DOMAINS = ("docs.github.com", "learn.microsoft.com")
"""Documentation sites a run may fetch from. Kept short on purpose: a run reads untrusted mail, and any
site that fetches other URLs for you (an archive, a proxy, a URL shortener) would let that text out."""


class Settings(BaseSettings):
    """Where the CLIs and MCP servers live on the laptop, where runs start, and what they may fetch.

    Values come from `STEWARD_*` environment variables (and `SNOW_INSTANCE`), falling back to the active
    profile (`[steward]` and `[tools]`) and the defaults below. No `.env` file inside the repository is read.

    Attributes:
        snow_instance: ServiceNow host (empty when ServiceNow is not configured for this steward).
        workdir: Working directory for read/draft model runs (the profile's brain folder).
        state_dir: Local state folder for this steward (`steward.db` and `work/`).
        copilot_home: Copilot's own folder, passed to Copilot runs as COPILOT_HOME.
        web_domains: The only hosts a read or draft run may fetch from, for both runners.
        ssh_agent_env: File written by the shell for SSH agent socket; work runs sign commits with it.
        snow_config: snow's instance config file (TOML), passed as --config to snow commands and server.
        gh: The gh program; work runs get GITHUB_PERSONAL_ACCESS_TOKEN from `gh auth token`.
        work_path: Folders put in front of a work run's PATH.
        timeout: Seconds a run may take before its whole process group is killed.
        max_turns: Model turns a Claude run may take before it stops with an error.
        work_timeout: Seconds the work run of an @ai request may take.
        work_turns: Model turns a work run may take.
        max_credits: AI credits a Copilot session may use, resumes included.
        log_level: Level of the steward loggers.
        runner: The CLI that runs planning, Investigate and Continue sessions.
        runs_per_hour: Model runs the daemon starts at most per hour (Investigate, notes, alerts, @ai).
        runs_per_day: The same, per 24 hours; both limits survive a restart.
        plans_per_hour: Planning runs started at most per hour.
        plans_per_day: The same, per 24 hours.
    """

    model_config = SettingsConfigDict(
        env_prefix="STEWARD_",
        extra="ignore",
        frozen=True,
        validate_by_name=True,
    )

    snow_instance: str = Field(
        default="", validation_alias=AliasChoices("STEWARD_SNOW_INSTANCE", "SNOW_INSTANCE")
    )
    workdir: Path = HOME / "brain"
    state_dir: Path = Field(default=HOME / ".local/state/steward/default", validation_alias="STEWARD_STATE")
    claude: Path = HOME / ".local/bin/claude"
    copilot: Path = HOME / ".local/bin/copilot"
    copilot_home: Path = HOME / ".copilot"
    m365_enabled: bool = True
    m365: Path = DEFAULT_M365
    snow: Path = HOME / ".local/bin/snow"
    snow_config: Path | None = None
    timeout: float = Field(default=DEFAULT_TIMEOUT, gt=0)
    max_turns: int = Field(default=DEFAULT_MAX_TURNS, gt=0)
    work_timeout: float = Field(default=DEFAULT_WORK_TIMEOUT, gt=0)
    work_turns: int = Field(default=DEFAULT_WORK_TURNS, gt=0)
    max_credits: int = Field(default=MIN_COPILOT_CREDITS, ge=MIN_COPILOT_CREDITS)
    work_credits: int = Field(default=DEFAULT_WORK_CREDITS, ge=MIN_COPILOT_CREDITS)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    runner: Literal["copilot", "claude"] = "copilot"
    work_runner: Literal["copilot", "claude"] = "copilot"
    runs_per_hour: int = Field(default=DEFAULT_RUNS_PER_HOUR, gt=0)
    runs_per_day: int = Field(default=DEFAULT_RUNS_PER_DAY, gt=0)
    plans_per_hour: int = Field(default=DEFAULT_PLANS_PER_HOUR, gt=0)
    plans_per_day: int = Field(default=DEFAULT_PLANS_PER_DAY, gt=0)
    web_domains: Annotated[tuple[str, ...], NoDecode] = DEFAULT_WEB_DOMAINS
    ssh_agent_env: Path = HOME / ".ssh/agent.env"
    gh: Path = Path("gh")
    work_path: tuple[Path, ...] = (HOME / ".local/bin", HOME / ".local/share/fnm/aliases/default/bin")

    @classmethod
    def from_profile(cls, profile: Profile) -> Settings:
        """Build Settings using `profile` for defaults while still letting `STEWARD_*` env vars override."""
        base = cls()
        updates: dict[str, object] = {}
        if not os.environ.get("STEWARD_WORKDIR"):
            updates["workdir"] = profile.brain.path
        if not os.environ.get("STEWARD_STATE"):
            updates["state_dir"] = profile.steward.resolved_state_dir
        tools = profile.tools
        has_snow_env = bool(os.environ.get("STEWARD_SNOW_INSTANCE") or os.environ.get("SNOW_INSTANCE"))
        if tools.snow_instance and not has_snow_env:
            updates["snow_instance"] = tools.snow_instance
        if tools.snow is not None and not os.environ.get("STEWARD_SNOW"):
            updates["snow"] = tools.snow
        if tools.snow_config is not None and not os.environ.get("STEWARD_SNOW_CONFIG"):
            updates["snow_config"] = tools.snow_config
        if tools.m365 is not None and not os.environ.get("STEWARD_M365"):
            updates["m365"] = tools.m365
        if not tools.m365_enabled and not os.environ.get("STEWARD_M365_ENABLED"):
            updates["m365_enabled"] = False
        if tools.runner is not None and not os.environ.get("STEWARD_RUNNER"):
            updates["runner"] = tools.runner
        if tools.work_runner is not None and not os.environ.get("STEWARD_WORK_RUNNER"):
            updates["work_runner"] = tools.work_runner
        return base.model_copy(update=updates) if updates else base

    @property
    def db_path(self) -> Path:
        """The local SQLite WAL database for this steward."""
        return self.state_dir / DB_FILENAME

    @property
    def snow_command(self) -> list[str]:
        """The snow command with the instance and, when set, its config file; a subcommand or flags follow."""
        config = ["--config", str(self.snow_config)] if self.snow_config else []
        return [str(self.snow), "--instance", self.snow_instance, *config]

    @property
    def work_root(self) -> Path:
        """The folder under the state folder where each @ai request's work run gets its own folder."""
        return self.state_dir / WORK_FOLDER

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, value: object) -> object:
        """Accept the level in any case, for example "info"."""
        return value.upper() if isinstance(value, str) else value

    @field_validator("web_domains", mode="before")
    @classmethod
    def _split_hosts(cls, value: object) -> object:
        """Accept "a.com, B.com" from the environment: lower-cased, de-duplicated, sorted, blanks dropped."""
        if isinstance(value, str):
            return tuple(sorted({host.strip().lower() for host in value.split(",") if host.strip()}))
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The settings for the active profile, cached once per process."""
    from steward.profile import ProfileError, get_profile

    try:
        return Settings.from_profile(get_profile())
    except ProfileError:
        return Settings()


def configure_logging(level: str) -> None:
    """Send the steward log lines, with time, level and logger name, to stderr.

    On the laptop that is the terminal or the journal of the systemd service. Calling it again replaces the
    handler instead of adding a second one.
    """
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"plain": {"format": "{asctime} [{levelname}] {name}: {message}", "style": "{"}},
            "handlers": {"stderr": {"class": "logging.StreamHandler", "formatter": "plain"}},
            "loggers": {"steward": {"level": level, "handlers": ["stderr"], "propagate": False}},
        }
    )
