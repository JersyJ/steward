import json
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from steward.config import PROJECT_DIR, Settings, get_settings
from steward.probe import GIT_LOCATION
from steward.profile import PROFILE_ENV, STATE_ENV, Profile, get_profile
from steward.watch import core

ZONE = ZoneInfo("Europe/Prague")
"""The test profile's time zone: it has a clock change, so the tests cover one."""

OWNER_ID = "8:orgid:00000000-0000-0000-0000-00000000000a"

PROFILE = """
private_words = ["Jane Colleague"]

[owner]
name = "Ann Example"
short_name = "Ann"
address = "ann.example@example.com"
teams_id = "{owner_id}"
time_zone = "Europe/Prague"

[brain]
path = "{brain}"

[github]
host = "github.example.com"
login = "ann-example"

[mail]
skip = ['\\bother-team\\b']

[mailbox]
name = "Support"
label = "Example Support"
senders = ["Example Support", "Support"]
answered_by = ["Example Support", "Support", "Jane Colleague"]
skill = "support-reply"
people_domain = "example.com"
enterprise = "example"
org = "example-org"

[alerts]
senders = ["azure-noreply@microsoft.com", "alerting-noreply@google.com"]

[alerts.channels."[Product] - alerts"]
product = "Product"
page = "projects/product.md"

[requests.chats]
"c:CHAN001" = "Team X / General"

[pim.tenants.work]
kind = "groups"
subscription = "sub-example-prod"
domain = "example.onmicrosoft.com"
account = "adm.ann.example@example.onmicrosoft.com"
prefix = "pim-"
pim_suffix = "-reader"
audit = true

[[pim.morning]]
group = "pim-example-reader"
tenant = "work"
hours = 8
reason = "Daily operations: alert investigations"
"""
"""The profile every test runs with, so no test reads the real one."""


def at(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """A time in the test profile's time zone."""
    return datetime(year, month, day, hour, minute, tzinfo=ZONE)


def laptop_zone(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make `name` the laptop's own time zone, in which m365 reads and prints times."""
    monkeypatch.setenv("TZ", name)
    time.tzset()


def use_profile(folder: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Make `text` the profile of this test."""
    path = folder / "profile.toml"
    path.write_text(text)
    monkeypatch.setenv(PROFILE_ENV, str(path))
    get_profile.cache_clear()


@pytest.fixture(autouse=True)
def isolated(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Keep every test away from the real profile, Steward Watch state, steward records and programs.

    The laptop's own zone is the profile's, whatever the machine's is; `laptop_zone` changes it. The git
    variables a commit hook sets are removed, so a test that runs git never writes to this repository.
    """
    for name in GIT_LOCATION:
        monkeypatch.delenv(name, raising=False)
    laptop_zone(monkeypatch, ZONE.key)
    folder = tmp_path_factory.mktemp("isolated")
    use_profile(folder, monkeypatch, PROFILE.format(owner_id=OWNER_ID, brain=folder / "brain"))
    monkeypatch.setenv(STATE_ENV, str(folder / "steward-state"))
    get_settings.cache_clear()
    missing = folder / "missing"
    programs = core.Programs(
        m365=missing / "m365",
        gh=str(missing / "gh"),
        az=str(missing / "az"),
        gcloud=str(missing / "gcloud"),
        teams_drafts=folder / "teams-drafts.json",
    )
    monkeypatch.setattr(core, "PROGRAMS", programs)
    core.clear_caches()
    yield folder
    get_profile.cache_clear()
    get_settings.cache_clear()
    core.clear_caches()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    copilot_home = tmp_path / "copilot"
    copilot_home.mkdir()
    return Settings(
        workdir=tmp_path / "work",
        state_dir=tmp_path / "state",
        claude=tmp_path / "missing-claude",
        copilot=tmp_path / "missing-copilot",
        copilot_home=copilot_home,
        m365=Path("/bin/m365"),
        snow=Path("/bin/snow"),
        snow_instance="snow.example.com",
        ssh_agent_env=tmp_path / "agent.env",
        gh=tmp_path / "missing-gh",
    )


def write_copilot_config(settings: Settings, allowed_urls: Sequence[object], servers: Sequence[str]) -> None:
    """Write Copilot's settings.json (allowedUrls) and mcp-config.json (server names) for a test."""
    home = settings.copilot_home
    (home / "settings.json").write_text(json.dumps({"allowedUrls": list(allowed_urls)}))
    (home / "mcp-config.json").write_text(json.dumps({"mcpServers": {name: {} for name in servers}}))


def jsonl(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events) + "\n"


def claude_stream(
    tools: list[str] | None,
    calls: list[tuple[str, bool]],
    *,
    denied: tuple[int, ...] = (),
    text: str = "done",
    error: bool = False,
    finished: bool = True,
    servers: dict[str, str] | None = None,
) -> str:
    """A Claude stream-json run shaped like the real one: init, thinking, tool calls, rate limit, result.

    `servers` maps MCP server names to their status in the init event.
    """
    init = {"type": "system", "subtype": "init", "session_id": "s-1", "claude_code_version": "2.1.347"}
    if tools is not None:
        init["tools"] = tools
    if servers is not None:
        init["mcp_servers"] = [{"name": name, "status": status} for name, status in servers.items()]
    events: list[dict] = [init, {"type": "system", "subtype": "thinking_tokens"}]
    for index, (name, ok) in enumerate(calls):
        call_id = f"toolu_{index}"
        use = {"type": "tool_use", "id": call_id, "name": name, "input": {"ref": f"m:{index}"}}
        result = {"type": "tool_result", "tool_use_id": call_id, "is_error": not ok, "content": "x"}
        events += [
            {"type": "assistant", "message": {"content": [use]}},
            {"type": "user", "message": {"content": [result]}},
        ]
    events.append({"type": "rate_limit_event"})
    if finished:
        denials = [{"tool_name": calls[i][0], "tool_use_id": f"toolu_{i}"} for i in denied]
        events.append(
            {
                "type": "result",
                "subtype": "success",
                "session_id": "s-1",
                "result": text,
                "is_error": error,
                "permission_denials": denials,
            }
        )
    return jsonl(*events)


def copilot_stream(
    tools: list[str] | None,
    calls: list[tuple[str, bool]],
    *,
    denied: tuple[int, ...] = (),
    text: str = "done",
    truncated: bool = False,
    exit_code: int | None = 0,
) -> str:
    """A Copilot JSONL run shaped like the real one, with the tool list under promptCacheBreakState.models."""
    events: list[dict] = [
        {"type": "session.start", "data": {"sessionId": "s-2", "copilotVersion": "1.0.108"}}
    ]
    for index, (name, ok) in enumerate(calls):
        call_id = f"call_{index}"
        done: dict = {"toolCallId": call_id, "success": ok}
        if index in denied:
            done["error"] = {"message": "Permission to run this tool was denied", "code": "denied"}
        events += [
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": call_id, "toolName": name, "arguments": {"ref": f"m:{index}"}},
            },
            {"type": "tool.execution_complete", "data": done},
        ]
    events.append({"type": "assistant.message", "data": {"content": text}})
    if tools is not None:
        listed = [{"name": name, "schema_hash": "h", "safe": True} for name in tools]
        listing = {"tools": listed, "tool_count": len(listed), "tools_truncated": 1 if truncated else 0}
        state = {"conversation": "main", "models": {"gpt-x": listing}}
        events.append({"type": "session.usage_checkpoint", "data": {"promptCacheBreakState": [state]}})
    if exit_code is not None:
        events.append({"type": "result", "sessionId": "s-2", "exitCode": exit_code})
    return jsonl(*events)


@pytest.fixture
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Profile]:
    """The example profile, copied to a tmp file that STEWARD_PROFILE points at; never the real one."""
    path = tmp_path / "profile.toml"
    text = (PROJECT_DIR / "profile.example.toml").read_text()
    path.write_text(text.replace('path = "~/brain"', f'path = "{tmp_path / "brain"}"'))
    monkeypatch.setenv(PROFILE_ENV, str(path))
    get_profile.cache_clear()
    yield get_profile()
    get_profile.cache_clear()


@pytest.fixture
def example_profile(isolated: Path) -> Iterator[Path]:
    """The profile file of this test, holding a copy of profile.example.toml; a test may rewrite it."""
    path = isolated / "profile.toml"
    path.write_text((PROJECT_DIR / "profile.example.toml").read_text())
    get_profile.cache_clear()
    yield path
    get_profile.cache_clear()
