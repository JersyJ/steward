import hashlib
import hmac
import logging
import secrets
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

log = logging.getLogger(__name__)

SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"
TOKEN_HASH_PATTERN = r"^sha256:[0-9a-f]{64}$"
PASSWORD_HASH_PATTERN = r"^scrypt\$"
TOKEN_BYTES = 32

Slug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN)]
TokenHash = Annotated[str, StringConstraints(pattern=TOKEN_HASH_PATTERN)]
PasswordHash = Annotated[str, StringConstraints(pattern=PASSWORD_HASH_PATTERN)]


class AccountsError(Exception):
    """The server accounts file is missing or invalid."""


def hash_token(token: str) -> str:
    """Deterministic SHA-256 hash stored for a steward's high-entropy bearer token."""
    return f"sha256:{hashlib.sha256(token.encode()).hexdigest()}"


def make_token() -> tuple[str, str]:
    """Generate a fresh bearer token and its `sha256:...` hash for `accounts.toml`."""
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    return raw, hash_token(raw)


class _StewardSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = Field(default="", max_length=40)
    token_hash: TokenHash


class _UserSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = Field(default="", max_length=60)
    password_hash: PasswordHash
    stewards: dict[Slug, _StewardSpec] = Field(min_length=1)


class _AccountsFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    users: dict[Slug, _UserSpec] = Field(min_length=1)


@dataclass(frozen=True)
class StewardAccount:
    """One registered steward belonging to a user.

    Attributes:
        id: Globally unique composite id (`<user_id>:<slug>`), used as the primary scope key in SQLite.
        user_id: Owning user slug.
        slug: Steward slug within the user's account, e.g. 'work' or 'personal'.
        label: Human-readable label shown in the inbox and push notifications.
        token_hash: `sha256:<hex>` digest of the steward's bearer token.
    """

    id: str
    user_id: str
    slug: str
    label: str
    token_hash: str


@dataclass(frozen=True)
class UserAccount:
    """One inbox owner (login identity) with one or more registered stewards."""

    id: str
    label: str
    password_hash: str
    stewards: tuple[StewardAccount, ...]

    @property
    def steward_ids(self) -> tuple[str, ...]:
        """Global steward ids owned by this user."""
        return tuple(steward.id for steward in self.stewards)


class Accounts:
    """Read-only registry of users and stewards loaded from `accounts.toml`."""

    def __init__(self, users: tuple[UserAccount, ...]) -> None:
        """Build lookup indexes and enforce unique steward token hashes across all users."""
        self._users = {user.id: user for user in users}
        self._stewards: dict[str, StewardAccount] = {}
        self._by_user_slug: dict[tuple[str, str], StewardAccount] = {}
        seen_hashes: set[str] = set()
        for user in users:
            for steward in user.stewards:
                if steward.token_hash in seen_hashes:
                    raise AccountsError(f"Duplicate token_hash registered for steward {steward.id!r}.")
                seen_hashes.add(steward.token_hash)
                self._stewards[steward.id] = steward
                self._by_user_slug[(user.id, steward.slug)] = steward

    def user(self, user_id: str) -> UserAccount | None:
        """Look up a user by login id."""
        return self._users.get(user_id)

    def users(self) -> tuple[UserAccount, ...]:
        """All registered users."""
        return tuple(self._users.values())

    def steward(self, user_id: str, slug: str) -> StewardAccount | None:
        """Look up one of a user's stewards by its slug."""
        return self._by_user_slug.get((user_id, slug))

    def steward_by_id(self, steward_id: str) -> StewardAccount | None:
        """Look up a steward by its global composite id (`<user_id>:<slug>`)."""
        return self._stewards.get(steward_id)

    def stewards(self) -> tuple[StewardAccount, ...]:
        """All registered stewards across all users."""
        return tuple(self._stewards.values())

    def authenticate_steward(self, token: str) -> StewardAccount | None:
        """Match a bearer token against every registered steward using constant-time digest comparison."""
        if not token:
            return None
        candidate = hash_token(token).encode()
        matched: StewardAccount | None = None
        for steward in self._stewards.values():
            if hmac.compare_digest(candidate, steward.token_hash.encode()):
                matched = steward
        return matched


def load_accounts(path: Path) -> Accounts:
    """Parse and validate `accounts.toml`.

    Raises:
        AccountsError: The file is missing, unreadable, malformed TOML, or fails validation.
    """
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AccountsError(f"Accounts file not found at {path}.") from exc
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AccountsError(f"Cannot read accounts file {path}: {exc}") from exc
    try:
        parsed = _AccountsFile.model_validate(raw)
    except ValidationError as exc:
        raise AccountsError(f"Invalid accounts file {path}:\n{exc}") from exc
    users = tuple(
        UserAccount(
            id=user_id,
            label=spec.label or user_id.capitalize(),
            password_hash=spec.password_hash,
            stewards=tuple(
                StewardAccount(
                    id=f"{user_id}:{slug}",
                    user_id=user_id,
                    slug=slug,
                    label=steward_spec.label or slug.capitalize(),
                    token_hash=steward_spec.token_hash,
                )
                for slug, steward_spec in spec.stewards.items()
            ),
        )
        for user_id, spec in parsed.users.items()
    )
    return Accounts(users)


class ReloadingAccounts:
    """File-backed `Accounts` facade that reloads `accounts.toml` automatically when its mtime changes.

    If a reload fails (e.g. half-written file or invalid TOML), logs a warning and keeps serving the last
    valid snapshot so live traffic is never interrupted.
    """

    def __init__(self, path: Path) -> None:
        """Load initial accounts from `path` (raises `AccountsError` if invalid at startup)."""
        self.path = path
        self._lock = threading.Lock()
        self._mtime_ns = self._stat_mtime()
        self._current = load_accounts(path)

    def _stat_mtime(self) -> tuple[int, int]:
        st = self.path.stat()
        return (st.st_mtime_ns, st.st_size)

    def _latest(self) -> Accounts:
        try:
            sig = self._stat_mtime()
        except OSError:
            return self._current
        if sig == self._mtime_ns:
            return self._current
        with self._lock:
            try:
                sig = self._stat_mtime()
            except OSError:
                return self._current
            if sig != self._mtime_ns:
                try:
                    self._current = load_accounts(self.path)
                    self._mtime_ns = sig
                    log.info("reloaded accounts from %s", self.path)
                except AccountsError:
                    log.warning("failed to reload %s; keeping previous accounts", self.path, exc_info=True)
            return self._current

    def user(self, user_id: str) -> UserAccount | None:
        """Look up a user by login id."""
        return self._latest().user(user_id)

    def users(self) -> tuple[UserAccount, ...]:
        """All registered users."""
        return self._latest().users()

    def steward(self, user_id: str, slug: str) -> StewardAccount | None:
        """Look up one of a user's stewards by its slug."""
        return self._latest().steward(user_id, slug)

    def steward_by_id(self, steward_id: str) -> StewardAccount | None:
        """Look up a steward by its global composite id (`<user_id>:<slug>`)."""
        return self._latest().steward_by_id(steward_id)

    def stewards(self) -> tuple[StewardAccount, ...]:
        """All registered stewards across all users."""
        return self._latest().stewards()

    def authenticate_steward(self, token: str) -> StewardAccount | None:
        """Match a bearer token against every registered steward using constant-time digest comparison."""
        return self._latest().authenticate_steward(token)
