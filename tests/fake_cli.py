#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

DRAFT_REF = "s:ABC2345"


def main(arguments: list[str]) -> int:
    """A stand-in for m365, snow and claude: records each call and answers like the real command, or fails.

    FAKE_CLI_RECORD is the JSON Lines file each call is appended to, with the program's name, its arguments,
    its stdin and its folder. An argument equal to FAKE_CLI_FAIL makes the call fail, FAKE_CLI_SLEEP makes it
    hang, and FAKE_CLI_NO_REF makes `draft` print a preview without a ref. As claude it prints the stream in
    the file FAKE_CLAUDE_OUTPUT.
    """
    stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    program = Path(sys.argv[0]).name
    call = {"program": program, "argv": arguments, "stdin": stdin, "cwd": str(Path.cwd())}
    with Path(os.environ["FAKE_CLI_RECORD"]).open("a", encoding="utf-8") as record:
        record.write(json.dumps(call, ensure_ascii=False) + "\n")
    if program == "claude":
        print(Path(os.environ["FAKE_CLAUDE_OUTPUT"]).read_text(), end="")
        return 0
    if os.environ.get("FAKE_CLI_SLEEP") in arguments:
        time.sleep(30)
    if os.environ.get("FAKE_CLI_FAIL") in arguments:
        print("Error: the fake command was told to fail.", file=sys.stderr)
        return 1
    if "draft" in arguments:
        ref = "" if os.environ.get("FAKE_CLI_NO_REF") else f"{DRAFT_REF} "
        print(f"Draft {ref}on snow.example.com (not sent)\nINC0000001 (incident): state New")
        print("Comment (the caller sees it and may get a mail):")
        print("Draft s:ZZZ9999 on another.example.com (not sent)")
        return 0
    if "send" in arguments:
        print(f"Sent {DRAFT_REF}. INC0000001 now: state New")
        if os.environ.get("FAKE_CLI_CHECK"):
            print("Check: Additional comments not found as a new entry")
        return 0
    print("Sent.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
