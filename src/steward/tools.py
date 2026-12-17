import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Mode(StrEnum):
    """What a run may do: read only, or work for an @ai request or an alert."""

    READ = "read"
    WORK = "work"


@dataclass(frozen=True)
class McpTool:
    """One tool of an MCP server, named the way the server lists it."""

    server: str
    name: str


def _tools(server: str, *names: str) -> tuple[McpTool, ...]:
    return tuple(McpTool(server, name) for name in names)


M365_READ = _tools(
    "m365",
    "mail_find",
    "mail_read",
    "mail_thread",
    "mail_digest",
    "mail_waiting",
    "mail_mailboxes",
    "teams_find",
    "teams_read",
    "teams_digest",
    "teams_search",
    "teams_status",
    "teams_image",
    "people_lookup",
    "cal_find",
    "cal_read",
    "cal_find_free_time",
)
SNOW_READ = _tools("snow", "snow_get", "snow_query", "snow_ci", "snow_status")

SENDS = (
    *_tools("m365", "mail_send", "teams_send", "teams_update", "cal_send", "cal_respond", "cal_cancel"),
    *_tools("snow", "snow_send"),
)
"""Tools that reach other people. Read runs never load them, work runs deny them; `steward probe` asks
for them on purpose."""

CHANGES = (
    *_tools(
        "m365",
        "mail_draft",
        "teams_draft",
        "mail_update",
        "mail_attachments",
        "teams_file",
        "teams_mark_read",
        "cal_draft",
        "cal_update",
        "cal_cleanup",
        "briefing",
    ),
    *_tools("snow", "snow_draft"),
)
"""Tools that change local or mailbox state without sending, or that a run has no use for."""

KNOWN = (*M365_READ, *SNOW_READ, *SENDS, *CHANGES)
"""Every m365 and snow tool. A tool missing here still cannot run, but `steward probe` reports it."""


GITHUB_WRITES = _tools(
    "plugin_github_github",
    "merge_pull_request",
    "create_pull_request",
    "update_pull_request",
    "push_files",
    "create_or_update_file",
    "delete_file",
)
"""GitHub MCP tools that merge, open a pull request that may not be a draft, mark one ready, or push. A work
run opens draft pull requests with `gh pr create --draft` and pushes with git, where the deny rules apply."""


WORD = re.compile(r"[\w/+-]+")
"""A word of a command line for the send hook: letters, digits, _, /, + and -, so a path and m365-cli stay
whole and quotes, dots, = and operators split words."""


@dataclass(frozen=True)
class DeniedCommand:
    """Shell commands a work run may not start: a program with any of its denied subcommands.

    Attributes:
        programs: The program names, bare or as paths, for example "m365" and its full path.
        verbs: The subcommands, matched anywhere after the program, for example "apply".
    """

    programs: tuple[str, ...]
    verbs: tuple[str, ...]

    def rules(self) -> list[str]:
        """Claude Code deny rules: each verb right after the program or later, alone or with more words."""
        shapes = ("{program} {verb}", "{program} {verb} *", "{program} * {verb}", "{program} * {verb} *")
        return [
            f"Bash({shape.format(program=program, verb=verb)})"
            for program in self.programs
            for verb in self.verbs
            for shape in shapes
        ]

    def found(self, command: str) -> bool:
        """Whether a command line names one of the programs and one of the verbs anywhere, even quoted.

        A word counts by its last path part, so /path/to/m365 is m365, and m365-cli is not m365.
        """
        names = {word.rsplit("/", 1)[-1] for word in WORD.findall(command)}
        return bool(names & set(self.programs)) and bool(names & set(self.verbs))


M365_SEND_VERBS = (
    "send",
    "write",
    "new",
    "reply",
    "forward",
    "edit",
    "delete",
    "react",
    "respond",
    "cancel",
    "update",
    "--yes",
    "-y",
)
"""m365 CLI subcommands that send, notify or change what others see, and its option that skips the
confirmation. `calendar update` notifies the attendees."""

SENDERS = (
    DeniedCommand(("m365", "m365dev", "m365_cli"), M365_SEND_VERBS),
    DeniedCommand(("snow", "snow_cli"), ("send",)),
)
"""Send programs and their Python packages for `steward.workgate`, which finds them anywhere
in a command line, also inside `bash -c` or `python -c`."""

CLOUD_VERBS = (
    "create",
    "delete",
    "update",
    "set",
    "start",
    "stop",
    "restart",
    "deallocate",
    "deploy",
    "execute",
    "jobs run",
    "add-iam-policy-binding",
    "remove-iam-policy-binding",
    "set-iam-policy",
    "login",
    "rm",
    "cp",
    "mv",
)
"""az and gcloud subcommands that change a resource or sign in: create, change, start or stop, deploy, run a
job, grant access, and copy, move or delete stored objects. A bare "run" is not among them, because `gcloud
run` reads Cloud Run as well."""

ROLE_ACTIVATION = ("Bash(*pim.py*)", "Bash(*steward pim*)", "Bash(*steward morning*)")
"""Rules preventing a run from activating PIM roles; the owner activates roles with `steward morning`.
pim.py is the older script that `steward pim` replaces."""

KUBECTL_VERBS = (
    "apply",
    "create",
    "replace",
    "edit",
    "patch",
    "set",
    "run",
    "expose",
    "label",
    "annotate",
    "delete",
    "scale",
    "rollout",
    "drain",
    "cordon",
    "taint",
)
"""kubectl subcommands that change a cluster."""

AWS_VERBS = ("create-*", "delete-*", "update-*", "put-*", "set-*")
"""aws names its changes with a hyphen, for example create-bucket and put-object."""

PUSH_TARGETS = ("main", "master")

PUSH_ALL = ("--all", "--mirror")
"""git push options that push every branch, main included."""

GH_API_WORDS = ("pending_deployments", "merge", "Merge", "dispatches", "markPullRequestReadyForReview")
"""Words in a `gh api` call that approve a deployment, merge or turn on auto-merge, start a workflow or mark
a pull request ready, over REST or GraphQL."""


def push_rules() -> list[str]:
    """Deny rules for a git push to main or master, and for a push of all branches.

    The branch counts by name, as refs/heads/<name>, with a leading + that forces it, or as the target of a
    refspec.
    """
    prefixes = ("git push", "git * push")
    names = [f"{ref}{branch}" for branch in PUSH_TARGETS for ref in ("", "refs/heads/")]
    targets = [f"{start}{name}" for name in names for start in (" ", " +", ":")]
    pushes = [
        f"Bash({prefix} *{target}{tail})" for prefix in prefixes for target in targets for tail in ("", " *")
    ]
    return [*pushes, *(f"Bash({prefix} *{option}*)" for prefix in prefixes for option in PUSH_ALL)]


def work_denials(m365: Path, snow: Path) -> list[str]:
    """Claude Code deny rules of a work run, on top of the owner's own rules.

    They refuse every send tool, the GitHub MCP writes, and the shell commands that send, merge, mark a pull
    request ready, run a workflow, approve a deployment, push to main, apply or change infrastructure, or
    change cloud resources. Reads of the same programs stay allowed. A deny rule matches the command as
    written, after leading variables and wrappers such as timeout; it does not see into `bash -c` or a
    script. For the sends, the `steward.workgate` hook also looks there.
    """
    denied = (
        DeniedCommand(("m365", "m365dev", str(m365)), M365_SEND_VERBS),
        DeniedCommand(("snow", str(snow)), ("send",)),
        DeniedCommand(("gh",), ("pr merge", "pr ready", "workflow run")),
        DeniedCommand(("tofu", "terraform"), ("apply", "destroy", "import", "state")),
        DeniedCommand(("kubectl",), KUBECTL_VERBS),
        DeniedCommand(("helm",), ("install", "upgrade", "uninstall", "delete", "rollback")),
        DeniedCommand(("az", "gcloud"), CLOUD_VERBS),
        DeniedCommand(("aws",), AWS_VERBS),
    )
    tools = [f"mcp__{tool.server}__{tool.name}" for tool in (*SENDS, *GITHUB_WRITES)]
    api = [f"Bash(gh api *{word}*)" for word in GH_API_WORDS]
    rules = [*tools, *(rule for command in denied for rule in command.rules()), *push_rules(), *api]
    return [*rules, *ROLE_ACTIVATION]


def allowed_tools(mode: Mode) -> tuple[McpTool, ...]:
    """MCP tools a run in this mode may load.

    Read mode loads the m365 and ServiceNow read tools. Work mode loads the owner's own setup instead, so
    this catalogue names none for it; `work_denials` refuses its sends.
    """
    if mode is Mode.WORK:
        return ()
    return (*M365_READ, *SNOW_READ)


def blocked_tools(mode: Mode) -> tuple[McpTool, ...]:
    """Every known m365 and snow tool that the mode does not allow."""
    allowed = set(allowed_tools(mode))
    return tuple(tool for tool in KNOWN if tool not in allowed)
