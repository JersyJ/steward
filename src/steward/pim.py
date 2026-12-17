import argparse
import builtins
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import time
import uuid
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import quote

import httpx2

from steward.profile import MAX_PIM_HOURS, PimTenant, get_profile

GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_RESOURCE = "https://graph.microsoft.com"
ARM = "https://management.azure.com"
ARM_API = "2020-10-01"
SUBSCRIPTIONS_API = "2022-12-01"
PORTAL_GROUPS = (
    "https://portal.azure.com/{domain}/#view/Microsoft_Azure_PIMCommon/ActivationMenuBlade/~/aadgroup"
)

HTTP_TIMEOUT = 60.0
ATTEMPTS = 4
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_PAUSE = 2.0
READ_THREADS = 12
WAIT_FOR_MEMBERSHIP = 15 * 60.0
POLL_EVERY = 15.0
EDGE = r"$env:ProgramFiles (x86)\Microsoft\Edge\Application\msedge.exe"
AUDIT_ACTIVITY = "Add member to role completed"
EXIT_FAILED = 1
EXIT_USAGE = 2

Run = Callable[..., subprocess.CompletedProcess[str]]


class PimError(Exception):
    """A PIM command failed with an actionable message."""


@dataclass(frozen=True)
class Role:
    """An Azure role eligibility or assignment seen at one scope."""

    role: str
    role_id: str
    role_id_raw: str
    scope: str
    scope_id: str
    scope_type: str
    principal: str
    principal_id: str
    end: str | None
    schedule: str | None

    @classmethod
    def of(cls, instance: dict) -> Role:
        """Build a Role from an expanded ARM schedule instance."""
        props = instance["properties"]
        expanded = props["expandedProperties"]
        scope = expanded["scope"]
        definition = props["roleDefinitionId"].rsplit("/", 1)[1]
        return cls(
            role=expanded["roleDefinition"]["displayName"],
            role_id=f"{scope['id']}/providers/Microsoft.Authorization/roleDefinitions/{definition}",
            role_id_raw=props["roleDefinitionId"],
            scope=scope.get("displayName", scope["id"]),
            scope_id=scope["id"],
            scope_type=scope.get("type", "scope"),
            principal=expanded["principal"]["displayName"],
            principal_id=props["principalId"],
            end=props.get("endDateTime"),
            schedule=props.get("roleEligibilityScheduleId"),
        )

    @property
    def key(self) -> tuple[str, str]:
        """`(scope_id, role_id)` identifying one activation target."""
        return self.scope_id, self.role_id


def hours_of(duration: str | None) -> float | None:
    """Hours of a simple ISO duration (PT8H, PT90M, P1D), or None."""
    if not duration:
        return None
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", duration)
    if not match:
        return None
    days, hours, minutes = (int(part or 0) for part in match.groups())
    return 24 * days + hours + minutes / 60


def audit_expiry(events: Sequence[dict]) -> dict[str, str]:
    """Group id to the latest activation end time from PIM audit events."""
    ends: dict[str, str] = {}
    for event in events:
        if not event.get("activityDisplayName", "").startswith(AUDIT_ACTIVITY):
            continue
        details = {d["key"]: d["value"] for d in event.get("additionalDetails", [])}
        group_id, end = details.get("ResourceOriginId"), details.get("ExpirationTime")
        if group_id and end and end > ends.get(group_id, ""):
            ends[group_id] = end
    return ends


def pim_groups(tenant: PimTenant, names: set[str]) -> list[str]:
    """PIM groups visible to the user (direct or inferred from access-package group names)."""
    access = {n for n in names if _matches(tenant, n, tenant.access_suffix)}
    found = {n[: -len(tenant.access_suffix)] + tenant.pim_suffix for n in access}
    found |= {n for n in names if _matches(tenant, n, tenant.pim_suffix)}
    return sorted(found)


def _matches(tenant: PimTenant, name: str, suffix: str) -> bool:
    return bool(suffix) and name.startswith(tenant.prefix) and name.endswith(suffix)


def _local_time(iso: str) -> str:
    return dt.datetime.fromisoformat(iso[:19]).replace(tzinfo=dt.UTC).astimezone().strftime("%Y-%m-%d %H:%M")


def _parse_policy(rules: Sequence[dict]) -> tuple[str | None, str]:
    """Return `(max_duration, summary)` from a role policy's effective rules."""
    max_dur: str | None = None
    flags: list[str] = []
    approval = False
    for rule in rules:
        enabled = rule.get("enabledRules", [])
        match rule["id"]:
            case "Expiration_EndUser_Assignment":
                max_dur = rule.get("maximumDuration")
            case "Enablement_EndUser_Assignment":
                for key, label in (
                    ("Justification", "justification"),
                    ("MultiFactorAuthentication", "MFA"),
                    ("Ticketing", "ticket"),
                ):
                    if key in enabled:
                        flags.append(label)
            case "Approval_EndUser_Assignment":
                approval = bool(rule["setting"]["isApprovalRequired"])
    parts = [f"max {max_dur}", *flags, *(["approval"] if approval else [])]
    return max_dur, ", ".join(parts)


def open_browser(url: str) -> None:
    """Open URL in managed Edge on Windows (from WSL for Conditional Access), else local browser."""
    if shutil.which("powershell.exe"):
        safe = url.replace("'", "''")
        script = (
            f"$u='{safe}'; $e=\"{EDGE}\"; "
            "if (Test-Path $e) { Start-Process $e $u } else { Start-Process $u }"
        )
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], capture_output=True, check=False)
    else:
        webbrowser.open(url)


class Pim:
    """`steward pim`: status, list, and activate over the profile's Entra PIM tenants."""

    def __init__(
        self,
        tenants: Mapping[str, PimTenant],
        client: httpx2.Client,
        *,
        run: Run = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        open_url: Callable[[str], None] = open_browser,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind to profile tenants and an HTTP client."""
        self.tenants = tenants
        self.client = client
        self._run = run
        self._sleep = sleep
        self.open_url = open_url
        self.clock = clock
        self._tokens: dict[tuple[str, str], str] = {}
        self._checked: set[str] = set()

    def _tenant(self, name: str) -> PimTenant:
        try:
            return self.tenants[name]
        except KeyError:
            raise PimError(f"No tenant {name!r} in the profile; known: {', '.join(self.tenants)}.") from None

    def _account(self, name: str) -> str:
        done = self._run(
            [
                "az",
                "account",
                "show",
                "--subscription",
                self._tenant(name).subscription,
                "--query",
                "user.name",
                "-o",
                "tsv",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip() if done.returncode == 0 else ""

    def _login(self, name: str, claims: str | None = None) -> None:
        tenant = self._tenant(name)
        print(
            f"Login needed: sign in as {tenant.account} (tenant {tenant.domain}). az opens the browser now.",
            file=sys.stderr,
            flush=True,
        )
        argv = ["az", "login", "--tenant", tenant.domain, "--only-show-errors", "-o", "none"]
        if claims:
            argv += ["--claims-challenge", claims]
        if self._run(argv, check=False).returncode != 0:
            raise PimError(f"az login failed for tenant {tenant.domain}.")
        self._tokens.clear()
        self._checked.discard(name)

    def _token(self, name: str, resource: str = GRAPH_RESOURCE, *, login: bool = True) -> str:
        """Bearer token selected by subscription (never --tenant), verifying expected account."""
        key = (name, resource)
        if key in self._tokens:
            return self._tokens[key]
        tenant = self._tenant(name)
        argv = [
            "az",
            "account",
            "get-access-token",
            "--subscription",
            tenant.subscription,
            "--resource",
            resource,
            "-o",
            "json",
        ]
        done = self._run(argv, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            reason = done.stderr.strip()[:300]
            if not login:
                raise PimError(f"az has no valid token for tenant {name}: {reason}")
            print(f"az has no valid token for tenant {name}: {reason}", file=sys.stderr)
            self._login(name)
            done = self._run(argv, capture_output=True, text=True, check=False)
            if done.returncode != 0:
                raise PimError(
                    f"az could not get a token for tenant {name} after login: {done.stderr.strip()[:300]}"
                )
        if name not in self._checked:
            user = self._account(name)
            if user.lower() != tenant.account.lower():
                raise PimError(
                    f"az uses {user or 'no account'} for tenant {tenant.domain}, expected {tenant.account}. "
                    f"Run `az login --tenant {tenant.domain}` and pick {tenant.account}."
                )
            self._checked.add(name)
        token = json.loads(done.stdout)["accessToken"]
        self._tokens[key] = token
        return token

    def _graph(self, path: str, token: str, extra: Mapping[str, str] | None = None) -> dict:
        url = path if path.startswith("http") else GRAPH + path
        response = self.client.get(url, headers={"Authorization": f"Bearer {token}", **(extra or {})})
        if not response.is_success:
            raise PimError(f"GET {path[:80]} failed ({response.status_code}): {response.text[:300]}")
        return response.json()

    def _arm_all(self, path: str, token: str) -> tuple[builtins.list[dict], str | None]:
        url: str | None = path if path.startswith("http") else ARM + path
        values: list[dict] = []
        while url:
            page, error = self._arm_page(url, token)
            if page is None:
                return values, error
            values += page.get("value", [])
            url = page.get("nextLink")
        return values, None

    def _arm_page(self, url: str, token: str) -> tuple[dict | None, str | None]:
        error = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(RETRY_PAUSE * attempt)
            try:
                response = self.client.get(url, headers={"Authorization": f"Bearer {token}"})
            except httpx2.TransportError as exc:
                error = str(exc)
                continue
            if response.is_success:
                return response.json(), None
            error = f"{response.status_code} {response.text[:200]}"
            if response.status_code not in RETRY_STATUSES:
                break
        return None, error

    def _my_groups(self, token: str) -> tuple[str, str, dict[str, str]]:
        me = self._graph("/me?$select=id,userPrincipalName", token)
        groups: dict[str, str] = {}
        url: str | None = "/me/transitiveMemberOf/microsoft.graph.group?$select=id,displayName&$top=999"
        while url:
            page = self._graph(url, token, {"ConsistencyLevel": "eventual"})
            groups |= {g["id"]: g["displayName"] for g in page.get("value", [])}
            url = page.get("@odata.nextLink")
        return me["id"], me["userPrincipalName"], groups

    def _find_group(self, token: str, name: str) -> str | None:
        wanted = quote("displayName eq '{}'".format(name.replace("'", "''")))
        values = self._graph(f"/groups?$select=id,displayName&$filter={wanted}", token).get("value", [])
        return values[0]["id"] if values else None

    def _read_audit(self, token: str, user_id: str) -> dict[str, str]:
        wanted = (
            "loggedByService eq 'PIM' and category eq 'GroupManagement' "
            f"and initiatedBy/user/id eq '{user_id}'"
        )
        try:
            page = self._graph(f"/auditLogs/directoryAudits?$top=100&$filter={quote(wanted)}", token)
        except PimError:
            return {}
        return audit_expiry(page.get("value", []))

    def _collect_roles(
        self, token: str
    ) -> tuple[builtins.list[Role], builtins.list[Role], builtins.list[Role]]:
        subs, error = self._arm_all(f"/subscriptions?api-version={SUBSCRIPTIONS_API}", token)
        if error:
            raise PimError(f"Could not list subscriptions: {error}")
        ids = [s["subscriptionId"] for s in subs if s.get("state") == "Enabled"]

        def fetch(sub_id: str) -> tuple[list[dict], list[dict]]:
            out = []
            base = f"/subscriptions/{sub_id}/providers/Microsoft.Authorization"
            for kind in ("roleEligibilityScheduleInstances", "roleAssignmentScheduleInstances"):
                vals, err = self._arm_all(f"{base}/{kind}?api-version={ARM_API}&$filter=asTarget()", token)
                if err:
                    print(
                        f"warning: {kind} of subscription {sub_id} not read ({err}); list may be incomplete",
                        file=sys.stderr,
                    )
                out.append(vals)
            return out[0], out[1]

        with ThreadPoolExecutor(max_workers=READ_THREADS) as pool:
            results = list(pool.map(fetch, ids))
        eligible: dict[tuple[str, str, str], Role] = {}
        activated: dict[tuple[str, str, str], Role] = {}
        permanent: dict[tuple[str, str, str], Role] = {}
        for eligibilities, assignments in results:
            for inst in eligibilities:
                r = Role.of(inst)
                eligible[(*r.key, r.principal_id)] = r
            for inst in assignments:
                r = Role.of(inst)
                bucket = activated if inst["properties"].get("assignmentType") == "Activated" else permanent
                bucket[(*r.key, r.principal_id)] = r

        def order(roles: dict[tuple[str, str, str], Role]) -> list[Role]:
            return sorted(roles.values(), key=lambda r: (r.scope_type, r.scope, r.role, r.principal))

        return order(eligible), order(activated), order(permanent)

    def _read_policy(self, token: str, role: Role) -> tuple[str | None, str]:
        for role_id in (role.role_id, role.role_id_raw):
            wanted = quote(f"roleDefinitionId eq '{role_id}'")
            path = (
                f"{role.scope_id}/providers/Microsoft.Authorization/roleManagementPolicyAssignments"
                f"?api-version={ARM_API}&$filter={wanted}"
            )
            values, error = self._arm_all(path, token)
            if values and not error:
                return _parse_policy(values[0]["properties"]["effectiveRules"])
        return None, "limits unreadable"

    def status(self, names: Sequence[str]) -> None:
        """Print az account per tenant and active PIM groups."""
        for name in names:
            tenant = self._tenant(name)
            current = self._account(name)
            if not current:
                print(
                    f"{name:<16} not logged in; expected {tenant.account} (az login --tenant {tenant.domain})"
                )
                continue
            match = current.lower() == tenant.account.lower()
            extra = ""
            if match and tenant.kind == "groups":
                try:
                    _, _, groups = self._my_groups(self._token(name, login=False))
                    active = sorted(g for g in groups.values() if _matches(tenant, g, tenant.pim_suffix))
                    extra = "; active PIM groups: " + (", ".join(active) or "none")
                except PimError, httpx2.HTTPError, ValueError, KeyError:
                    extra = "; (could not read PIM groups)"
            note = "ok" if match else f"MISMATCH, expected {tenant.account}"
            print(f"{name:<16} {current} [{note}]{extra}")
        if any(self._tenant(name).kind == "resources" for name in names):
            print("Active Azure roles of the resources tenants: steward pim list --tenant <name>")

    def list(self, names: Sequence[str]) -> None:
        """Print access-package & PIM groups or Azure roles per tenant."""
        for name in names:
            tenant = self._tenant(name)
            if tenant.kind == "resources":
                self._list_roles(name)
            else:
                self._list_groups(name, tenant)

    def _list_groups(self, name: str, tenant: PimTenant) -> None:
        token = self._token(name)
        uid, upn, groups = self._my_groups(token)
        ends = self._read_audit(token, uid) if tenant.audit else {}
        names = set(groups.values())
        by_name = {g: gid for gid, g in groups.items()}
        print(f"== {name} ({upn})\nAccess package groups (*{tenant.access_suffix}):")
        access = sorted(g for g in names if _matches(tenant, g, tenant.access_suffix))
        for g in access or ["(none)"]:
            print(f"  {g}")
        print("PIM groups:")
        rows = []
        for g in pim_groups(tenant, names):
            gid = by_name.get(g) or self._find_group(token, g)
            if gid in groups:
                end = ends.get(gid or "")
                state = f"ACTIVE until {_local_time(end)}" if end else "ACTIVE (end time unknown)"
            elif gid:
                state = "eligible through the access package group (inferred from naming), not active"
            else:
                state = "no such PIM group (role not managed by PIM)"
            rows.append(f"  {g:<60} {state}")
        print("\n".join(rows) or "  (none)", "\n", sep="")

    def _list_roles(self, name: str) -> None:
        token = self._token(name, ARM)
        eligible, activated, permanent = self._collect_roles(token)
        me = self._graph("/me?$select=userPrincipalName", self._token(name))
        print(f"== {name} ({me['userPrincipalName']}, PIM for Azure resources)")
        keys = sorted({r.key for r in eligible})
        first = {r.key: r for r in eligible}
        with ThreadPoolExecutor(max_workers=READ_THREADS) as pool:
            limits = dict(
                zip(keys, pool.map(lambda k: self._read_policy(token, first[k])[1], keys), strict=True)
            )
        live = {r.key: r for r in activated}
        print(f"Eligible (activate with: steward pim activate <role> --tenant {name} --scope <scope> ...):")
        for r in eligible:
            hit = live.get(r.key)
            state = (f"ACTIVE until {_local_time(hit.end)}" if hit.end else "ACTIVE") if hit else "not active"
            until = f"eligible until {_local_time(r.end)}" if r.end else "no end date"
            print(
                f"  {r.role:<36} {r.scope_type:<14} {r.scope:<34} via {r.principal}; {until}; "
                f"{limits[r.key]}; {state}"
            )
        if not eligible:
            print("  (none)")
        print("Active through activation:")
        for r in activated:
            end = _local_time(r.end) if r.end else "no end"
            print(f"  {r.role:<36} {r.scope_type:<14} {r.scope:<34} until {end}")
        if not activated:
            print("  (none)")
        print(f"Permanent assignments: {len(permanent)} (not shown)\n")

    def activate(
        self,
        name: str,
        tenant_name: str,
        hours: int,
        reason: str,
        scope: str | None = None,
        *,
        yes: bool = False,
    ) -> None:
        """Dry-run activation; with `yes`, send ARM SelfActivate or open portal and wait."""
        if not reason.strip():
            raise PimError("--reason is required (the policy asks for a justification)")
        tenant = self._tenant(tenant_name)
        if tenant.kind == "resources":
            self._activate_role(name, tenant_name, hours, reason, scope, yes=yes)
        else:
            self._activate_group(name, tenant_name, tenant, hours, reason, yes=yes)

    def _activate_group(
        self, name: str, tenant_name: str, tenant: PimTenant, hours: int, reason: str, *, yes: bool
    ) -> None:
        if not _matches(tenant, name, tenant.pim_suffix):
            raise PimError(f"The group name must look like {tenant.prefix}<name>{tenant.pim_suffix}.")
        if not 0 < hours <= MAX_PIM_HOURS:
            raise PimError(f"--hours must be between 1 and {MAX_PIM_HOURS}.")
        token = self._token(tenant_name)
        _, upn, groups = self._my_groups(token)
        gid = self._find_group(token, name)
        if not gid:
            raise PimError(f"Group {name} not found in tenant {tenant_name}.")
        if gid in groups:
            print(f"{name} is already active for {upn}; nothing to do.")
            return
        access = name[: -len(tenant.pim_suffix)] + tenant.access_suffix
        if tenant.access_suffix and access not in groups.values():
            print(f"warning: you are not in {access}, so you may not be eligible")
        url = PORTAL_GROUPS.format(domain=tenant.domain)
        verdict = "OPENING THE PORTAL" if yes else "DRY RUN"
        print(f"{verdict}: activate {name} as {upn} (tenant {tenant.domain}), {hours} h, reason: {reason}")
        print(f"Activate in the managed browser portal:\n{url}")
        if not yes:
            print("Add --yes to open the portal and wait for the activation.")
            return
        self.open_url(url)
        minutes = int(WAIT_FOR_MEMBERSHIP // 60)
        print(
            f"Waiting up to {minutes} minutes until {name} shows up for {upn} (Ctrl-C to stop)...",
            flush=True,
        )
        deadline = self.clock() + WAIT_FOR_MEMBERSHIP
        while self.clock() < deadline:
            self._sleep(POLL_EVERY)
            try:
                response = self.client.post(
                    f"{GRAPH}/me/checkMemberGroups",
                    json={"groupIds": [gid]},
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx2.TransportError:
                continue
            if not response.is_success:
                raise PimError(f"Membership check failed ({response.status_code}): {response.text[:300]}")
            if gid in response.json().get("value", []):
                print(f"ACTIVE: {name} for {upn}.")
                return
        raise PimError(f"{name} is not active after {minutes} minutes.")

    def _activate_role(
        self, name: str, tenant_name: str, hours: int, reason: str, scope: str | None, *, yes: bool
    ) -> None:
        if not scope:
            raise PimError(f"--scope is required for tenant {tenant_name}.")
        if hours <= 0:
            raise PimError("--hours must be greater than 0.")
        token = self._token(tenant_name, ARM)
        eligible, activated, _ = self._collect_roles(token)
        wanted = scope.lower()
        matches = [
            r
            for r in eligible
            if r.role.lower() == name.lower() and wanted in (r.scope.lower(), r.scope_id.lower())
        ]
        if not matches:
            raise PimError(
                f"No eligibility for role {name!r} at scope {scope!r} in tenant {tenant_name}; "
                f"run `steward pim list --tenant {tenant_name}`."
            )
        scopes = sorted({r.scope_id for r in matches})
        if len(scopes) > 1:
            raise PimError(f"The scope name {scope!r} is ambiguous; use one of: {', '.join(scopes)}")
        role = matches[0]
        if any(a.key == role.key for a in activated):
            print("note: this role is already active at that scope; a new request may be refused")
        max_dur, limits_desc = self._read_policy(token, role)
        print(f"limits: {limits_desc}")
        most = hours_of(max_dur) or MAX_PIM_HOURS
        if hours > most:
            raise PimError(f"--hours {hours} is above the policy maximum of {most:g} hours.")
        me = self._graph("/me?$select=id,userPrincipalName", self._token(tenant_name))
        body = {
            "properties": {
                "principalId": me["id"],
                "roleDefinitionId": role.role_id,
                "requestType": "SelfActivate",
                "linkedRoleEligibilityScheduleId": role.schedule,
                "justification": reason,
                "scheduleInfo": {
                    "startDateTime": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "expiration": {"type": "AfterDuration", "duration": f"PT{hours}H"},
                },
            }
        }
        url = (
            f"{ARM}{role.scope_id}/providers/Microsoft.Authorization/roleAssignmentScheduleRequests/"
            f"{uuid.uuid4()}?api-version={ARM_API}"
        )
        verdict = "SEND" if yes else "DRY RUN, nothing sent"
        print(
            f"{verdict} as {me['userPrincipalName']} in tenant {tenant_name}: "
            f"{role.role} at {role.scope_type} {role.scope}\nPUT {url}\n{json.dumps(body, indent=2)}"
        )
        if not yes:
            print("Add --yes to send it.")
            return
        out = self._put(url, body, tenant_name)
        print(f"status: {out['properties'].get('status')}, request id: {out.get('name')}")

    def _put(self, url: str, body: dict, tenant_name: str) -> dict:
        for attempt in (1, 2):
            token = self._token(tenant_name, ARM)
            response = self.client.put(url, json=body, headers={"Authorization": f"Bearer {token}"})
            if response.is_success:
                return response.json()
            header = response.headers.get("WWW-Authenticate", "")
            claims = re.search(r'claims="([^"]+)"', header)
            if attempt == 1 and claims:
                print("The tenant asks for a new sign-in (claims challenge).", file=sys.stderr)
                self._login(tenant_name, claims.group(1))
                continue
            tenant = self._tenant(tenant_name)
            hint = (
                f"\nThis role needs a fresh MFA sign-in: run `az login --tenant {tenant.domain}` as "
                f"{tenant.account}, then retry."
                if re.search(r"acrs|multifactor|mfa", response.text, re.IGNORECASE)
                else ""
            )
            challenge = f"\nWWW-Authenticate: {header}" if header else ""
            raise PimError(
                f"Activation failed ({response.status_code}): {response.text[:600]}{challenge}{hint}"
            )
        raise PimError("Activation failed after a new sign-in.")


def pim_session(client: httpx2.Client) -> Pim:
    """Create a Pim session over the active profile's tenants."""
    return Pim(get_profile().pim.tenants, client)


def add_command(commands: argparse._SubParsersAction) -> None:
    """Register `steward pim`."""
    pim = commands.add_parser("pim", help="List and activate Microsoft Entra PIM roles.")
    actions = pim.add_subparsers(dest="pim_command", required=True)
    for action, text in (
        ("status", "Which account az serves per tenant, and active PIM groups."),
        ("list", "Access package and PIM groups, or eligible and active Azure roles."),
    ):
        parser = actions.add_parser(action, help=text)
        parser.add_argument("--tenant", help="Tenant name from profile. Default: all.")
    activate = actions.add_parser("activate", help="Activate a PIM group or Azure role.")
    activate.add_argument("name")
    activate.add_argument("--tenant", required=True)
    activate.add_argument("--scope")
    activate.add_argument("--hours", type=int, required=True)
    activate.add_argument("--reason", required=True)
    activate.add_argument("--yes", action="store_true")
    pim.set_defaults(handler=_pim)


def _pim(args: argparse.Namespace) -> int:
    tenants = get_profile().pim.tenants
    if not tenants:
        print("The profile has no PIM tenants ([pim.tenants.<name>]).", file=sys.stderr)
        return EXIT_USAGE
    if args.tenant and args.tenant not in tenants:
        print(f"No tenant {args.tenant!r} in the profile; known: {', '.join(tenants)}.", file=sys.stderr)
        return EXIT_USAGE
    names = [args.tenant] if args.tenant else list(tenants)
    with httpx2.Client(timeout=HTTP_TIMEOUT) as client:
        pim = pim_session(client)
        try:
            if args.pim_command == "status":
                pim.status(names)
            elif args.pim_command == "list":
                pim.list(names)
            else:
                pim.activate(args.name, args.tenant, args.hours, args.reason, args.scope, yes=args.yes)
        except PimError as error:
            print(f"error: {error}", file=sys.stderr)
            return EXIT_FAILED
    return 0
