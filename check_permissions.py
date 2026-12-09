#!/usr/bin/env python3
"""Check that an Octopus API key can read everything the exporter and dashboards need.

It calls each Octopus endpoint the exporter uses, with the same key and URL,
and reports which calls Octopus refused, which metrics and dashboard panels go
empty as a result, and which permission to grant. It also lists the spaces the
key's user belongs to, so you can see spaces the exporter would miss.

Every call is a read (GET). The key is never printed.

    OCTOPUS_URL=https://octopus.example.com OCTOPUS_API_KEY=API-XXXX python3 check_permissions.py

With the Docker stack, it runs inside the exporter image with the settings in .env:

    docker compose run --rm --build --entrypoint python3 octopus-exporter /app/check_permissions.py

It reads OCTOPUS_URL, OCTOPUS_API_KEY (or OCTOPUS_API_KEY_FILE), SPACE_FILTER,
VERIFY_TLS, REQUESTS_CA_BUNDLE and REQUEST_TIMEOUT_SECONDS, like the exporter.
It needs only the Python standard library (3.10 or later).

Exit codes: 0 when everything the dashboards need is readable, 1 when something
is refused or failed, 2 when the URL or key is unusable.
"""

import argparse
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlparse

# Where to grant a permission. Space permissions are granted by adding the user
# (or a team it is in) to a team scoped to that space, with a role that holds it.
SYSTEM = "system"
SPACE = "space"

# One entry per endpoint the exporter calls. "needed_for" names the metrics and
# the dashboards that go empty when the call is refused. "permission" is the
# Octopus permission that normally allows it; Octopus's own 403 message is shown
# too, and that names the exact permission it wanted.
SYSTEM_CHECKS = [
    {
        "name": "Server tasks", "path": "/api/tasks", "params": {"take": 0},
        "permission": "TaskView", "level": SPACE,
        "needed_for": "queue, executing and completed task metrics (Overview, Task cap, Value metrics)",
        "critical": True,
    },
    {
        "name": "License usage", "path": "/api/licenses/licenses-current-usage",
        "permission": "a system-level role (see below)", "level": SYSTEM,
        "needed_for": "octopus_license_* usage and limits (License dashboard)",
    },
    {
        "name": "License status", "path": "/api/licenses/licenses-current-status",
        "permission": "a system-level role (see below)", "level": SYSTEM,
        "needed_for": "octopus_license_compliant and days to expiry (License dashboard)",
    },
    {
        "name": "Server nodes", "path": "/api/octopusservernodes/summary",
        "permission": "a system-level role (see below)", "level": SYSTEM,
        "needed_for": "octopus_node_* task cap and node health (Task cap dashboard)",
    },
    {
        "name": "Deployment freezes", "path": "/api/deploymentfreezes", "params": {"includeComplete": "false", "skip": 0, "take": 1},
        "permission": "a system-level role (see below)", "level": SYSTEM,
        "needed_for": "octopus_deployment_freezes (Overview dashboard)",
    },
]

SPACE_CHECKS = [
    {"name": "Projects", "path": "projects/all", "permission": "ProjectView", "critical": True,
     "needed_for": "project names and counts; without it the space's inventory poll fails"},
    {"name": "Environments", "path": "environments/all", "permission": "EnvironmentView", "critical": True,
     "needed_for": "environment names and counts; without it the space's inventory poll fails"},
    {"name": "Tenants", "path": "tenants/all", "permission": "TenantView", "critical": True,
     "needed_for": "tenant counts and status (Tenants dashboard); without it the inventory poll fails"},
    {"name": "Releases", "path": "releases", "params": {"take": 0}, "permission": "ReleaseView", "critical": True,
     "needed_for": "release counts and lead time (Value metrics)"},
    {"name": "Runbooks", "path": "runbooks", "params": {"take": 0}, "permission": "RunbookView", "critical": True,
     "needed_for": "runbook counts (Overview)"},
    {"name": "Deployments", "path": "deployments", "params": {"take": 1}, "permission": "DeploymentView",
     "critical": True, "needed_for": "deployment counts, frequency, failure rate, recovery (Value metrics)"},
    {"name": "Runbook runs", "path": "runbookRuns", "params": {"take": 1}, "permission": "RunbookRunView",
     "needed_for": "runbook run metrics by project and environment (Overview)"},
    {"name": "Teams", "path": "teams/all", "permission": "TeamView",
     "needed_for": "octopus_team_members (Overview); the exporter skips it if refused"},
    {"name": "Deployment targets", "path": "machines/all", "permission": "MachineView", "critical": True,
     "needed_for": "target health, roles and agent versions (Infrastructure)"},
    {"name": "Worker pools", "path": "workerpools/all", "permission": "WorkerView", "critical": True,
     "needed_for": "worker counts by pool (Infrastructure)"},
    {"name": "Workers", "path": "workers/all", "permission": "WorkerView", "critical": True,
     "needed_for": "worker health and agent versions (Infrastructure)"},
    {"name": "Dashboard", "path": "dashboard", "permission": "ProjectView, DeploymentView", "critical": True,
     "needed_for": "current release, last deployment and tenant status (Overview, Tenants)"},
    {"name": "Audit events", "path": "events", "params": {"take": 0}, "permission": "EventView",
     "needed_for": "octopus_compliance_policy_blocks (Value metrics)"},
    {"name": "Interruptions", "path": "interruptions", "params": {"pendingOnly": "true", "take": 1},
     "permission": "InterruptionView",
     "needed_for": "manual interventions and guided failures (Interventions)"},
]

# Shown for refused system-level calls. The exporter only ever needs read-only
# access, so the advice never goes beyond a view role.
SYSTEM_ROLE_ADVICE = (
    "license, node and freeze data is instance-wide, so a role granted in a space can't unlock it. "
    "Add the service account to a team that's accessible in all spaces, with the built-in Read Only "
    "role. Read Only is confirmed to read license data. If it still can't read node or freeze data, "
    "leave those metrics out: their panels stay empty and the exporter logs a warning, but everything "
    "else keeps working."
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects, so the API key header is never resent to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, url, key, timeout, verify, cafile):
        self.url = url.rstrip("/")
        self.key = key
        self.timeout = timeout
        if not verify:
            context = ssl._create_unverified_context()  # nosec B323
        else:
            context = ssl.create_default_context(cafile=cafile or None)
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), NoRedirect)

    def get(self, path, params=None):
        """Return (status, body). status is the HTTP code, or 0 when the request didn't complete."""
        url = f"{self.url}{path}" + (f"?{urlencode(params)}" if params else "")
        request = urllib.request.Request(url, headers={"X-Octopus-ApiKey": self.key, "Accept": "application/json"})
        try:
            with self.opener.open(request, timeout=self.timeout) as resp:  # nosec B310
                return resp.status, parse(resp.read())
        except urllib.error.HTTPError as err:
            body = parse(err.read())
            if 300 <= err.code < 400:
                body = {"ErrorMessage": f"redirect to {err.headers.get('Location')}: set OCTOPUS_URL to the final address"}
            return err.code, body
        except (urllib.error.URLError, OSError) as err:
            return 0, {"ErrorMessage": str(getattr(err, "reason", err))}


def parse(raw):
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {"ErrorMessage": raw[:200].decode("utf-8", "replace")}


def items(body):
    return body if isinstance(body, list) else body.get("Items", []) if isinstance(body, dict) else []


def message(body):
    if not isinstance(body, dict):
        return ""
    text = body.get("ErrorMessage") or ""
    errors = body.get("Errors") or []
    return " ".join([text, *[str(e) for e in errors if e not in text]]).strip()


def missing_permission(text):
    match = re.search(r"[Mm]issing [Pp]ermissions?:?\s*['\"]?([A-Za-z, ]+)", text)
    return match.group(1).strip(" ,") if match else ""


class Report:
    def __init__(self):
        self.problems = []
        self.warnings = []

    def row(self, status, name, detail=""):
        mark = {"ok": "OK  ", "refused": "NO  ", "error": "ERR ", "warn": "WARN", "skip": "--  "}[status]
        print(f"  [{mark}] {name}" + (f": {detail}" if detail else ""))


def run_check(client, report, check, path, scope_label, params=None):
    status, body = client.get(path, params if params is not None else check.get("params"))
    label = f"{check['name']}" + (f" ({scope_label})" if scope_label else "")
    if status == 200:
        total = body.get("TotalResults") if isinstance(body, dict) else None
        detail = f"{total} visible" if total is not None else (f"{len(body)} visible" if isinstance(body, list) else "")
        report.row("ok", label, detail)
        return body
    text = message(body)
    if status in (401, 403):
        report.row("refused", label, f"HTTP {status}")
        report.problems.append({
            "what": label, "status": status, "server_says": text,
            "permission": check["permission"] if check.get("level", SPACE) == SPACE else missing_permission(text),
            "level": check.get("level", SPACE), "space": scope_label,
            "needed_for": check["needed_for"], "critical": check.get("critical", False),
        })
    elif status == 404:
        report.row("skip", label, "not on this Octopus version (HTTP 404)")
        report.warnings.append(f"{label}: this Octopus version has no such endpoint, so "
                               f"{check['needed_for']} stays empty. That's expected on older versions.")
    else:
        report.row("error", label, f"HTTP {status or 'no response'} {text}".strip())
        report.problems.append({
            "what": label, "status": status, "server_says": text, "permission": "", "level": "",
            "space": scope_label, "needed_for": check["needed_for"], "critical": check.get("critical", False),
        })
    return None


def show_user_permissions(client, user_id, spaces_by_id):
    """Print the user's teams and any project/environment/tenant restrictions, which cause partial data."""
    status, body = client.get(f"/api/users/{quote(user_id)}/permissions")
    if status != 200 or not isinstance(body, dict):
        print(f"  Couldn't read the user's permissions (HTTP {status}); the checks above still apply.")
        return
    system = sorted(body.get("SystemPermissions") or [])
    print("  These are the user's permissions. An API key created as read-only can only view, whatever the "
          "user holds, so a key for the exporter should always be created that way.")
    print(f"  System permissions: {', '.join(system) if system else 'none'}")
    teams = body.get("Teams") or []
    if teams:
        print(f"  Teams: {', '.join(sorted({t.get('Name', t.get('Id', '?')) for t in teams}))}")
    restricted = {}
    for perm, grants in (body.get("SpacePermissions") or {}).items():
        for grant in grants or []:
            limits = [kind for kind, key in (("projects", "RestrictedToProjectIds"),
                                             ("environments", "RestrictedToEnvironmentIds"),
                                             ("tenants", "RestrictedToTenantIds"),
                                             ("project groups", "RestrictedToProjectGroupIds"))
                      if grant.get(key)]
            if limits:
                space = spaces_by_id.get(grant.get("SpaceId"), grant.get("SpaceId") or "?")
                restricted.setdefault((space, ", ".join(limits)), set()).add(perm)
    if restricted:
        print("  Restricted grants (Octopus answers these calls, but leaves out what's outside the scope):")
        for (space, limits), perms in sorted(restricted.items()):
            print(f"    - {space}: {', '.join(sorted(perms))} limited to some {limits}")
    return bool(restricted)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default=os.environ.get("OCTOPUS_URL", ""), help="defaults to OCTOPUS_URL")
    parser.add_argument("--all-spaces", action="store_true", help="ignore SPACE_FILTER and check every space")
    args = parser.parse_args()

    key = os.environ.get("OCTOPUS_API_KEY", "")
    key_file = os.environ.get("OCTOPUS_API_KEY_FILE")
    if key_file:
        with open(key_file, encoding="utf-8") as fh:
            key = fh.read().strip()
    url = urlparse(args.url)
    if url.scheme not in ("http", "https") or not url.hostname or not key:
        print("Set OCTOPUS_URL (http:// or https://) and OCTOPUS_API_KEY or OCTOPUS_API_KEY_FILE.", file=sys.stderr)
        return 2
    verify = os.environ.get("VERIFY_TLS", "true").lower() not in ("false", "0", "no")
    client = Client(args.url, key, int(os.environ.get("REQUEST_TIMEOUT_SECONDS", "30")), verify,
                    os.environ.get("REQUESTS_CA_BUNDLE", ""))
    space_filter = re.compile(".*" if args.all_spaces else os.environ.get("SPACE_FILTER", ".*"))
    report = Report()

    print(f"Checking {args.url.rstrip('/')}\n")
    print("Connection and key")
    status, info = client.get("/api")
    if status in (401, 403):
        report.row("refused", "API key", f"HTTP {status}: {message(info)}")
        print("\nThe key was rejected. Check it hasn't expired or been revoked, and that its user is active.")
        return 2
    if status != 200:
        print(f"  Can't reach the Octopus API (HTTP {status or 'no response'}): {message(info)}")
        return 2
    report.row("ok", "Octopus Server", f"version {info.get('Version', 'unknown')}")
    status, me = client.get("/api/users/me")
    if status in (401, 403):
        report.row("refused", "API key", f"HTTP {status}: {message(me)}")
        print("\nThe key was rejected. Check it hasn't expired or been revoked, and that its user is active.")
        return 2
    if status != 200:
        report.row("error", "Current user", f"HTTP {status}: {message(me)}")
        return 2
    user_id = me.get("Id", "")
    report.row("ok", "API key", f"belongs to {me.get('Username', '?')} ({'service account' if me.get('IsService') else 'user account'})")
    if not me.get("IsActive", True):
        report.row("warn", "User", "the user is inactive, so Octopus refuses its keys")
        report.problems.append({"what": "User inactive", "status": 0, "server_says": "", "permission": "",
                                "level": "", "space": "", "needed_for": "everything", "critical": True})

    # The exporter lists spaces with /api/spaces/all. Compare that with the spaces
    # the user is a member of, which is what a space-scoped user sees in the UI.
    print("\nSpaces")
    status_all, all_body = client.get("/api/spaces/all")
    status_mine, mine_body = client.get(f"/api/users/{quote(user_id)}/spaces")
    listed = {s["Id"]: s.get("Name", s["Id"]) for s in items(all_body)} if status_all == 200 else {}
    member = {s["Id"]: s.get("Name", s["Id"]) for s in items(mine_body)} if status_mine == 200 else {}
    if status_all == 200:
        report.row("ok", "List spaces (/api/spaces/all)", f"{len(listed)} visible")
    else:
        report.row("refused" if status_all in (401, 403) else "error", "List spaces (/api/spaces/all)",
                   f"HTTP {status_all}: {message(all_body)}")
    if status_mine == 200:
        report.row("ok", "Spaces the user is a member of", f"{len(member)}: {', '.join(sorted(member.values())) or 'none'}")
    hidden = {i: n for i, n in member.items() if i not in listed}
    if hidden or status_all != 200:
        report.problems.append({
            "what": "Spaces missing from /api/spaces/all", "status": status_all,
            "server_says": message(all_body) if status_all != 200 else "",
            "permission": "SpaceView", "level": SYSTEM, "space": "",
            "needed_for": (f"every metric for {', '.join(sorted(hidden.values()))}" if hidden
                           else "every per-space metric"),
            "critical": True,
        })
    spaces = {**listed, **member}
    if not spaces:
        report.row("warn", "Spaces", "the key can't see any space, so there's nothing to collect")
    skipped = sorted(n for n in spaces.values() if not space_filter.fullmatch(n))
    spaces = {i: n for i, n in spaces.items() if space_filter.fullmatch(n)}
    if skipped:
        print(f"  SPACE_FILTER leaves out: {', '.join(skipped)} (use --all-spaces to check them too)")

    print("\nInstance-wide data")
    for check in SYSTEM_CHECKS:
        run_check(client, report, check, check["path"], "", check.get("params"))

    for space_id, space in sorted(spaces.items(), key=lambda kv: kv[1]):
        print(f"\nSpace: {space}")
        projects = None
        for check in SPACE_CHECKS:
            body = run_check(client, report, check, f"/api/{quote(space_id)}/{check['path']}", space)
            if check["path"] == "projects/all":
                projects = items(body) if body is not None else None
        if projects:
            run_check(client, report, {
                "name": "Release progression", "permission": "ProjectView, ReleaseView",
                "needed_for": "releases blocked by defects (Value metrics)",
            }, f"/api/{quote(space_id)}/projects/{quote(projects[0]['Id'])}/progression", space)

    print("\nUser's permissions")
    restricted = show_user_permissions(client, user_id, {**listed, **member})

    print()
    if not report.problems:
        print("Result: the key can read everything the exporter and dashboards use.")
        if restricted:
            print("Some grants are restricted, so counts for those spaces cover only what's in scope.")
        for warning in report.warnings:
            print(f"  Note: {warning}")
        return 0

    print(f"Result: {len(report.problems)} problem(s) will leave dashboards empty or incomplete.\n")
    for n, p in enumerate(sorted(report.problems, key=lambda p: not p["critical"]), 1):
        print(f"{n}. {p['what']}" + (" [inventory poll fails]" if p["critical"] and p["level"] == SPACE else ""))
        print(f"   Affects: {p['needed_for']}")
        if p["server_says"]:
            print(f"   Octopus says: {p['server_says']}")
        if p["what"] == "Spaces missing from /api/spaces/all":
            print("   Fix: the exporter lists spaces with /api/spaces/all, which needs the system permission "
                  "SpaceView, and system permissions only apply on a team that's accessible in all spaces. Add the "
                  "service account to such a team with a read-only role, such as the built-in Read Only role "
                  "(it holds SpaceView, TaskView and EventView). Until then, the exporter skips these spaces and "
                  "logs a warning naming them.")
        elif p["level"] == SYSTEM:
            print("   Fix: " + (f"grant {p['permission']} at system level (a team not scoped to a space). "
                                 if p["permission"] else "") + "See 'Instance-wide data' below.")
        elif p["permission"]:
            print(f"   Fix: grant {p['permission']} in {p['space'] or 'each space'}. The built-in Space Viewer role "
                  "is read-only and holds every view permission the exporter needs in a space: give it to a team "
                  f"the service account is in, scoped to {p['space'] or 'the space'} or accessible in all spaces.")
        elif p["status"] in (0, 500, 502, 503, 504):
            print("   Fix: the call didn't complete. Check the server's health and REQUEST_TIMEOUT_SECONDS, then run again.")
        print()
    if any(p["level"] == SYSTEM and p["what"] != "Spaces missing from /api/spaces/all" for p in report.problems):
        print(f"Instance-wide data: {SYSTEM_ROLE_ADVICE}\n")
    for warning in report.warnings:
        print(f"Note: {warning}")
    print("Every fix above is a read-only role: the exporter never needs permission to change anything.")
    print("New permissions apply to the key at once; there's no need to create a new key. Run this again to confirm.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
