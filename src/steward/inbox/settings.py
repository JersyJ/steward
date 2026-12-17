from pathlib import Path
from typing import Annotated, Self

from pydantic import Field, SecretStr, StringConstraints, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SECRET_LENGTH = 32
"""Minimum characters of the session secret."""

Secret = Annotated[str, StringConstraints(min_length=SECRET_LENGTH)]

VapidPublicKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{87}$")]
"""A P-256 public key in uncompressed form (65 bytes), base64url without padding, as browsers take it."""

VapidSubject = Annotated[str, StringConstraints(pattern=r"^(mailto:\S+@\S+|https://[\w-]+(\.[\w-]+)+)$")]
"""How a push service can reach the sender: a mailto: address, or an https: origin without a path."""


class InboxSettings(BaseSettings):
    """Settings of the multi-owner inbox app, from `STEWARD_INBOX_*` environment variables.

    Attributes:
        origin: Canonical HTTPS origin the app is served at; POSTs from any other origin are refused.
        session_secret: Signs the browser session cookie.
        accounts_file: Read-only TOML file declaring users, password hashes and per-steward token hashes.
        state_db: Backed-up SQLite file storing ONLY per-user session generations and push subscriptions
            (zero work message content).
        mirror_db: Ephemeral/unbacked-up SQLite file storing live items, presses, notices and steward status,
            rebuilt on WebSocket reconnect.
        press_lifetime: Seconds a queued press waits for its steward before failing.
        run_lifetime: Seconds a dispatched press may run before being marked lost.
        offline_push_minutes: Minutes a steward may remain disconnected during working hours before sending
            one offline Web Push notification (0 disables offline pushes).
        session_days: How long a browser sign-in lasts.
        vapid_private_key: P-256 private key signing Web Push messages.
        vapid_public_key: Matching public key served to browsers.
        vapid_subject: Contact mailto:/https: claim for push services.
    """

    model_config = SettingsConfigDict(env_prefix="STEWARD_INBOX_", extra="ignore", frozen=True)

    origin: Annotated[str, StringConstraints(pattern=r"^https://[a-z0-9.-]+(:[0-9]+)?$")]
    session_secret: Secret
    accounts_file: Path = Path("/etc/steward/accounts.toml")
    state_db: Path = Path("/data/state.db")
    mirror_db: Path = Path("/tmp/steward-mirror.db")
    press_lifetime: int = Field(default=600, gt=0)
    run_lifetime: int = Field(default=1200, gt=0)
    offline_push_minutes: int = Field(default=15, ge=0)
    session_days: int = Field(default=30, gt=0)
    vapid_private_key: SecretStr | None = None
    vapid_public_key: VapidPublicKey | None = None
    vapid_subject: VapidSubject | None = None

    @model_validator(mode="after")
    def _all_vapid_or_none(self) -> Self:
        """Refuse partial VAPID configuration, which would quietly disable web push."""
        given = [self.vapid_private_key, self.vapid_public_key, self.vapid_subject]
        if any(value is not None for value in given) and not all(value is not None for value in given):
            raise ValueError("set all three VAPID settings for web push, or none")
        return self
