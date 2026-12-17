import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar, Protocol
from urllib.parse import urlparse

from steward.config import PROJECT_DIR, Settings
from steward.tools import GITHUB_WRITES, SENDS, McpTool, Mode, allowed_tools, blocked_tools, work_denials
from steward.workgate import COPILOT_WORK, SEND_CHECK

STDERR_TAIL = 2000
"""Characters of stderr kept when a run fails."""

VERSION_TIMEOUT = 30.0
VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+")

INCOMPLETE = "No result event: the output is incomplete."
TURN_LIMIT = "Claude stopped at the turn limit."

ARGUMENT_LIMIT = 160
"""Characters of a logged value; anything longer is logged by its length only."""

LOGGED_ARGUMENTS = frozenset(
    {"ref", "refs", "chat", "message", "mailbox", "number", "table", "mode", "url", "command", "file_path"}
)
"""Arguments logged as text because they identify things or, in a work run, what it ran. Every other argument
(body, subject, recipients, search words, file contents) is logged by its length only, so a draft's content
never reaches the log."""

STATE_SUFFIXES = ("db", "db-wal", "db-shm")
"""Files in the steward's state folder (`steward.db` + WAL/SHM). A pattern per kind, not the whole folder,
because the work runs' own folders live inside `work/`."""

GATE_TIMEOUT = 30
"""Seconds a gate hook may take; the gates finish in milliseconds."""

DRAFT_PR_RULES = ("Bash(gh pr create *)", "Bash(gh pr new *)")
"""Ask rules of every work run, so a pull request needs the `steward.workgate` approval, which only a draft
gets, whatever the owner's own rules say."""

AGENT_SOCKET = re.compile(r"SSH_AUTH_SOCK=([^;\s]+)")
"""The socket in ~/.ssh/agent.env, as his shell writes it: SSH_AUTH_SOCK=/path; export SSH_AUTH_SOCK;"""

GITHUB_TOKEN = "GITHUB_PERSONAL_ACCESS_TOKEN"
"""The variable the GitHub plugin reads its token from; his ~/.zshrc sets it from `gh auth token`."""

GH_TIMEOUT = 30.0

MCP_FAILED = "failed"
"""The status of an MCP server that could not start, in the init event's mcp_servers."""

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolCall:
    """One tool call of a run, named the way the CLI reports it.

    Attributes:
        ok: The tool ran and succeeded.
        denied: The CLI refused the call, so the tool never ran.
        arguments: The call's arguments for the log, from `describe_arguments`.
        finished: False when the run ended before the call returned, for example at a timeout.
        command: The shell command of a shell call, for the probe; "" for other calls.
    """

    name: str
    ok: bool
    denied: bool = False
    arguments: str = ""
    finished: bool = True
    command: str = ""

    @property
    def outcome(self) -> str:
        """How the call ended: refused, ok, failed or unfinished."""
        if self.denied:
            return "refused"
        if not self.finished:
            return "unfinished"
        return "ok" if self.ok else "failed"


def describe_arguments(arguments: object) -> str:
    """Arguments for the log: key='value' for short LOGGED_ARGUMENTS, key=<N chars> for all others."""
    if not isinstance(arguments, dict):
        return ""
    parts = []
    for key, value in arguments.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        shown = key in LOGGED_ARGUMENTS and len(text) <= ARGUMENT_LIMIT
        parts.append(f"{key}={text!r}" if shown else f"{key}=<{len(text)} chars>")
    return ", ".join(parts)


@dataclass(frozen=True)
class RunResult:
    """What a headless run produced.

    Attributes:
        session_id: The session, to resume the run later or continue it in a terminal.
        text: The final answer.
        visible_tools: Every tool the model could see, as the CLI reported it; None when the output did not
            say, or said only part of it.
        calls: The tool calls, in order.
        version: The CLI version, as the run reported it.
        error: Why the run failed, or None.
        failed_servers: The MCP servers the CLI reported as failed when the run started.
    """

    session_id: str
    text: str
    visible_tools: frozenset[str] | None
    calls: tuple[ToolCall, ...] = ()
    version: str = ""
    error: str | None = None
    failed_servers: tuple[str, ...] = ()


class Runner(Protocol):
    """A coding-agent CLI that runs one prompt headless with only the tools a mode allows."""

    name: ClassVar[str]
    modes: ClassVar[frozenset[Mode]]
    """The modes the CLI can run in."""
    builtin_tools: ClassVar[frozenset[str]]
    """Built-in tools the model may see besides the MCP tools: skills and web fetch. No file tools: a run
    reads untrusted mail, and its answer leaves the laptop, so it must not be able to read files there."""
    web_fetch: ClassVar[str]
    """The built-in web fetch tool; it may fetch only from the settings' web domains."""
    version_args: ClassVar[tuple[str, ...]]
    """Arguments that print the installed version."""

    @property
    def settings(self) -> Settings:
        """Paths and limits for the run."""
        ...

    @property
    def executable(self) -> Path:
        """The CLI program."""
        ...

    def tool_name(self, tool: McpTool) -> str:
        """The name the CLI gives an MCP tool in its tool list and events."""
        ...

    def command(self, mode: Mode, session_id: str, *, resume: bool) -> list[str]:
        """The argv of one headless run (prompt is fed via stdin, never on argv)."""
        ...

    def prepare(self, mode: Mode) -> None:
        """Write any external hook/plugin files needed before launching `mode`."""
        ...

    def resume_work(self, session_id: str) -> list[str]:
        """The interactive argv reopening a work run's session for `steward continue`."""
        ...

    def environment(self) -> dict[str, str]:
        """Variables the run needs on top of the current environment."""
        ...

    def parse(self, output: str) -> RunResult:
        """Read the run's JSON event stream."""
        ...


def enabled_tools(settings: Settings, mode: Mode) -> tuple[McpTool, ...]:
    """Allowed MCP tools for `mode`, filtered to servers enabled in `settings`."""
    return tuple(
        tool
        for tool in allowed_tools(mode)
        if (tool.server != "m365" or settings.m365_enabled)
        and (tool.server != "snow" or bool(settings.snow_instance))
    )


def allowed_names(runner: Runner, mode: Mode) -> frozenset[str]:
    """Every tool name the model may see in this mode: the built-in tools and the enabled MCP tools."""
    return runner.builtin_tools | {runner.tool_name(tool) for tool in enabled_tools(runner.settings, mode)}


def unexpected_tools(runner: Runner, mode: Mode, visible: frozenset[str] | None) -> list[str]:
    """Visible tools outside the mode; ["<tool list not reported>"] when the run did not report them."""
    if visible is None:
        return ["<tool list not reported>"]
    return sorted(visible - allowed_names(runner, mode))


def _events(output: str) -> Iterator[dict]:
    """The JSON objects of a JSON Lines stream; lines that are not JSON objects are skipped."""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def _mcp_servers(settings: Settings) -> dict[str, dict]:
    """Configured read-only MCP servers (`m365` when `m365_enabled`, `snow` when `snow_instance` is set)."""
    servers: dict[str, dict] = {}
    if settings.m365_enabled:
        servers["m365"] = {"command": str(settings.m365), "args": ["mcp"]}
    if settings.snow_instance:
        servers["snow"] = {
            "command": str(settings.snow),
            "args": [*settings.snow_command[1:], "--read-only", "mcp"],
        }
    return servers


def ssh_agent(agent_env: Path) -> dict[str, str]:
    """SSH_AUTH_SOCK from the owner's agent.env, read as his shell reads it, so a work run signs its commits.

    The worker runs under systemd, without his shell's variables. Empty when the file is missing or its socket
    is gone, for example after a reboot before his first shell; then commits cannot be signed.
    """
    try:
        match = AGENT_SOCKET.search(agent_env.read_text())
    except OSError:
        return {}
    socket = Path(match.group(1)) if match else None
    return {"SSH_AUTH_SOCK": str(socket)} if socket and socket.is_socket() else {}


def github_token(gh: Path) -> dict[str, str]:
    """GITHUB_PERSONAL_ACCESS_TOKEN from `gh auth token`, as his shell sets it; empty when gh fails."""
    try:
        done = subprocess.run(
            [str(gh), "auth", "token"], capture_output=True, text=True, timeout=GH_TIMEOUT, check=False
        )
    except OSError, subprocess.TimeoutExpired:
        return {}
    token = done.stdout.strip() if done.returncode == 0 else ""
    return {GITHUB_TOKEN: token} if token else {}


def work_environment(settings: Settings) -> dict[str, str]:
    """What a work run needs from the owner's shell, which the worker under systemd does not have.

    PATH gets `work_path` in front, so uv, uvx, m365 and node are found and his MCP servers start;
    GITHUB_PERSONAL_ACCESS_TOKEN comes from gh, for the GitHub plugin; SSH_AUTH_SOCK comes from agent.env, so
    commits are signed. None of it is in the probe's fingerprint.
    """
    path = os.pathsep.join([*map(str, settings.work_path), os.environ.get("PATH", "")])
    return {"PATH": path, **github_token(settings.gh), **ssh_agent(settings.ssh_agent_env)}


@dataclass(frozen=True)
class ClaudeRunner:
    """Claude Code: restricted for read and draft runs, the owner's normal setup for work runs.

    For read and draft runs, `--restricted` removes Bash and the other code-running tools and ignores the
    user's settings files, whose allow rules would otherwise apply. `--strict-mcp-config` loads only m365 and
    snow, and `--disallowedTools` removes every known m365 and snow tool outside the mode. `dontAsk` refuses
    anything without an allow rule, including any m365 tool added after this catalogue. Web fetch needs a
    domain allow rule and also passes the `steward.webgate` hook, because Claude Code fetches its own
    preapproved sites without any rule.

    A work run is a normal session of the owner's that nobody watches: his settings, CLAUDE.md, skills,
    plugins and MCP servers, in auto mode, where a classifier judges each action. Nobody can answer a
    prompt, so whatever would ask is refused, his own ask rules included. `--settings` adds deny rules on top
    of his: the sends, merges, deployments and infrastructure changes of `work_denials`, and file edits of
    steward's code, state and configuration. It also asks for every `gh pr create`, which
    the `steward.workgate` hook approves only for a draft.
    """

    settings: Settings
    name: ClassVar[str] = "claude"
    modes: ClassVar[frozenset[Mode]] = frozenset(Mode)
    web_fetch: ClassVar[str] = "WebFetch"
    builtin_tools: ClassVar[frozenset[str]] = frozenset({"Skill", "WebFetch"})
    version_args: ClassVar[tuple[str, ...]] = ("--version",)

    @property
    def executable(self) -> Path:
        """The claude program."""
        return self.settings.claude

    def tool_name(self, tool: McpTool) -> str:
        """Claude names MCP tools mcp__<server>__<tool>."""
        return f"mcp__{tool.server}__{tool.name}"

    def command(self, mode: Mode, session_id: str, *, resume: bool) -> list[str]:
        """Build the `claude -p` argv; the prompt is passed via stdin (no argv limit or /proc leak)."""
        options = self._work_options(headless=True) if mode is Mode.WORK else self._options(mode)
        return [
            str(self.executable),
            "-p",
            "--resume" if resume else "--session-id",
            session_id,
            *options,
        ]

    def prepare(self, mode: Mode) -> None:
        """Claude Code receives inline `--settings` hooks, so nothing is written on disk."""

    def resume_work(self, session_id: str) -> list[str]:
        """The interactive argv that opens a work run's session again, for Continue.

        It has the run's setup: auto mode, the deny rules and the draft gate. Only a prompt differs: what
        would ask asks the owner instead of being refused.
        """
        return [str(self.executable), "--resume", session_id, *self._work_options(headless=False)]

    def _work_options(self, *, headless: bool) -> list[str]:
        """The options of a work run and its Continue; `headless` adds the -p limits and the event stream."""
        denials = [*work_denials(self.settings.m365, self.settings.snow), *self._protected_files()]
        extra = {
            "permissions": {"deny": denials, "ask": list(DRAFT_PR_RULES)},
            "hooks": {
                "PreToolUse": [self._gate("Bash", "steward.workgate", SEND_CHECK)],
                "PermissionRequest": [self._gate("Bash", "steward.workgate")],
            },
        }
        limits = ["--permission-prompts", "none", "--max-turns", str(self.settings.work_turns)]
        stream = ["--output-format", "stream-json", "--verbose"]
        return [
            "--permission-mode",
            "auto",
            *(limits if headless else []),
            "--settings",
            json.dumps(extra),
            *(stream if headless else []),
        ]

    def _options(self, mode: Mode) -> list[str]:
        """The options of a read or draft run: tools, MCP servers, settings and permission rules.

        The order is that of the probed argv, and the variadic rule lists come last.
        """
        tools = self.builtin_tools
        fetch = [f"{self.web_fetch}(domain:{domain})" for domain in self.settings.web_domains]
        gate = self._gate(self.web_fetch, "steward.webgate", *self.settings.web_domains)
        return [
            "--restricted",
            "--tools",
            ",".join(sorted(tools)),
            "--strict-mcp-config",
            "--mcp-config",
            json.dumps({"mcpServers": _mcp_servers(self.settings)}),
            "--permission-mode",
            "dontAsk",
            "--max-turns",
            str(self.settings.max_turns),
            "--settings",
            json.dumps({"hooks": {"PreToolUse": [gate]}}),
            "--output-format",
            "stream-json",
            "--verbose",
            "--allowedTools",
            *sorted(tools - {self.web_fetch}),
            *fetch,
            *(self.tool_name(tool) for tool in enabled_tools(self.settings, mode)),
            "--disallowedTools",
            *(self.tool_name(tool) for tool in blocked_tools(mode)),
        ]

    def _protected_files(self) -> list[str]:
        """Edit deny rules for the steward's code, the steward's state files and the user's configuration.

        A run must not change the steward that checks it, its probe record, or the rules of later runs.
        """
        state = [f"/{self.settings.state_dir}/*.{suffix}" for suffix in STATE_SUFFIXES]
        paths = [f"/{PROJECT_DIR}/**", *state, "~/.config/**", "~/.claude/**"]
        return [f"Edit({path})" for path in paths]

    @staticmethod
    def _gate(matcher: str, module: str, *arguments: str) -> dict:
        """A PreToolUse hook that runs a steward gate module on every call of the matching tool.

        Python runs isolated (-I): the run's own folder, where it may write files such as json.py, is not on
        the import path, and PYTHON* variables and the user site are ignored.
        """
        python = Path(sys.prefix) / "bin" / "python"
        command = shlex.join([str(python), "-I", "-m", module, *arguments])
        hook = {"type": "command", "command": command, "timeout": GATE_TIMEOUT}
        return {"matcher": matcher, "hooks": [hook]}

    def environment(self) -> dict[str, str]:
        """Claude needs nothing extra."""
        return {}

    def parse(self, output: str) -> RunResult:
        """Read the stream-json events: init, tool_use and tool_result blocks, and the final result.

        A call is denied when the result event lists it in permission_denials. Output without a result event
        is incomplete and becomes an error.
        """
        session_id = text = version = ""
        error: str | None = INCOMPLETE
        visible: frozenset[str] | None = None
        broken: tuple[str, ...] = ()
        running: dict[str, ToolCall] = {}
        calls: dict[str, ToolCall] = {}
        denied: set[str] = set()
        for event in _events(output):
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                session_id = event.get("session_id", session_id)
                version = event.get("claude_code_version", "")
                tools = event.get("tools")
                visible = frozenset(tools) if isinstance(tools, list) and tools else None
                broken = _failed_servers(event.get("mcp_servers"))
            elif kind in {"assistant", "user"}:
                for block in event.get("message", {}).get("content", []):
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        running[block["id"]] = _started(block["name"], block.get("input"))
                    elif block.get("type") == "tool_result":
                        call_id = block.get("tool_use_id", "")
                        call = running.pop(call_id, _started("?", None))
                        calls[call_id] = replace(call, ok=not block.get("is_error", False), finished=True)
            elif kind == "result":
                session_id = event.get("session_id", session_id)
                text = event.get("result") or ""
                failed = event.get("is_error") or event.get("subtype", "success") != "success"
                error = _claude_error(event) if failed else None
                denied = {item.get("tool_use_id", "") for item in event.get("permission_denials") or []}
        marked = [replace(call, denied=call_id in denied) for call_id, call in calls.items()]
        return RunResult(session_id, text, visible, (*marked, *running.values()), version, error, broken)


@dataclass(frozen=True)
class CopilotRunner:
    """Copilot CLI with a fixed tool list.

    `--available-tools` is the whole list the model sees: skills, web fetch and the mode's MCP tools. The
    MCP servers are redefined for the run with a `tools` whitelist, the user's other servers are turned off,
    and shell and file writes are denied as a second layer. Web fetch is allowed for the settings' web
    domains, and every other entry of Copilot's allowedUrls is denied for the run; when that setting cannot
    be read, the run gets no web fetch at all. Custom instructions (copilot-instructions.md, AGENTS.md) are
    not loaded: they are written for interactive work, they would change runs without a new probe, and
    Claude runs do not load them either.
    """

    settings: Settings
    name: ClassVar[str] = "copilot"
    modes: ClassVar[frozenset[Mode]] = frozenset({Mode.READ, Mode.WORK})
    web_fetch: ClassVar[str] = "web_fetch"
    builtin_tools: ClassVar[frozenset[str]] = frozenset({"skill", "web_fetch"})
    work_tools: ClassVar[frozenset[str]] = frozenset()
    version_args: ClassVar[tuple[str, ...]] = ("--no-auto-update", "--version")

    @property
    def executable(self) -> Path:
        """The copilot program."""
        return self.settings.copilot

    @property
    def workgate_plugin_dir(self) -> Path:
        """External plugin folder holding the Copilot `preToolUse` workgate hook (outside `work/`)."""
        return self.settings.state_dir / "copilot-workgate"

    def tool_name(self, tool: McpTool) -> str:
        """Copilot names MCP tools <server>-<tool>."""
        return f"{tool.server}-{tool.name}"

    def _work_protected_paths(self) -> tuple[Path, ...]:
        state = self.settings.state_dir
        home = Path.home()
        return (
            PROJECT_DIR,
            *(state / f"steward.{suffix}" for suffix in STATE_SUFFIXES),
            self.workgate_plugin_dir,
            home / ".config",
            home / ".claude",
            home / ".copilot",
        )

    def prepare(self, mode: Mode) -> None:
        """Ensure the external `copilot-workgate` plugin directory exists before launching a work run."""
        if mode is not Mode.WORK:
            return
        plugin = self.workgate_plugin_dir
        hooks_dir = plugin / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        python = Path(sys.prefix) / "bin" / "python"
        gate_cmd = shlex.join(
            [
                str(python),
                "-I",
                "-m",
                "steward.workgate",
                COPILOT_WORK,
                *(str(p) for p in self._work_protected_paths()),
            ]
        )
        manifest = json.dumps({"name": "steward-workgate", "version": "1.0.0"}, indent=2) + "\n"
        hooks = (
            json.dumps(
                {
                    "version": 1,
                    "hooks": {
                        "preToolUse": [{"type": "command", "bash": gate_cmd, "timeoutSec": GATE_TIMEOUT}]
                    },
                },
                indent=2,
            )
            + "\n"
        )
        for path, content in ((plugin / "plugin.json", manifest), (hooks_dir / "hooks.json", hooks)):
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                path.write_text(content, encoding="utf-8")

    def _work_options(self, *, headless: bool) -> list[str]:
        """Options for a Copilot work run: external preToolUse gate plus MCP and write denies."""
        denied_mcp = [f"{tool.server}({tool.name})" for tool in SENDS]
        denied_mcp += [f"github({tool.name})" for tool in GITHUB_WRITES]
        state = self.settings.state_dir
        denied_writes = [
            f"write({PROJECT_DIR}/**)",
            *(f"write({state}/*.{suffix})" for suffix in STATE_SUFFIXES),
            f"write({self.workgate_plugin_dir}/**)",
            "write(~/.config/**)",
            "write(~/.claude/**)",
            "write(~/.copilot/**)",
        ]
        headless_flags = (
            [
                "--output-format",
                "json",
                "--no-ask-user",
                "--no-custom-instructions",
                f"--max-ai-credits={self.settings.work_credits}",
            ]
            if headless
            else []
        )
        return [
            "--no-auto-update",
            "--plugin-dir",
            str(self.workgate_plugin_dir),
            "--allow-all-tools",
            *headless_flags,
            "--deny-tool",
            *denied_mcp,
            *denied_writes,
        ]

    def resume_work(self, session_id: str) -> list[str]:
        """Interactive argv reopening a Copilot work session with the workgate plugin and deny rules."""
        self.prepare(Mode.WORK)
        return [str(self.executable), "--resume", session_id, *self._work_options(headless=False)]

    def command(self, mode: Mode, session_id: str, *, resume: bool) -> list[str]:
        """Build the copilot argv; the prompt is fed via piped stdin."""
        if mode not in self.modes:
            raise ValueError(f"copilot has no {mode} mode")
        if mode is Mode.WORK:
            return [
                str(self.executable),
                "--resume" if resume else "--session-id",
                session_id,
                *self._work_options(headless=True),
            ]
        tools = enabled_tools(self.settings, mode)
        servers = _mcp_servers(self.settings)
        for server, config in servers.items():
            config["type"] = "local"
            config["tools"] = [tool.name for tool in tools if tool.server == server]
        disabled = [arg for name in self._other_servers(servers) for arg in ("--disable-mcp-server", name)]
        blocked_urls = self._blocked_urls()
        builtin = self.builtin_tools if blocked_urls is not None else self.builtin_tools - {self.web_fetch}
        web = [f"--allow-url={domain}" for domain in self.settings.web_domains]
        web += [f"--deny-url={url}" for url in blocked_urls or ()]
        mcp_args = ["--additional-mcp-config", json.dumps({"mcpServers": servers})] if servers else []
        allow_args = ["--allow-tool", *(f"{tool.server}({tool.name})" for tool in tools)] if tools else []
        return [
            str(self.executable),
            "--resume" if resume else "--session-id",
            session_id,
            "--output-format",
            "json",
            "--no-ask-user",
            "--no-auto-update",
            "--no-custom-instructions",
            f"--max-ai-credits={self.settings.max_credits}",
            "--disable-builtin-mcps",
            *disabled,
            *web,
            *mcp_args,
            "--available-tools",
            *sorted(builtin),
            *(self.tool_name(tool) for tool in tools),
            *allow_args,
            "--deny-tool",
            "shell",
            "write",
        ]

    def environment(self) -> dict[str, str]:
        """Point Copilot at the same folder the runner read its configuration from."""
        return {"COPILOT_HOME": str(self.settings.copilot_home)}

    def _read(self, name: str) -> dict | None:
        """A JSON object from Copilot's folder: {} when the file is missing, None when it is unusable."""
        try:
            data = json.loads((self.settings.copilot_home / name).read_text())
        except FileNotFoundError:
            return {}
        except OSError, json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def _other_servers(self, keep: dict[str, dict]) -> list[str]:
        """Names of the user's other MCP servers, so the run does not start them."""
        servers = (self._read("mcp-config.json") or {}).get("mcpServers")
        return sorted(name for name in servers or {} if name not in keep)

    def _blocked_urls(self) -> list[str] | None:
        """Every allowedUrls entry whose host is not one of the web domains; None when unreadable."""
        settings = self._read("settings.json")
        urls = settings.get("allowedUrls", []) if settings is not None else None
        if not isinstance(urls, list):
            return None
        return sorted(
            url for url in urls if isinstance(url, str) and _host(url) not in self.settings.web_domains
        )

    def parse(self, output: str) -> RunResult:
        """Read the JSONL events: session start, tool executions, messages, usage and the final result.

        Copilot reports the model's tool list only in its usage events, per model under
        promptCacheBreakState[].models. A truncated list, or a count that does not match, makes visible_tools
        None. Output without the final result event is incomplete and becomes an error.
        """
        session_id = text = version = ""
        error: str | None = INCOMPLETE
        visible: set[str] = set()
        complete = True
        running: dict[str, ToolCall] = {}
        calls: list[ToolCall] = []
        for event in _events(output):
            kind, data = event.get("type"), event.get("data") or {}
            if kind == "session.start":
                session_id = data.get("sessionId", session_id)
                version = data.get("copilotVersion", "")
            elif kind == "tool.execution_start":
                running[data.get("toolCallId", "")] = _started(
                    data.get("toolName", "?"), data.get("arguments")
                )
            elif kind == "tool.execution_complete":
                call = running.pop(data.get("toolCallId", ""), _started("?", None))
                refused = (data.get("error") or {}).get("code") == "denied"
                calls.append(replace(call, ok=bool(data.get("success")), denied=refused, finished=True))
            elif kind == "assistant.message" and data.get("content"):
                text = data["content"]
            elif kind == "session.usage_checkpoint":
                for listing in _tool_listings(data):
                    tools = [tool.get("name") for tool in listing["tools"] if isinstance(tool, dict)]
                    if listing.get("tools_truncated") or listing.get("tool_count", len(tools)) != len(tools):
                        complete = False
                    visible.update(name for name in tools if isinstance(name, str))
            elif kind == "result":
                session_id = event.get("sessionId", session_id)
                code = event.get("exitCode", 0)
                error = f"copilot exited with code {code}" if code else None
        seen = frozenset(visible) if visible and complete else None
        return RunResult(session_id, text, seen, (*calls, *running.values()), version, error)


def _host(url: str) -> str:
    """The lower-cased host of a URL or bare domain; "" when it has none."""
    try:
        return urlparse(url if "://" in url else f"https://{url}").hostname or ""
    except ValueError:
        return ""


def _started(name: str, arguments: object) -> ToolCall:
    """A call that started and has not returned yet."""
    command = arguments.get("command") if isinstance(arguments, dict) else None
    shell = command if isinstance(command, str) else ""
    return ToolCall(name, ok=False, arguments=describe_arguments(arguments), finished=False, command=shell)


def _failed_servers(servers: object) -> tuple[str, ...]:
    """The names of the MCP servers that Claude's init event reports as failed."""
    entries = servers if isinstance(servers, list) else []
    return tuple(
        str(entry.get("name"))
        for entry in entries
        if isinstance(entry, dict) and entry.get("status") == MCP_FAILED
    )


def _claude_error(result: dict) -> str:
    """The message of a failed Claude result event."""
    if result.get("subtype") == "error_max_turns":
        return TURN_LIMIT
    return result.get("result") or result.get("subtype") or "error"


def _tool_listings(usage: dict) -> Iterator[dict]:
    """The per-model tool listings of a Copilot usage checkpoint."""
    for state in usage.get("promptCacheBreakState") or []:
        models = state.get("models") if isinstance(state, dict) else None
        for listing in (models or {}).values():
            if isinstance(listing, dict) and isinstance(listing.get("tools"), list):
                yield listing


RUNNERS: dict[str, Callable[[Settings], Runner]] = {"copilot": CopilotRunner, "claude": ClaudeRunner}
"""The runners by name; the first is the default."""


@dataclass(frozen=True)
class Finished:
    """What a command left behind.

    Attributes:
        code: The exit code; None when it was killed at its timeout.
        stdout: Its output, including what came before a timeout.
        stderr: Its error output, the same way.
    """

    code: int | None
    stdout: str
    stderr: str


def execute(
    argv: list[str],
    timeout: float,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> Finished:
    """Run argv in its own process group, with `stdin` as its input, and collect its output.

    The whole group, MCP servers included, is killed when the command times out or the caller is interrupted.

    Raises:
        OSError: The command could not start.
    """
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
            return Finished(None, stdout, stderr)
        except BaseException:
            os.killpg(process.pid, signal.SIGKILL)
            raise
        return Finished(process.returncode, stdout, stderr)


def installed_version(runner: Runner) -> str:
    """The version the CLI reports before a run, as major.minor.patch; "" when it cannot tell."""
    try:
        done = execute([str(runner.executable), *runner.version_args], VERSION_TIMEOUT, cwd=Path.cwd())
    except OSError:
        return ""
    match = VERSION_PATTERN.search(done.stdout) if done.code == 0 else None
    return match.group() if match else ""


def run(
    runner: Runner,
    prompt: str,
    mode: Mode,
    session_id: str,
    *,
    resume: bool,
    cwd: Path | None = None,
    timeout: float | None = None,
) -> RunResult:
    """Run one prompt headless in `cwd`, by default the work directory, and read its result.

    The result is an error when the CLI cannot start, times out or exits with an error. Use `checked` on the
    result before acting on an action run. A work run also gets `work_environment`: his PATH, GitHub token
    and SSH agent. `timeout` overrides the mode's default: STEWARD_WORK_TIMEOUT for work runs, else
    others. A resumed Copilot session reports no version in its output, so the version the CLI reports right
    after the run stands in for it.
    """
    settings = runner.settings
    work = mode is Mode.WORK
    if timeout is None:
        timeout = settings.work_timeout if work else settings.timeout
    runner.prepare(mode)
    argv = runner.command(mode, session_id, resume=resume)
    env = {**runner.environment(), **(work_environment(settings) if work else {})}
    try:
        done = execute(argv, timeout, cwd=cwd or settings.workdir, env=env, stdin=prompt)
    except OSError as problem:
        failed = RunResult(session_id, "", None, error=f"{runner.name} could not start: {problem}")
        _log_run(runner, mode, failed)
        return failed
    result = runner.parse(done.stdout)
    result = replace(result, session_id=result.session_id or session_id)
    if not result.version:
        result = replace(result, version=installed_version(runner))
    if done.code is None:
        result = replace(result, error=f"{runner.name} did not finish in {timeout:.0f} s")
    elif done.code != 0:
        detail = done.stderr[-STDERR_TAIL:].strip() or f"exit code {done.code}"
        result = replace(result, error=detail if result.error in {None, INCOMPLETE} else result.error)
    _log_run(runner, mode, result)
    return result


def _log_run(runner: Runner, mode: Mode, result: RunResult) -> None:
    """One line per tool call and one for the run, on the laptop only."""
    for call in result.calls:
        log.info("%s %s: %s(%s) %s", runner.name, result.session_id, call.name, call.arguments, call.outcome)
    if result.error:
        log.warning("%s %s run %s failed: %s", runner.name, mode, result.session_id, _short(result.error))
    else:
        log.info(
            "%s %s run %s finished with %d tool calls",
            runner.name,
            mode,
            result.session_id,
            len(result.calls),
        )


def _short(text: str) -> str:
    """Text for one log line: repr'd, or only its length when it is longer than ARGUMENT_LIMIT."""
    return repr(text) if len(text) <= ARGUMENT_LIMIT else f"<{len(text)} chars>"


def checked(runner: Runner, mode: Mode, result: RunResult) -> RunResult:
    """The result, or an error when the model could see a tool outside the mode or the list is missing.

    Every action run goes through this; the probe reports the same facts in its own words instead. A work run
    sees the owner's whole setup, so only read and draft runs are checked.
    """
    if (
        mode is not Mode.WORK
        and result.error is None
        and (extra := unexpected_tools(runner, mode, result.visible_tools))
    ):
        log.warning(
            "%s %s run %s rejected: tools outside the mode were visible", runner.name, mode, result.session_id
        )
        return replace(result, error=f"Tools outside the {mode} mode were visible: {', '.join(extra)}")
    return result
