"""A fake Octopus Server for developing the exporter without a real instance.

It answers the REST endpoints exporter.py calls with a small, fixed data set:
two spaces, a few tasks in every state, deployments, tenants, targets, workers,
an interruption, a freeze and license usage. Times are relative to start-up, so
the completed tasks fall inside the exporter's first lookback window.

Run it on its own:

    python3 dev/mock_octopus.py            # serves http://127.0.0.1:18080
    OCTOPUS_URL=http://127.0.0.1:18080 OCTOPUS_API_KEY=API-TEST python3 exporter.py

The API key must be API-TEST; any other key gets a 401, which is how you test
the exporter's error handling. To cover a new endpoint, add a branch to route().

To act like a key with too few permissions (for check_permissions.py):

    MOCK_DENY=licenses,teams/all   any path containing one of these gets a 403
    MOCK_SPACE_MEMBER_ONLY=1       /api/spaces/all leaves out Spaces-2, as it does
                                   for a user without SpaceView who is still a
                                   member of a team in that space
"""

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

API_KEY = "API-TEST"
NOW = datetime.now(timezone.utc)


def ago(minutes):
    return (NOW - timedelta(minutes=minutes)).isoformat()


def ahead(**delta):
    return (NOW + timedelta(**delta)).isoformat()


SPACES = [{"Id": "Spaces-1", "Name": "Default"}, {"Id": "Spaces-2", "Name": "Platform"}]

TASKS = [
    {"Id": "ServerTasks-1", "SpaceId": "Spaces-1", "Name": "Deploy", "State": "Queued", "QueueTime": ago(12)},
    # Scheduled for later: counted as queued, but left out of the oldest-wait metric.
    {"Id": "ServerTasks-9", "SpaceId": "Spaces-1", "Name": "Deploy", "State": "Queued", "QueueTime": ahead(hours=2)},
    {"Id": "ServerTasks-3", "SpaceId": "Spaces-2", "Name": "RunbookRun", "State": "Executing",
     "QueueTime": ago(8), "StartTime": ago(7), "HasPendingInterruptions": True},
    # A failure then a success of the same project, environment and tenant: one recovery sample.
    {"Id": "ServerTasks-5", "SpaceId": "Spaces-1", "Name": "Deploy", "State": "Failed",
     "QueueTime": ago(14), "StartTime": ago(13.5), "CompletedTime": ago(10)},
    {"Id": "ServerTasks-4", "SpaceId": "Spaces-1", "Name": "Deploy", "State": "Success",
     "QueueTime": ago(9), "StartTime": ago(8.5), "CompletedTime": ago(2)},
    {"Id": "ServerTasks-7", "SpaceId": "Spaces-1", "Name": "Deploy", "State": "Success",
     "QueueTime": ago(6), "StartTime": ago(6), "CompletedTime": ago(3)},
    {"Id": "ServerTasks-8", "SpaceId": "Spaces-2", "Name": "RunbookRun", "State": "Success",
     "QueueTime": ago(5), "StartTime": ago(5), "CompletedTime": ago(4)},
    {"Id": "ServerTasks-6", "SpaceId": "Spaces-2", "Name": "Health", "State": "Success",
     "QueueTime": ago(4), "StartTime": ago(4), "CompletedTime": ago(3.9)},
]

DEPLOYMENTS = {
    "Spaces-1": [
        {"Id": "Deployments-5", "TaskId": "ServerTasks-5", "ProjectId": "Projects-1",
         "EnvironmentId": "Environments-2", "ReleaseId": "Releases-1", "TenantId": "Tenants-1"},
        {"Id": "Deployments-4", "TaskId": "ServerTasks-4", "ProjectId": "Projects-1",
         "EnvironmentId": "Environments-2", "ReleaseId": "Releases-1", "TenantId": "Tenants-1"},
        {"Id": "Deployments-7", "TaskId": "ServerTasks-7", "ProjectId": "Projects-2",
         "EnvironmentId": "Environments-1", "ReleaseId": "Releases-2"},
    ],
    "Spaces-2": [],
}

RUNBOOK_RUNS = {
    "Spaces-1": [],
    "Spaces-2": [{"TaskId": "ServerTasks-8", "ProjectId": "Projects-9", "EnvironmentId": "Environments-9"}],
}

PROJECTS = {
    "Spaces-1": [{"Id": "Projects-1", "Name": "Web"}, {"Id": "Projects-2", "Name": "API"}],
    "Spaces-2": [{"Id": "Projects-9", "Name": "Infra"}],
}

ENVIRONMENTS = {
    "Spaces-1": [{"Id": "Environments-1", "Name": "Development"}, {"Id": "Environments-2", "Name": "Production"}],
    "Spaces-2": [],
}

TENANTS = {
    "Spaces-1": [
        {"Id": "Tenants-1", "Name": "Acme", "ProjectEnvironments": {"Projects-1": ["Environments-2"]}},
        {"Id": "Tenants-2", "Name": "Globex", "ProjectEnvironments": {}},
    ],
    "Spaces-2": [],
}

MACHINES = {
    "Spaces-1": [
        {"HealthStatus": "Healthy", "Roles": ["web"], "EnvironmentIds": ["Environments-2"],
         "Endpoint": {"CommunicationStyle": "TentaclePassive", "TentacleVersionDetails": {"Version": "8.1.2"}}},
        {"HealthStatus": "Unhealthy", "EnvironmentIds": ["Environments-1", "Environments-2"],
         "Endpoint": {"CommunicationStyle": "TentacleActive",
                      "TentacleVersionDetails": {"Version": "6.3.0", "UpgradeSuggested": True}}},
        {"HealthStatus": "Healthy", "IsDisabled": True, "EnvironmentIds": ["Environments-1"],
         "Endpoint": {"CommunicationStyle": "Ssh"}},
    ],
    "Spaces-2": [],
}

WORKERS = [{"HealthStatus": "Healthy", "WorkerPoolIds": ["WorkerPools-1"],
            "Endpoint": {"CommunicationStyle": "TentacleActive", "TentacleVersionDetails": {"Version": "8.1.2"}}}]

DASHBOARD = {
    "Spaces-1": [{"ProjectId": "Projects-1", "EnvironmentId": "Environments-2", "ReleaseVersion": "1.4.0",
                  "State": "Failed", "TenantId": "Tenants-1", "CompletedTime": ago(2)}],
    "Spaces-2": [],
}

INTERRUPTIONS = {
    "Spaces-1": [],
    "Spaces-2": [{"Id": "Interruptions-1", "Type": "ManualIntervention", "Created": ago(25)}],
}


def page(items, query):
    skip, take = int(query.get("skip", 0)), int(query.get("take", 30))
    return {"TotalResults": len(items), "Items": items[skip:skip + take]}


def tasks(query):
    states = query.get("states", "").split(",")
    spaces = query.get("spaces", "").split(",")
    found = [t for t in TASKS if t["State"] in states and (not query.get("spaces") or t["SpaceId"] in spaces)]
    if "fromCompletedDate" in query:
        since = datetime.fromisoformat(query["fromCompletedDate"])
        found = [t for t in found if datetime.fromisoformat(t["CompletedTime"]) >= since]
    return page(found, query)


def space_route(space, rest, query):
    if rest == "projects/all":
        return PROJECTS.get(space, [])
    if rest == "environments/all":
        return ENVIRONMENTS.get(space, [])
    if rest == "tenants/all":
        return TENANTS.get(space, [])
    if rest == "teams/all":
        return [{"Name": "Developers", "MemberUserIds": ["Users-1", "Users-2"]}]
    if rest in ("releases", "runbooks"):
        return {"TotalResults": 7, "Items": []}
    if rest == "deployments":
        return page(DEPLOYMENTS.get(space, []), query)
    if rest == "runbookRuns":
        return page(RUNBOOK_RUNS.get(space, []), query)
    if rest.startswith("releases/"):
        return {"Assembled": ago(120)}
    if rest == "machines/all":
        return MACHINES.get(space, [])
    if rest == "workerpools/all":
        return [{"Id": "WorkerPools-1", "Name": "Default Worker Pool"}]
    if rest == "workers/all":
        return WORKERS
    if rest == "dashboard":
        return {"Items": DASHBOARD.get(space, [])}
    if rest == "events":
        return {"TotalResults": 3 if space == "Spaces-1" else 0, "Items": []}
    if rest.endswith("/progression"):
        return {"Releases": [{"HasUnresolvedDefect": True}, {"HasUnresolvedDefect": False}]}
    if rest == "interruptions":
        return page(INTERRUPTIONS.get(space, []), query)
    if rest.startswith("tasks/") and rest.endswith("/details"):
        return {"Task": {"HasPendingPreconditions": True, "PendingPreconditionTypes": ["Approval"]}}
    return None


DENY = [d for d in os.environ.get("MOCK_DENY", "").split(",") if d]
MEMBER_ONLY = os.environ.get("MOCK_SPACE_MEMBER_ONLY") == "1"

USER = {"Id": "Users-1", "Username": "metrics-exporter", "IsService": True, "IsActive": True}
PERMISSIONS = {
    "SystemPermissions": [] if MEMBER_ONLY else ["SpaceView", "TaskView", "EventView"],
    "Teams": [{"Id": "Teams-1", "Name": "Metrics readers"}],
    "SpacePermissions": {
        "ProjectView": [{"SpaceId": "Spaces-1"}, {"SpaceId": "Spaces-2"}],
        "DeploymentView": [{"SpaceId": "Spaces-1", "RestrictedToEnvironmentIds": ["Environments-1"]}],
    },
}


class BadRequest(Exception):
    """Raised by a route to answer 400 with Octopus's validation error shape."""


def route(path, query):
    if path == "/api":
        return {"Version": "2026.3.1234"}
    if path == "/api/spaces/all":
        return SPACES[:1] if MEMBER_ONLY else SPACES
    if path == "/api/users/me":
        return USER
    if path == "/api/users/Users-1/spaces":
        return SPACES
    if path == "/api/users/Users-1/permissions":
        return PERMISSIONS
    if path == "/api/octopusservernodes/summary":
        return {"Nodes": [
            {"Name": "node-a", "MaxConcurrentTasks": 5, "RunningTaskCount": 1},
            {"Name": "node-b", "MaxConcurrentTasks": 5, "RunningTaskCount": 0, "IsOffline": True},
        ]}
    if path == "/api/licenses/licenses-current-usage":
        return {"Limits": [{"Name": "Projects", "CurrentUsage": 92, "LicensedLimit": 100, "EffectiveLimit": 110}]}
    if path == "/api/licenses/licenses-current-status":
        return {"IsCompliant": True, "DaysToEffectiveExpiryDate": 120}
    if path == "/api/deploymentfreezes":
        # Like Octopus, refuse the request unless both skip and take are given.
        missing = [f"The {k.title()} field is required." for k in ("skip", "take") if k not in query]
        if missing:
            raise BadRequest(missing)
        freezes = [{"Start": ago(60), "End": ahead(days=1)}, {"Start": ahead(days=3), "End": ahead(days=4)}]
        skip, take = int(query["skip"]), int(query["take"])
        return {"DeploymentFreezes": freezes[skip:skip + take], "Count": len(freezes)}
    if path == "/api/tasks":
        return tasks(query)
    match = re.match(r"/api/(Spaces-\d+)/(.*)", path)
    if match:
        return space_route(match.group(1), match.group(2), query)
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if self.headers.get("X-Octopus-ApiKey") != API_KEY:
            return self.reply(401, {"ErrorMessage": "Invalid API key"})
        denied = next((d for d in DENY if d in url.path), None)
        if denied:
            return self.reply(403, {"ErrorMessage": "You do not have permission to perform this action. "
                                    "Please contact your Octopus administrator. Missing permission: MockDenied"})
        try:
            body = route(url.path, query)
        except BadRequest as err:
            return self.reply(400, {"ErrorMessage": "There was a problem with your request.", "Errors": err.args[0]})
        if body is None:
            return self.reply(404, {"ErrorMessage": f"Mock has no route for {url.path}"})
        self.reply(200, body)

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def serve(port=18080, host="127.0.0.1"):
    server = ThreadingHTTPServer((host, port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    # MOCK_BIND=0.0.0.0 lets other containers reach it (dev/docker-compose.mock.yml).
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 18080, os.environ.get("MOCK_BIND", "127.0.0.1"))
