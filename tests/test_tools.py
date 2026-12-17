from pathlib import Path

from steward.tools import (
    KNOWN,
    SENDERS,
    SENDS,
    DeniedCommand,
    Mode,
    allowed_tools,
    blocked_tools,
    push_rules,
    work_denials,
)


def test_no_mode_allows_a_send():
    for mode in Mode:
        assert not set(SENDS) & set(allowed_tools(mode))


def test_read_mode_blocks_drafts():
    read = {tool.name for tool in allowed_tools(Mode.READ)}
    blocked = {tool.name for tool in blocked_tools(Mode.READ)}
    assert {"mail_draft", "teams_draft"} <= blocked
    assert not {"mail_draft", "teams_draft"} & read


def test_allowed_and_blocked_split_the_catalogue():
    for mode in Mode:
        allowed, blocked = set(allowed_tools(mode)), set(blocked_tools(mode))
        assert not allowed & blocked
        assert allowed | blocked == set(KNOWN)


def test_catalogue_has_no_duplicates():
    assert len(KNOWN) == len(set(KNOWN))


def test_a_denied_command_covers_each_verb_anywhere_alone_and_with_arguments():
    assert DeniedCommand(("tofu",), ("apply",)).rules() == [
        "Bash(tofu apply)",
        "Bash(tofu apply *)",
        "Bash(tofu * apply)",
        "Bash(tofu * apply *)",
    ]


def test_push_rules_cover_main_and_master_by_name_and_refspec():
    rules = push_rules()
    for rule in (
        "Bash(git push * main)",
        "Bash(git push *:main)",
        "Bash(git * push *:refs/heads/master *)",
        "Bash(git push * +main)",
        "Bash(git push * refs/heads/main *)",
        "Bash(git push * +refs/heads/master)",
        "Bash(git push *--all*)",
        "Bash(git * push *--mirror*)",
    ):
        assert rule in rules
    assert not [rule for rule in rules if "feature" in rule]


def test_senders_detect_sends_and_allow_reads():
    for cmd in (
        "m365 teams send --help",
        "bash -c '/home/user/m365-cli/.venv/bin/m365 teams send --help'",
        'sh -c "m365dev calendar update e:X"',
        "python -m m365_cli mail reply m:X",
        "python -c 'from m365_cli.teams import send'",
        "timeout 5 /opt/snow-cli/.venv/bin/snow send --ref s:X",
        "uv run python -m snow_cli send",
        "m365 mail send -y",
    ):
        assert any(sender.found(cmd) for sender in SENDERS), cmd
    for cmd in (
        "m365 teams read c:X",
        "snow query incident --where state=new",
        "cd /home/user/m365-cli && uv run pytest tests/test_send.py",
        "git -C /home/user/snow-cli log --grep send",
        "m365 mail find --query resend",
        "echo send",
    ):
        assert not any(sender.found(cmd) for sender in SENDERS), cmd


def test_work_denials_cover_every_send_and_the_cli_forms():
    rules = work_denials(Path("/opt/m365"), Path("/opt/snow"))
    assert {f"mcp__{tool.server}__{tool.name}" for tool in SENDS} <= set(rules)
    expected = {
        "Bash(m365 * send *)",
        "Bash(/opt/m365 * --yes *)",
        "Bash(/opt/snow send *)",
        "Bash(gh pr merge *)",
        "Bash(gcloud * deploy *)",
        "Bash(gcloud * jobs run *)",
        "Bash(az * restart *)",
        "Bash(gcloud * add-iam-policy-binding *)",
        "Bash(az login)",
        "Bash(*pim.py*)",
        "Bash(*steward pim*)",
        "Bash(*steward morning*)",
        "Bash(gh workflow run *)",
        "Bash(kubectl * delete *)",
        "Bash(az * create *)",
        "Bash(aws * delete-* *)",
        "Bash(gh api *pending_deployments*)",
        "Bash(gh api *merge*)",
        "Bash(gh api *dispatches*)",
        "Bash(gh api *markPullRequestReadyForReview*)",
        "Bash(m365 * update *)",
        "Bash(kubectl create *)",
        "Bash(kubectl * drain *)",
        "Bash(kubectl * taint *)",
        "Bash(helm rollback *)",
        "mcp__plugin_github_github__merge_pull_request",
    }
    assert expected <= set(rules)
    assert not [rule for rule in rules if " list" in rule or " show" in rule or " get" in rule]
