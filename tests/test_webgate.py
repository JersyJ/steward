import io
import json

import pytest

from steward.webgate import BLOCK_EXIT, FAILED_REASON, decision, main

DOMAINS = frozenset({"learn.microsoft.com"})


def fetch(url: object) -> dict:
    return {"tool_name": "WebFetch", "tool_input": {"url": url}}


def test_domain_allowlist_and_denials():
    assert decision(fetch("https://learn.microsoft.com/en-us/azure/"), DOMAINS) is None
    for url in (
        "https://docs.python.org/3/",
        "https://learn.microsoft.com.evil.example/",
        "https://sub.learn.microsoft.com/",
        "http://learn.microsoft.com/",
        "https://[broken/",
        None,
        42,
    ):
        answer = decision(fetch(url), DOMAINS)
        assert answer is not None and answer["hookSpecificOutput"]["permissionDecision"] == "deny", url


def test_main_and_unreadable_events(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(fetch("https://learn.microsoft.com/x"))))
    assert main(["learn.microsoft.com"]) == 0 and capsys.readouterr().out == ""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(fetch("https://docs.python.org/"))))
    assert main(["learn.microsoft.com"]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    for event in ("not json", "[]", '{"tool_input": "https://learn.microsoft.com/"}', "{}"):
        monkeypatch.setattr("sys.stdin", io.StringIO(event))
        assert main(["learn.microsoft.com"]) == BLOCK_EXIT
        out, err = capsys.readouterr()
        assert out == "" and FAILED_REASON in err
