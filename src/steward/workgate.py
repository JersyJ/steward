import json
import re
import shlex
import sys
from pathlib import Path

from steward.tools import (
    AWS_VERBS,
    CLOUD_VERBS,
    GH_API_WORDS,
    GITHUB_WRITES,
    KUBECTL_VERBS,
    PUSH_ALL,
    PUSH_TARGETS,
    SENDERS,
    SENDS,
    WORD,
)

DRAFT_PR = ("gh", "pr", "create", "--draft")
"""The only command the gate approves: `--draft` right after `create`, where it is no other option's value."""

DRAFT_FLAG = "--draft"

SHORT_DRAFT = re.compile(r"^-[^-]*d")
"""A short option cluster with -d, which could set the draft flag again."""

GH_VARIABLES = frozenset({"GH_HOST", "GH_REPO"})
"""The only variables a draft pull request may set before gh; others such as PATH could run something else."""

EXPANSION = re.compile(r"[`$\n\\]")
"""Characters that substitute a command or a variable, even in double quotes, or continue or end a line."""

OPERATORS = frozenset(";&|<>()")
"""Characters that chain, group or redirect commands outside quotes."""

UNQUOTED = frozenset("{}*?[#")
"""Characters that bash expands into more words outside quotes (braces and globs, which can match a file
named --draft=false), or that start a comment."""

QUOTES = frozenset("'\"")

ASSIGNMENT = re.compile(r"^(?P<name>[A-Za-z_]\w*)=")

APPROVAL = {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}

SEND_REASON = "steward work runs may not send mail, Teams messages, invitations or ServiceNow changes"
WORK_DENY_REASON = "blocked by steward workgate policy"

SEND_DENIAL = {
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": SEND_REASON,
    }
}

FAILED_REASON = "the steward work gate could not check this call, so it is refused"
"""The reason on stderr when a PreToolUse event cannot be read."""

BLOCK_EXIT = 2
"""The exit code with which a Claude Code hook blocks the call and shows its stderr to the model."""

SEND_CHECK = "send"
"""Claude Code PreToolUse send check mode."""

COPILOT_WORK = "copilot-work"
"""Copilot CLI preToolUse work-mode gate (enforces sends, pushes, cloud/k8s/IaC mutations, and paths)."""

SHELL_TOOLS = frozenset({"bash", "shell", "Bash"})
WRITE_TOOLS = frozenset({"edit", "create", "write", "Edit", "Write"})
BLOCKED_TOOL_SUFFIXES = frozenset({tool.name for tool in (*SENDS, *GITHUB_WRITES)})
TOFU_VERBS = frozenset({"apply", "destroy", "import", "state"})
HELM_VERBS = frozenset({"install", "upgrade", "uninstall", "delete", "rollback"})
AWS_PREFIXES = tuple(verb.rstrip("*") for verb in AWS_VERBS)
CLOUD_SINGLE_VERBS = frozenset(verb for verb in CLOUD_VERBS if " " not in verb)
GH_MUTATING_PAIRS = (("pr", "merge"), ("pr", "ready"), ("workflow", "run"))
PUSH_BRANCH_RE = re.compile(
    r"(?:^|[\s:+])(?:refs/heads/)?(?:" + "|".join(PUSH_TARGETS) + r")(?:\s|$)",
)


def _unquoted(command: str) -> str:
    """The characters of a command line outside single and double quotes.

    It ignores backslashes, so use it only on a line without them.
    """
    outside: list[str] = []
    quote = ""
    for char in command:
        if quote:
            quote = "" if char == quote else quote
        elif char in QUOTES:
            quote = char
        else:
            outside.append(char)
    return "".join(outside)


def is_draft_pr(command: str) -> bool:
    """Whether a shell command line is one plain `gh pr create` that opens a draft.

    It must start `gh pr create --draft`, after GH_HOST=… or GH_REPO=… at most. Quoted text such as a title
    may hold any character but $, backticks, backslashes and line breaks. An operator, a brace, a glob or #
    outside quotes, an unreadable line, another `--draft` word or a short option with d makes it no.
    """
    if EXPANSION.search(command) or UNQUOTED & set(_unquoted(command)):
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return False
    if any(word and set(word) <= OPERATORS for word in words):
        return False
    while words and (assignment := ASSIGNMENT.match(words[0])) and assignment["name"] in GH_VARIABLES:
        words = words[1:]
    rest = words[len(DRAFT_PR) :]
    overrides = [word for word in rest if word.startswith(DRAFT_FLAG) or SHORT_DRAFT.match(word)]
    return tuple(words[: len(DRAFT_PR)]) == DRAFT_PR and not overrides


def is_send(command: str) -> bool:
    """Whether a command line names a send program of `SENDERS` with one of its verbs, anywhere in it."""
    return any(sender.found(command) for sender in SENDERS)


def _has_pair(tokens: list[str], first: str, second: str) -> bool:
    return any(tokens[i] == first and tokens[i + 1] == second for i in range(len(tokens) - 1))


def _denied_gh(command: str, tokens: list[str], names: set[str]) -> bool:
    if "gh" not in names:
        return False
    return (
        (_has_pair(tokens, "pr", "create") and not is_draft_pr(command))
        or any(_has_pair(tokens, a, b) for a, b in GH_MUTATING_PAIRS)
        or ("api" in names and any(word in command for word in GH_API_WORDS))
    )


def _denied_infra_or_cloud(tokens: list[str], names: set[str]) -> bool:
    return bool(
        ({"tofu", "terraform"} & names and TOFU_VERBS & names)
        or ("kubectl" in names and set(KUBECTL_VERBS) & names)
        or ("helm" in names and HELM_VERBS & names)
        or ({"az", "gcloud"} & names and (CLOUD_SINGLE_VERBS & names or _has_pair(tokens, "jobs", "run")))
        or ("aws" in names and any(tok.startswith(AWS_PREFIXES) for tok in tokens))
    )


def is_denied_work_command(command: str) -> bool:
    """Whether a shell command violates work-mode safety policy (used by Copilot CLI's preToolUse hook)."""
    if is_send(command):
        return True
    tokens = [word.rsplit("/", 1)[-1] for word in WORD.findall(command)]
    names = set(tokens)
    pim = (
        "pim.py" in command or _has_pair(tokens, "steward", "pim") or _has_pair(tokens, "steward", "morning")
    )
    bad_push = (
        "git" in names
        and "push" in names
        and (any(opt in command for opt in PUSH_ALL) or bool(PUSH_BRANCH_RE.search(command)))
    )
    return pim or bad_push or _denied_gh(command, tokens, names) or _denied_infra_or_cloud(tokens, names)


PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)


def _is_protected_path(raw: object, protected: tuple[Path, ...], *, cwd: Path | None = None) -> bool:
    if not isinstance(raw, str) or not raw:
        return False
    try:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute() and cwd is not None:
            candidate = cwd / candidate
        target = candidate.resolve()
    except OSError:
        return True
    return any(target == root or target.is_relative_to(root) for root in protected)


def _copilot_deny(reason: str) -> dict:
    return {"permissionDecision": "deny", "permissionDecisionReason": reason}


def _parse_copilot_args(raw: object) -> dict | None:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else {}
    return raw if isinstance(raw, dict) else {}


def _check_apply_patch(raw_args: object, protected: tuple[Path, ...], cwd: Path | None) -> dict | None:
    if not isinstance(raw_args, str) or not raw_args:
        return _copilot_deny(FAILED_REASON)
    for match in PATCH_PATH_RE.finditer(raw_args):
        if _is_protected_path(match.group(1).strip(), protected, cwd=cwd):
            return _copilot_deny(WORK_DENY_REASON)
    return None


def _check_shell(args: dict) -> dict | None:
    command = args.get("command")
    if not isinstance(command, str):
        return _copilot_deny(FAILED_REASON)
    reason = (
        SEND_REASON if is_send(command) else (WORK_DENY_REASON if is_denied_work_command(command) else "")
    )
    return _copilot_deny(reason) if reason else None


def copilot_work_decision(event: object, *, protected: tuple[Path, ...] = ()) -> dict | None:
    """Evaluate a Copilot CLI `preToolUse` event in work mode; returns a deny dict or None to allow."""
    if not isinstance(event, dict):
        return _copilot_deny(FAILED_REASON)
    tool_name = str(event.get("toolName") or "")
    raw_args = event.get("toolArgs")
    cwd_raw = event.get("cwd")
    cwd = Path(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw else None
    if tool_name == "apply_patch":
        return _check_apply_patch(raw_args, protected, cwd)
    args = _parse_copilot_args(raw_args)
    if args is None:
        return _copilot_deny(FAILED_REASON)
    if tool_name in SHELL_TOOLS:
        return _check_shell(args)
    if tool_name in WRITE_TOOLS:
        path = args.get("path") or args.get("file_path") or args.get("filePath")
        return _copilot_deny(WORK_DENY_REASON) if _is_protected_path(path, protected, cwd=cwd) else None
    bare = tool_name.split("-", 1)[-1].rsplit("__", maxsplit=1)[-1]
    return _copilot_deny(SEND_REASON) if bare in BLOCKED_TOOL_SUFFIXES else None


def decide(event: object, *, send_check: bool = False) -> dict | None:
    """The Claude Code hook's answer to a Bash event; None is no decision.

    The send check refuses a send; the draft gate approves a draft pull request.
    """
    tool_input = event.get("tool_input") if isinstance(event, dict) else None
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None
    if send_check:
        return SEND_DENIAL if is_send(command) else None
    return APPROVAL if is_draft_pr(command) else None


def main(argv: list[str] | None = None) -> int:
    """Read a hook event from stdin and print the decision.

    Modes:
    - no args: Claude Code PermissionRequest draft-PR gate
    - `send`: Claude Code PreToolUse send check
    - `copilot-work [protected_path...]`: Copilot CLI preToolUse work-mode gate
    """
    args = argv if argv is not None else sys.argv[1:]
    if args and args[0] == COPILOT_WORK:
        protected = tuple(Path(p).expanduser().resolve() for p in args[1:])
        try:
            event = json.load(sys.stdin)
        except ValueError:
            print(json.dumps(_copilot_deny(FAILED_REASON)))
            return 0
        answer = copilot_work_decision(event, protected=protected)
        if answer is not None:
            print(json.dumps(answer))
        return 0
    send_check = args == [SEND_CHECK]
    try:
        event = json.load(sys.stdin)
    except ValueError:
        if send_check:
            print(FAILED_REASON, file=sys.stderr)
            return BLOCK_EXIT
        return 0
    answer = decide(event, send_check=send_check)
    if answer is not None:
        print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
