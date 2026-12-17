import json
import subprocess
from pathlib import Path

import httpx2
import pytest

from steward import cli
from steward.pim import (
    ARM,
    PORTAL_GROUPS,
    Pim,
    PimError,
    Role,
    audit_expiry,
    hours_of,
    pim_groups,
)
from steward.profile import PimTenant, Profile

SECRET = "secret-token-value"
ACCOUNT = "ann@example.com"
GROUP = "grp-example-reader-pim"
ACCESS = "grp-example-reader-access"
SCOPE_ID = "/subscriptions/s-1"
GROUPS = PimTenant(
    kind="groups",
    subscription="sub-a",
    domain="a.example.com",
    account=ACCOUNT,
    prefix="grp-",
    pim_suffix="-pim",
    access_suffix="-access",
)
RESOURCES = PimTenant(kind="resources", subscription="sub-b", domain="b.example.com", account=ACCOUNT)
POLICY = [
    {"id": "Expiration_EndUser_Assignment", "maximumDuration": "PT4H"},
    {"id": "Enablement_EndUser_Assignment", "enabledRules": ["Justification", "MultiFactorAuthentication"]},
    {"id": "Approval_EndUser_Assignment", "setting": {"isApprovalRequired": False}},
]


def instance(role: str = "Reader", end: str | None = "2026-12-31T10:00:00Z", kind: str = "") -> dict:
    props: dict = {
        "roleDefinitionId": "/providers/Microsoft.Authorization/roleDefinitions/rd-1",
        "principalId": "u-1",
        "endDateTime": end,
        "roleEligibilityScheduleId": "sched-1",
        "expandedProperties": {
            "roleDefinition": {"displayName": role},
            "scope": {"id": SCOPE_ID, "displayName": "sub-example", "type": "subscription"},
            "principal": {"displayName": "Ann Example", "type": "User"},
        },
    }
    if kind:
        props["assignmentType"] = kind
    return {"properties": props}


class FakeAz:
    """The az CLI: a valid login as ACCOUNT unless `expired`; records every argv."""

    def __init__(self, account: str = ACCOUNT, expired: int = 0) -> None:
        self.account = account
        self.expired = expired
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[1] == "login":
            self.expired = 0
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[2] == "show":
            return subprocess.CompletedProcess(argv, 0, f"{self.account}\n", "")
        if self.expired:
            self.expired -= 1
            return subprocess.CompletedProcess(argv, 1, "", "AADSTS70043: expired")
        token = json.dumps({"accessToken": SECRET, "tenant": "t-1"})
        return subprocess.CompletedProcess(argv, 0, token, "")


class Cloud:
    """Graph and ARM, answering the calls `steward pim` makes."""

    def __init__(self, member_of: tuple[str, ...] = (ACCESS,), active_after: int = 1) -> None:
        self.member_of = list(member_of)
        self.active_after = active_after
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "PUT":
            return httpx2.Response(201, json={"name": "r-1", "properties": {"status": "Provisioned"}})
        if path == "/v1.0/me/checkMemberGroups":
            self.active_after -= 1
            return httpx2.Response(200, json={"value": ["g-pim"] if self.active_after <= 0 else []})
        ids = {GROUP: "g-pim", ACCESS: "g-ap"}
        routes = {
            "/v1.0/me": {"id": "u-1", "userPrincipalName": ACCOUNT},
            "/microsoft.graph.group": {
                "value": [{"id": ids.get(name, name), "displayName": name} for name in self.member_of]
            },
            "/v1.0/groups": {"value": [{"id": "g-pim", "displayName": GROUP}]},
            "/subscriptions": {"value": [{"subscriptionId": "s-1", "state": "Enabled"}]},
            "roleEligibilityScheduleInstances": {"value": [instance()]},
            "roleAssignmentScheduleInstances": {"value": []},
            "roleManagementPolicyAssignments": {"value": [{"properties": {"effectiveRules": POLICY}}]},
        }
        body = next((body for end, body in routes.items() if path.endswith(end)), None)
        return httpx2.Response(200, json=body) if body is not None else httpx2.Response(404, text="unknown")

    def sent(self, method: str) -> list[httpx2.Request]:
        return [request for request in self.requests if request.method == method]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def make_pim(cloud: Cloud, az: FakeAz | None = None, opened: list[str] | None = None) -> Pim:
    clock = Clock()
    client = httpx2.Client(transport=httpx2.MockTransport(cloud))
    tenants = {"a": GROUPS, "b": RESOURCES}
    record = opened if opened is not None else []
    return Pim(tenants, client, run=az or FakeAz(), sleep=clock.sleep, open_url=record.append, clock=clock)


def test_pim_pure_helpers():
    for duration, hours in (
        ("PT8H", 8),
        ("P1D", 24),
        ("PT90M", 1.5),
        ("P1DT2H", 26),
        (None, None),
        ("8 hours", None),
    ):
        assert hours_of(duration) == hours
    role = Role.of(instance())
    assert role.role_id == f"{SCOPE_ID}/providers/Microsoft.Authorization/roleDefinitions/rd-1"
    events = [
        {
            "activityDisplayName": "Add member to role completed (PIM activation)",
            "additionalDetails": [
                {"key": "ResourceOriginId", "value": "g"},
                {"key": "ExpirationTime", "value": "2026-12-01T10:00:00"},
            ],
        },
        {
            "activityDisplayName": "Add member to role completed (PIM activation)",
            "additionalDetails": [
                {"key": "ResourceOriginId", "value": "g"},
                {"key": "ExpirationTime", "value": "2026-12-02T10:00:00"},
            ],
        },
    ]
    assert audit_expiry(events) == {"g": "2026-12-02T10:00:00"}
    assert pim_groups(GROUPS, {ACCESS, "grp-other-pim", "unrelated-access", "grp-plain"}) == [
        "grp-example-reader-pim",
        "grp-other-pim",
    ]


def test_a_group_activation_without_yes_only_prints(capsys: pytest.CaptureFixture[str]):
    cloud, opened = Cloud(), []
    make_pim(cloud, opened=opened).activate(GROUP, "a", 8, "Daily operations")
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "Add --yes" in out
    assert opened == []
    assert not cloud.sent("POST")
    assert SECRET not in out


def test_a_group_activation_with_yes_opens_the_portal_and_waits(capsys: pytest.CaptureFixture[str]):
    cloud, opened = Cloud(active_after=2), []
    make_pim(cloud, opened=opened).activate(GROUP, "a", 8, "Daily operations", yes=True)
    assert opened == [PORTAL_GROUPS.format(domain=GROUPS.domain)]
    assert len(cloud.sent("POST")) == 2
    out = capsys.readouterr().out
    assert f"ACTIVE: {GROUP}" in out
    assert SECRET not in out


def test_a_group_that_never_shows_up_fails():
    cloud = Cloud(active_after=10_000)
    with pytest.raises(PimError, match="not active after"):
        make_pim(cloud).activate(GROUP, "a", 8, "Daily operations", yes=True)


def test_an_active_group_needs_nothing(capsys: pytest.CaptureFixture[str]):
    cloud, opened = Cloud(member_of=(ACCESS, GROUP)), []
    make_pim(cloud, opened=opened).activate(GROUP, "a", 8, "Daily operations", yes=True)
    assert "already active" in capsys.readouterr().out
    assert opened == []


def test_bad_group_and_role_activations_are_refused():
    for name, hours, reason, error in (
        ("other-group", 8, "r", "must look like grp-<name>-pim"),
        (GROUP, 9, "r", "between 1 and 8"),
        (GROUP, 8, " ", "--reason is required"),
    ):
        with pytest.raises(PimError, match=error):
            make_pim(Cloud()).activate(name, "a", hours, reason)
    cloud = Cloud()
    for role, scope, hours, error in (
        ("Reader", None, 2, "--scope is required"),
        ("Owner", "sub-example", 2, "No eligibility"),
        ("Reader", "sub-example", 5, "above the policy maximum of 4 hours"),
    ):
        with pytest.raises(PimError, match=error):
            make_pim(cloud).activate(role, "b", hours, "r", scope, yes=True)
    assert not cloud.sent("PUT")


def test_a_role_activation_without_yes_sends_nothing(capsys: pytest.CaptureFixture[str]):
    cloud = Cloud()
    make_pim(cloud).activate("Reader", "b", 2, "Investigate an alert", "sub-example")
    out = capsys.readouterr().out
    assert "DRY RUN, nothing sent" in out
    assert '"duration": "PT2H"' in out
    assert "limits: max PT4H, justification, MFA" in out
    assert not cloud.sent("PUT")
    assert SECRET not in out


def test_a_role_activation_with_yes_sends_one_request(capsys: pytest.CaptureFixture[str]):
    cloud = Cloud()
    make_pim(cloud).activate("reader", "b", 2, "Investigate an alert", SCOPE_ID, yes=True)
    (put,) = cloud.sent("PUT")
    assert str(put.url).startswith(
        f"{ARM}{SCOPE_ID}/providers/Microsoft.Authorization/roleAssignmentScheduleRequests/"
    )
    body = json.loads(put.content)["properties"]
    assert (body["requestType"], body["justification"]) == ("SelfActivate", "Investigate an alert")
    assert body["linkedRoleEligibilityScheduleId"] == "sched-1"
    assert "status: Provisioned, request id: r-1" in capsys.readouterr().out


def test_az_signs_in_once_when_the_token_expired():
    az = FakeAz(expired=1)
    make_pim(Cloud(), az).activate(GROUP, "a", 8, "Daily operations")
    logins = [argv for argv in az.calls if argv[1] == "login"]
    assert logins == [["az", "login", "--tenant", GROUPS.domain, "--only-show-errors", "-o", "none"]]
    assert all("--tenant" not in argv for argv in az.calls if argv[1] == "account")


def test_another_account_stops_the_command():
    with pytest.raises(PimError, match=r"expected ann@example\.com"):
        make_pim(Cloud(), FakeAz(account="someone@example.com")).activate(GROUP, "a", 8, "r")


def test_status_names_the_account_and_the_active_groups(capsys: pytest.CaptureFixture[str]):
    make_pim(Cloud(member_of=(ACCESS, GROUP))).status(["a", "b"])
    out = capsys.readouterr().out
    assert f"active PIM groups: {GROUP}" in out
    assert "[ok]" in out
    assert SECRET not in out


def test_list_shows_groups_and_roles(capsys: pytest.CaptureFixture[str]):
    make_pim(Cloud()).list(["a", "b"])
    out = capsys.readouterr().out
    assert f"{GROUP:<60} eligible through the access package group" in out
    assert "Reader" in out
    assert "max PT4H" in out
    assert "Permanent assignments: 0" in out


def test_the_example_profile_activation_passes_the_name_check(
    profile: Profile, capsys: pytest.CaptureFixture[str]
):
    morning = profile.pim.morning[0]
    tenant = profile.pim.tenants[morning.tenant]
    cloud = Cloud(member_of=(morning.group.removesuffix(tenant.pim_suffix) + tenant.access_suffix,))
    pim = Pim(
        profile.pim.tenants,
        httpx2.Client(transport=httpx2.MockTransport(cloud)),
        run=FakeAz(account=tenant.account),
    )
    pim.activate(morning.group, morning.tenant, morning.hours, morning.reason)
    assert "DRY RUN" in capsys.readouterr().out


def test_the_command_refuses_an_unknown_tenant(profile: Profile, capsys: pytest.CaptureFixture[str]):
    assert cli.main(["pim", "list", "--tenant", "nowhere"]) == cli.EXIT_USAGE
    assert "known: work" in capsys.readouterr().err


def test_the_command_reports_a_missing_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    from steward.profile import PROFILE_ENV, get_profile

    monkeypatch.setenv(PROFILE_ENV, str(tmp_path / "none.toml"))
    get_profile.cache_clear()
    assert cli.main(["pim", "status"]) == cli.EXIT_USAGE
    assert "No profile at" in capsys.readouterr().err
    get_profile.cache_clear()
