import json
import sys
from urllib.parse import urlparse

DENY_REASON = "steward runs may fetch only from their web domains"

FAILED_REASON = "the steward web gate could not check this call, so it is refused"
"""The reason on stderr when the event cannot be read or the check fails."""

BLOCK_EXIT = 2
"""The exit code with which a Claude Code hook blocks the call and shows its stderr to the model."""


def decision(event: object, domains: frozenset[str]) -> dict | None:
    """The hook answer for one Claude Code PreToolUse event: a denial, or None to let the rules decide.

    A fetch is denied unless its URL is https and its host is exactly one of the domains. Claude Code
    otherwise fetches its own preapproved documentation sites without any allow rule.

    Raises:
        ValueError: The event is not a tool call with its input.
    """
    tool_input = event.get("tool_input") if isinstance(event, dict) else None
    if not isinstance(tool_input, dict):
        raise ValueError("the event has no tool input")
    if _allowed(tool_input.get("url"), domains):
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": DENY_REASON,
        }
    }


def _allowed(url: object, domains: frozenset[str]) -> bool:
    """True for an https URL whose host is exactly one of the domains; anything unparsable is not."""
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return False
    return parsed.scheme == "https" and host in domains


def main(argv: list[str] | None = None) -> int:
    """Read one PreToolUse event on stdin and print the answer; the arguments are the allowed domains.

    When the event cannot be read or the check fails, the call is blocked with exit code 2 and the reason
    on stderr, which Claude Code shows to the model.
    """
    domains = frozenset(argv if argv is not None else sys.argv[1:])
    try:
        answer = decision(json.load(sys.stdin), domains)
    except Exception as problem:
        print(f"{FAILED_REASON}: {type(problem).__name__}", file=sys.stderr)
        return BLOCK_EXIT
    if answer is not None:
        print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
