#!/usr/bin/env python3
"""Octopus Deploy metrics exporter for Prometheus.

Polls the Octopus Deploy REST API and serves the results in Prometheus text
format on /metrics. Read-only: it only issues GET requests.

Two polling tiers keep API load low:
  * fast tier (POLL_INTERVAL_SECONDS, default 60): task queue, task cap,
    completed tasks and deployments, pending interventions and approvals.
  * inventory tier (INVENTORY_INTERVAL_SECONDS, default 600): spaces, projects,
    environments, tenants, teams, targets, workers, agent versions, license,
    deployment freezes, compliance blocks and blocked releases.

See README.md for the full list of settings and metrics.
"""

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests
from prometheus_client import Counter, Gauge, Histogram, start_http_server

log = logging.getLogger("octopus-exporter")


def env_int(name, default):
    return int(os.environ.get(name, str(default)))


def env_bool(name, default):
    return os.environ.get(name, str(default)).lower() not in ("false", "0", "no")


def env_secret(name):
    """Read a secret from NAME_FILE (a Docker or Kubernetes secret) if set, else from NAME."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    return os.environ.get(name, "")


OCTOPUS_URL = os.environ.get("OCTOPUS_URL", "").rstrip("/")
OCTOPUS_API_KEY = env_secret("OCTOPUS_API_KEY")
# 0.0.0.0 is needed inside a container; set 127.0.0.1 when running directly on a shared host.
LISTEN_ADDRESS = os.environ.get("LISTEN_ADDRESS", "0.0.0.0")  # nosec B104
METRICS_TLS_CERT_FILE = os.environ.get("METRICS_TLS_CERT_FILE", "")
METRICS_TLS_KEY_FILE = os.environ.get("METRICS_TLS_KEY_FILE", "")
POLL_INTERVAL = env_int("POLL_INTERVAL_SECONDS", 60)
INVENTORY_INTERVAL = env_int("INVENTORY_INTERVAL_SECONDS", 600)
LISTEN_PORT = env_int("LISTEN_PORT", 9810)
LOOKBACK_MINUTES = env_int("COMPLETED_TASK_LOOKBACK_MINUTES", 15)
TIMEOUT = env_int("REQUEST_TIMEOUT_SECONDS", 30)
VERIFY_TLS = env_bool("VERIFY_TLS", True)
DEPLOYMENT_LOOKUP_TAKE = env_int("DEPLOYMENT_LOOKUP_TAKE", 100)
APPROVAL_SCAN_CAP = env_int("APPROVAL_SCAN_CAP", 25)
COMPLIANCE_LOOKBACK_DAYS = env_int("COMPLIANCE_LOOKBACK_DAYS", 90)
DEFECT_SCAN_MAX_PROJECTS = env_int("DEFECT_SCAN_MAX_PROJECTS", 400)
ENABLE_TENANT_METRICS = env_bool("ENABLE_TENANT_METRICS", True)
ENABLE_DEFECT_SCAN = env_bool("ENABLE_DEFECT_SCAN", True)
ENABLE_RELEASE_VERSIONS = env_bool("ENABLE_RELEASE_VERSIONS", True)
SPACE_FILTER = re.compile(os.environ.get("SPACE_FILTER", ".*"))

ACTIVE_STATES = ["Queued", "Executing", "Cancelling"]
FINISHED_STATES = ["Success", "Failed", "Canceled", "TimedOut"]
PAGE_SIZE = 100
UNLIMITED = 2147483647
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "host.docker.internal")
AGENT_STYLES = {"TentacleActive": "polling", "TentaclePassive": "listening", "KubernetesTentacle": "kubernetes_agent"}

# Buckets in seconds: 5 s up to 4 h for task timings.
TIME_BUCKETS = (5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400)
# Buckets in seconds: 5 minutes up to 30 days for lead time, recovery and approval waits.
LONG_BUCKETS = (300, 900, 1800, 3600, 7200, 14400, 28800, 86400, 172800, 604800, 1209600, 2592000)

# ---- Metrics: exporter and server ---------------------------------------------

UP = Gauge("octopus_up", "1 if the last fast poll of the Octopus API succeeded, else 0")
INVENTORY_UP = Gauge("octopus_inventory_up", "1 if the last inventory poll succeeded, else 0")
POLL_DURATION = Gauge("octopus_exporter_poll_duration_seconds", "Time the last poll took", ["tier"])
SERVER_INFO = Gauge("octopus_server_info", "Octopus Server version", ["version"])

# ---- Metrics: task queue and capacity ------------------------------------------

TASKS = Gauge("octopus_tasks", "Server tasks currently in each active state", ["state"])
SPACE_TASKS = Gauge("octopus_space_tasks", "Queued and executing tasks per space", ["space", "state"])
OLDEST_QUEUED = Gauge(
    "octopus_task_oldest_queued_seconds",
    "Seconds the longest-waiting queued task has been waiting (0 when the queue is empty)",
)
TASKS_INTERRUPTED = Gauge(
    "octopus_tasks_waiting_for_intervention", "Executing tasks paused on a manual intervention or guided failure"
)
TASKS_AWAITING_APPROVAL = Gauge(
    "octopus_tasks_awaiting_approval", "Queued tasks held by a pending approval or change request", ["space"]
)
NODE_CAP = Gauge("octopus_node_task_cap", "MaxConcurrentTasks for each server node", ["node"])
NODE_RUNNING = Gauge("octopus_node_running_tasks", "Tasks running on each server node", ["node"])
NODE_OFFLINE = Gauge("octopus_node_offline", "1 if the server node is offline", ["node"])
NODE_MAINT = Gauge("octopus_node_maintenance_mode", "1 if the server node is in maintenance mode", ["node"])
TASK_CAP = Gauge("octopus_task_cap", "Sum of MaxConcurrentTasks across online nodes")

# ---- Metrics: completed tasks --------------------------------------------------

COMPLETED = Counter(
    "octopus_tasks_completed_total", "Server tasks that finished, by space, task type and final state",
    ["space", "task", "state"],
)
QUEUE_WAIT = Histogram(
    "octopus_task_queue_wait_seconds", "Time finished tasks spent queued before starting (QueueTime to StartTime)",
    ["space", "task"], buckets=TIME_BUCKETS,
)
DURATION = Histogram(
    "octopus_task_duration_seconds", "Time finished tasks spent executing (StartTime to CompletedTime)",
    ["space", "task"], buckets=TIME_BUCKETS,
)

# ---- Metrics: deployments and DORA ---------------------------------------------

DEPLOYMENTS = Counter(
    "octopus_deployments_completed_total", "Deployments that finished, by project, environment and final state",
    ["space", "project", "environment", "state"],
)
DEPLOY_DURATION = Histogram(
    "octopus_deployment_duration_seconds", "Deployment run time (StartTime to CompletedTime)",
    ["space", "environment"], buckets=TIME_BUCKETS,
)
LEAD_TIME = Histogram(
    "octopus_deployment_lead_time_seconds", "Release creation to successful deployment",
    ["space", "environment"], buckets=LONG_BUCKETS,
)
RECOVERY = Histogram(
    "octopus_deployment_recovery_seconds",
    "Failed deployment to the next successful deployment of the same project and environment",
    ["space", "environment"], buckets=LONG_BUCKETS,
)
RUNBOOK_RUNS = Counter(
    "octopus_runbook_runs_completed_total", "Runbook runs that finished, by project, environment and final state",
    ["space", "project", "environment", "state"],
)
TENANT_DEPLOYMENTS = Counter(
    "octopus_tenant_deployments_completed_total", "Tenanted deployments that finished, by tenant and final state",
    ["space", "tenant", "state"],
)

# ---- Metrics: interventions, approvals and compliance --------------------------

INTERRUPTIONS = Gauge(
    "octopus_interruptions_pending", "Pending manual interventions and guided failures", ["space", "type"]
)
INTERRUPTION_OLDEST = Gauge(
    "octopus_interruption_oldest_pending_seconds", "Age of the oldest pending intervention", ["space"]
)
INTERRUPTION_WAIT = Histogram(
    "octopus_interruption_wait_seconds", "Time from an intervention being raised to being resolved",
    ["space", "type"], buckets=LONG_BUCKETS,
)
FREEZES = Gauge("octopus_deployment_freezes", "Deployment freezes by status", ["status"])
COMPLIANCE_BLOCKS = Gauge(
    "octopus_compliance_policy_blocks", "Deployments blocked by a compliance policy in the lookback window", ["space"]
)
DEFECT_RELEASES = Gauge(
    "octopus_releases_with_unresolved_defects", "Releases on project dashboards with an unresolved defect", ["space"]
)

# ---- Metrics: inventory --------------------------------------------------------

SPACES = Gauge("octopus_spaces", "Number of spaces")
PROJECTS = Gauge("octopus_projects", "Projects per space", ["space"])
ENVIRONMENTS = Gauge("octopus_environments", "Environments per space", ["space"])
TENANTS = Gauge("octopus_tenants", "Tenants per space", ["space"])
RELEASES = Gauge("octopus_releases", "Releases per space", ["space"])
RUNBOOKS = Gauge("octopus_runbooks", "Runbooks per space", ["space"])
DEPLOYMENTS_ALL_TIME = Gauge("octopus_deployments_all_time", "Deployments ever created per space", ["space"])
TEAM_MEMBERS = Gauge("octopus_team_members", "Members of each team", ["space", "team"])
TARGETS = Gauge(
    "octopus_targets", "Deployment targets by health, communication style and enabled state",
    ["space", "health", "style", "disabled"],
)
TARGETS_BY_ENV = Gauge(
    "octopus_environment_targets", "Deployment targets per environment by health", ["space", "environment", "health"]
)
WORKERS = Gauge("octopus_workers", "Workers by worker pool, health and enabled state", ["space", "pool", "health", "disabled"])
AGENT_VERSIONS = Gauge(
    "octopus_agent_versions", "Tentacles and Kubernetes agents by version and upgrade status",
    ["space", "kind", "style", "version", "major", "upgrade"],
)
ROLE_TARGETS = Gauge("octopus_role_targets", "Deployment targets per target tag (role) by health", ["space", "role", "health"])
TENANT_STATUS = Gauge(
    "octopus_tenant_status", "Tenants by status: needs_attention, never_deployed, not_connected, healthy", ["space", "status"]
)
CURRENT_RELEASE = Gauge(
    "octopus_current_release_info", "Release currently deployed to each project and environment (value is always 1)",
    ["space", "project", "environment", "version", "state"],
)
LAST_DEPLOYMENT = Gauge(
    "octopus_last_deployment_timestamp_seconds", "When each project and environment last finished a deployment",
    ["space", "project", "environment"],
)
LICENSE_USAGE = Gauge("octopus_license_usage", "Current usage of each licensed limit", ["limit"])
LICENSE_LIMIT = Gauge("octopus_license_limit", "Licensed value of each limit (absent when unlimited)", ["limit"])
LICENSE_EFFECTIVE = Gauge(
    "octopus_license_effective_limit", "Limit including any grace allowance (absent when unlimited)", ["limit"]
)
LICENSE_COMPLIANT = Gauge("octopus_license_compliant", "1 if the license is compliant")
LICENSE_DAYS = Gauge("octopus_license_days_to_expiry", "Days until the license effectively expires")

# ---- API helpers ---------------------------------------------------------------

session = requests.Session()
session.headers.update({"X-Octopus-ApiKey": OCTOPUS_API_KEY, "Accept": "application/json"})
session.verify = VERIFY_TLS


def get(path, **params):
    # Never follow redirects: requests would resend the X-Octopus-ApiKey header to
    # whatever host the redirect names. OCTOPUS_URL must be the final address.
    resp = session.get(f"{OCTOPUS_URL}{path}", params=params or None, timeout=TIMEOUT, allow_redirects=False)
    if resp.is_redirect:
        raise requests.HTTPError(
            f"{resp.status_code} redirect to {resp.headers.get('Location')}: set OCTOPUS_URL to the final address "
            "(for example https:// instead of http://); the exporter doesn't follow redirects", response=resp)
    resp.raise_for_status()
    return resp.json()


# What to tell the user when Octopus refuses a call: the permission a read-only
# role needs, and the metrics that stay empty until it's granted. The exporter
# never works around a refusal; it reports it and carries on with what it can read.
ALL_SPACES_TEAM = ("add the service account to a team that's accessible in all spaces, with a read-only role "
                   "such as the built-in Read Only role")
PERMISSION_HINTS = [
    (r"/api/spaces", "SpaceView", "the space list, so every space's metrics", ALL_SPACES_TEAM),
    (r"/api/licenses/", "a system-level view permission", "license usage and status", ALL_SPACES_TEAM),
    (r"/api/octopusservernodes", "a system-level view permission", "node and task cap metrics", ALL_SPACES_TEAM),
    (r"/api/deploymentfreezes", "a system-level view permission", "deployment freeze counts", ALL_SPACES_TEAM),
    (r"/api/tasks|/tasks/", "TaskView", "task queue, duration and approval metrics", None),
    (r"/teams/", "TeamView", "team membership counts", None),
    (r"/workers|/workerpools", "WorkerView", "worker counts and versions", None),
    (r"/machines", "MachineView", "deployment target metrics", None),
    (r"/events", "EventView", "compliance policy blocks", None),
    (r"/interruptions", "InterruptionView", "manual intervention and guided failure metrics", None),
    (r"/runbookRuns|/runbooks", "RunbookView and RunbookRunView", "runbook metrics", None),
    (r"/deployments|/dashboard", "DeploymentView", "deployment metrics", None),
    (r"/releases|/progression", "ReleaseView", "release and lead time metrics", None),
    (r"/projects", "ProjectView", "project inventory", None),
    (r"/environments", "EnvironmentView", "environment inventory", None),
    (r"/tenants", "TenantView", "tenant metrics", None),
]
ADVICE_REPEAT_SECONDS = 3600
_advised = {}


def octopus_says(resp):
    """Octopus's own explanation from an error response, such as which query parameter is missing."""
    try:
        body = resp.json()
    except (AttributeError, ValueError):
        return ""
    if not isinstance(body, dict):
        return ""
    parts = [body.get("ErrorMessage") or "", *[str(e) for e in body.get("Errors") or []]]
    text = " ".join(p for p in parts if p)
    return f". Octopus says: {text[:300]}" if text else ""


def advise(err, context=""):
    """Log what the user needs to change when Octopus refuses a call, at most once an hour per endpoint."""
    resp = getattr(err, "response", None)
    status = getattr(resp, "status_code", None)
    path = urlparse(getattr(resp, "url", "") or "").path
    if status not in (401, 403):
        log.warning("Skipped %s: %s%s", context or path or "a call", err, octopus_says(resp))
        return
    if status == 401:
        if time.monotonic() - _advised.get(401, -ADVICE_REPEAT_SECONDS) >= ADVICE_REPEAT_SECONDS:
            _advised[401] = time.monotonic()
            log.warning("ACTION NEEDED: Octopus rejected the API key (HTTP 401). It's wrong, expired or revoked, or "
                        "its user is inactive. Create a new key for the service account and update the secret.")
        return
    permission, empty, fix = "a view permission", "some metrics", None
    for pattern, perm, what, how in PERMISSION_HINTS:
        if re.search(pattern, path):
            permission, empty, fix = perm, what, how
            break
    generic = re.sub(r"/(Spaces|Projects|ServerTasks|Releases)-\d+", r"/\1-n", path)
    if time.monotonic() - _advised.get(generic, -ADVICE_REPEAT_SECONDS) < ADVICE_REPEAT_SECONDS:
        return
    _advised[generic] = time.monotonic()
    where = f" in {context}" if context else ""
    log.warning("ACTION NEEDED: Octopus refused %s (HTTP %s)%s, so %s stay empty. Grant the service account %s: %s. "
                "Run check_permissions.py to list every missing permission.",
                generic, status, where, empty, permission,
                fix or "give its team a read-only role such as Space Viewer in that space")


def items(result):
    """Return the list of items from either a paged result or a plain list."""
    return result if isinstance(result, list) else result.get("Items", [])


def paged(path, limit=1000, **params):
    """Yield items across pages, stopping after `limit` items."""
    skip = 0
    while skip < limit:
        page = get(path, skip=skip, take=PAGE_SIZE, **params)
        page_items = page.get("Items", [])
        yield from page_items
        skip += PAGE_SIZE
        if skip >= page.get("TotalResults", 0) or not page_items:
            return


def parse_time(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def iso(dt):
    return dt.isoformat(timespec="seconds")


def reset(*gauges):
    """Clear labelled gauges so objects that disappear stop being reported."""
    for gauge in gauges:
        gauge.clear()


# ---- Shared state --------------------------------------------------------------

# Names keyed by id, refreshed by the inventory tier.
names = {"spaces": {}, "projects": {}, "environments": {}, "tenants": {}}
_last_inventory = 0.0
_seen_tasks = {}            # task id -> time first counted
_last_completed_check = None
_deployments_by_task = {}   # task id -> deployment resource
_runbook_runs_by_task = {}  # task id -> runbook run resource
_release_assembled = {}     # release id -> datetime
_failing_since = {}         # (space, project, environment, tenant) -> datetime of first failure
_pending_interruptions = {}  # interruption id -> (space, type, created)
_projects_by_space = {}     # space id -> [project ids]


def space_ids():
    return list(names["spaces"].keys())


def name_of(kind, ident):
    return names[kind].get(ident, ident or "none")


# ---- Fast tier -----------------------------------------------------------------


def collect_active_tasks(now):
    ids = ",".join(space_ids())
    for state in ACTIVE_STATES:
        result = get("/api/tasks", states=state, spaces=ids, take=0)
        TASKS.labels(state=state).set(result.get("TotalResults", 0))

    reset(SPACE_TASKS)
    oldest = 0.0
    interrupted = 0
    queued_for_approval = []
    for state in ("Queued", "Executing"):
        per_space = {}
        for task in paged("/api/tasks", states=state, spaces=ids):
            space = name_of("spaces", task.get("SpaceId"))
            per_space[space] = per_space.get(space, 0) + 1
            if state == "Queued":
                # Scheduled deployments carry a future QueueTime: not waiting yet.
                queued_at = parse_time(task.get("QueueTime"))
                if queued_at and queued_at <= now:
                    oldest = max(oldest, (now - queued_at).total_seconds())
                if task.get("Name") in ("Deploy", "RunbookRun"):
                    queued_for_approval.append(task)
            elif task.get("HasPendingInterruptions"):
                interrupted += 1
        for space, count in per_space.items():
            SPACE_TASKS.labels(space=space, state=state).set(count)
    OLDEST_QUEUED.set(oldest)
    TASKS_INTERRUPTED.set(interrupted)
    collect_approvals(queued_for_approval)


def collect_approvals(queued_tasks):
    """Count queued tasks held by an approval precondition (ITSM change requests)."""
    reset(TASKS_AWAITING_APPROVAL)
    counts = {}
    for task in queued_tasks[:APPROVAL_SCAN_CAP]:
        try:
            details = get(f"/api/{task['SpaceId']}/tasks/{task['Id']}/details", verbose="false")
        except requests.HTTPError as err:
            advise(err)
            continue
        detail = details.get("Task", task)
        if detail.get("HasPendingPreconditions") and "Approval" in (detail.get("PendingPreconditionTypes") or []):
            space = name_of("spaces", task.get("SpaceId"))
            counts[space] = counts.get(space, 0) + 1
    for space in names["spaces"].values():
        TASKS_AWAITING_APPROVAL.labels(space=space).set(counts.get(space, 0))


def collect_nodes():
    summary = get("/api/octopusservernodes/summary")
    reset(NODE_CAP, NODE_RUNNING, NODE_OFFLINE, NODE_MAINT)
    cap = 0
    for node in summary.get("Nodes", []):
        name = node.get("Name") or node.get("Id")
        offline = bool(node.get("IsOffline"))
        maint = bool(node.get("IsInMaintenanceMode"))
        node_cap = node.get("MaxConcurrentTasks") or 0
        NODE_CAP.labels(node=name).set(node_cap)
        NODE_RUNNING.labels(node=name).set(node.get("RunningTaskCount") or 0)
        NODE_OFFLINE.labels(node=name).set(1 if offline else 0)
        NODE_MAINT.labels(node=name).set(1 if maint else 0)
        if not offline and not maint:
            cap += node_cap
    TASK_CAP.set(cap)


def find_deployment(space_id, task_id):
    """Return the deployment behind a task, reading recent deployments on a miss."""
    if task_id not in _deployments_by_task:
        for dep in items(get(f"/api/{space_id}/deployments", take=DEPLOYMENT_LOOKUP_TAKE)):
            _deployments_by_task[dep.get("TaskId")] = dep
    return _deployments_by_task.get(task_id)


def find_runbook_run(space_id, task_id):
    if task_id not in _runbook_runs_by_task:
        try:
            for run in items(get(f"/api/{space_id}/runbookRuns", take=DEPLOYMENT_LOOKUP_TAKE)):
                _runbook_runs_by_task[run.get("TaskId")] = run
        except requests.HTTPError as err:
            advise(err, name_of("spaces", space_id))
    return _runbook_runs_by_task.get(task_id)


def record_runbook_run(task, state):
    space_id = task.get("SpaceId")
    run = find_runbook_run(space_id, task.get("Id"))
    if run:
        RUNBOOK_RUNS.labels(
            space=name_of("spaces", space_id), project=name_of("projects", run.get("ProjectId")),
            environment=name_of("environments", run.get("EnvironmentId")), state=state,
        ).inc()


def release_assembled(space_id, release_id):
    if release_id and release_id not in _release_assembled:
        try:
            release = get(f"/api/{space_id}/releases/{release_id}")
            _release_assembled[release_id] = parse_time(release.get("Assembled"))
        except requests.HTTPError as err:
            advise(err, name_of("spaces", space_id))
            _release_assembled[release_id] = None
    return _release_assembled.get(release_id)


def record_deployment(task, state, started_at, done_at):
    space_id = task.get("SpaceId")
    dep = find_deployment(space_id, task.get("Id"))
    if not dep:
        return
    space = name_of("spaces", space_id)
    project = name_of("projects", dep.get("ProjectId"))
    environment = name_of("environments", dep.get("EnvironmentId"))
    DEPLOYMENTS.labels(space=space, project=project, environment=environment, state=state).inc()
    if started_at and done_at and done_at >= started_at:
        DEPLOY_DURATION.labels(space=space, environment=environment).observe((done_at - started_at).total_seconds())
    tenant_id = dep.get("TenantId")
    if ENABLE_TENANT_METRICS and tenant_id:
        TENANT_DEPLOYMENTS.labels(space=space, tenant=name_of("tenants", tenant_id), state=state).inc()
    if not done_at:
        return

    key = (space_id, dep.get("ProjectId"), dep.get("EnvironmentId"), tenant_id)
    if state == "Success":
        assembled = release_assembled(space_id, dep.get("ReleaseId"))
        if assembled and done_at >= assembled:
            LEAD_TIME.labels(space=space, environment=environment).observe((done_at - assembled).total_seconds())
        failed_at = _failing_since.pop(key, None)
        if failed_at and done_at >= failed_at:
            RECOVERY.labels(space=space, environment=environment).observe((done_at - failed_at).total_seconds())
    elif state in ("Failed", "TimedOut"):
        _failing_since.setdefault(key, done_at)


def collect_completed_tasks(now):
    global _last_completed_check
    since = _last_completed_check or now - timedelta(minutes=LOOKBACK_MINUTES)
    # Overlap the window by one poll so tasks that finish during a poll are not missed.
    window_start = since - timedelta(seconds=POLL_INTERVAL)
    finished = list(paged(
        "/api/tasks", limit=10000, states=",".join(FINISHED_STATES), spaces=",".join(space_ids()),
        fromCompletedDate=iso(window_start),
    ))
    # Oldest first, so a failure is seen before the success that recovers it.
    finished.sort(key=lambda t: t.get("CompletedTime") or "")
    for task in finished:
        task_id = task.get("Id")
        if task_id in _seen_tasks:
            continue
        _seen_tasks[task_id] = now
        kind = task.get("Name", "Unknown")
        state = task.get("State", "Unknown")
        space = name_of("spaces", task.get("SpaceId"))
        COMPLETED.labels(space=space, task=kind, state=state).inc()
        queued_at = parse_time(task.get("QueueTime"))
        started_at = parse_time(task.get("StartTime"))
        done_at = parse_time(task.get("CompletedTime"))
        if queued_at and started_at and started_at >= queued_at:
            QUEUE_WAIT.labels(space=space, task=kind).observe((started_at - queued_at).total_seconds())
        if started_at and done_at and done_at >= started_at:
            DURATION.labels(space=space, task=kind).observe((done_at - started_at).total_seconds())
        if kind == "Deploy":
            record_deployment(task, state, started_at, done_at)
        elif kind == "RunbookRun":
            record_runbook_run(task, state)
    _last_completed_check = now

    cutoff = now - timedelta(seconds=POLL_INTERVAL * 3)
    for task_id in [t for t, seen in _seen_tasks.items() if seen < cutoff]:
        del _seen_tasks[task_id]
    for cache in (_deployments_by_task, _runbook_runs_by_task, _release_assembled):
        if len(cache) > 20000:
            cache.clear()


def collect_interruptions(now):
    """Pending interventions per space; a resolution is timed when one stops being pending."""
    reset(INTERRUPTIONS, INTERRUPTION_OLDEST)
    current = {}
    for space_id, space in names["spaces"].items():
        oldest = 0.0
        counts = {}
        for item in paged(f"/api/{space_id}/interruptions", pendingOnly="true"):
            kind = item.get("Type") or "Other"
            created = parse_time(item.get("Created"))
            counts[kind] = counts.get(kind, 0) + 1
            if created:
                oldest = max(oldest, (now - created).total_seconds())
            current[item.get("Id")] = (space, kind, created)
        for kind in ("ManualIntervention", "GuidedFailure"):
            counts.setdefault(kind, 0)
        for kind, count in counts.items():
            INTERRUPTIONS.labels(space=space, type=kind).set(count)
        INTERRUPTION_OLDEST.labels(space=space).set(oldest)
    for ident, (space, kind, created) in _pending_interruptions.items():
        if ident not in current and created:
            INTERRUPTION_WAIT.labels(space=space, type=kind).observe((now - created).total_seconds())
    _pending_interruptions.clear()
    _pending_interruptions.update(current)


# ---- Inventory tier ------------------------------------------------------------


def collect_spaces():
    spaces = [s for s in items(get("/api/spaces/all")) if SPACE_FILTER.fullmatch(s.get("Name", ""))]
    names["spaces"] = {s["Id"]: s.get("Name", s["Id"]) for s in spaces}
    SPACES.set(len(spaces))
    report_hidden_spaces()


def report_hidden_spaces():
    """Log spaces the service account belongs to that /api/spaces/all leaves out, so the user can fix the team.

    /api/spaces/all needs the system permission SpaceView, which only applies on a
    team that's accessible in all spaces. The exporter doesn't collect the missing
    spaces another way: it reports them, and the fix is a read-only team change.
    """
    try:
        user_id = get("/api/users/me")["Id"]
        member = items(get(f"/api/users/{user_id}/spaces"))
    except (requests.HTTPError, KeyError, TypeError, ValueError):
        return
    hidden = sorted(s.get("Name", s.get("Id", "?")) for s in member
                    if s.get("Id") not in names["spaces"] and SPACE_FILTER.fullmatch(s.get("Name", "")))
    key = ",".join(hidden)
    if hidden and time.monotonic() - _advised.get(("spaces", key), -ADVICE_REPEAT_SECONDS) >= ADVICE_REPEAT_SECONDS:
        _advised[("spaces", key)] = time.monotonic()
        log.warning("ACTION NEEDED: the service account is a member of %s, but /api/spaces/all doesn't list %s, "
                    "so %s not collected. That list needs SpaceView: %s. Run check_permissions.py for details.",
                    ", ".join(hidden), "it" if len(hidden) == 1 else "them",
                    "it is" if len(hidden) == 1 else "they are", ALL_SPACES_TEAM)


def count(path):
    return get(path, take=0).get("TotalResults", 0)


def collect_space_inventory(space_id, space):
    projects = items(get(f"/api/{space_id}/projects/all"))
    environments = items(get(f"/api/{space_id}/environments/all"))
    tenants = items(get(f"/api/{space_id}/tenants/all"))
    names["projects"].update({p["Id"]: p.get("Name", p["Id"]) for p in projects})
    _projects_by_space[space_id] = [p["Id"] for p in projects]
    names["environments"].update({e["Id"]: e.get("Name", e["Id"]) for e in environments})
    names["tenants"].update({t["Id"]: t.get("Name", t["Id"]) for t in tenants})
    PROJECTS.labels(space=space).set(len(projects))
    ENVIRONMENTS.labels(space=space).set(len(environments))
    TENANTS.labels(space=space).set(len(tenants))
    RELEASES.labels(space=space).set(count(f"/api/{space_id}/releases"))
    RUNBOOKS.labels(space=space).set(count(f"/api/{space_id}/runbooks"))
    DEPLOYMENTS_ALL_TIME.labels(space=space).set(count(f"/api/{space_id}/deployments"))

    try:
        for team in items(get(f"/api/{space_id}/teams/all")):
            TEAM_MEMBERS.labels(space=space, team=team.get("Name", team.get("Id"))).set(len(team.get("MemberUserIds") or []))
    except requests.HTTPError as err:
        advise(err, space)

    collect_machines(space_id, space)
    collect_workers(space_id, space)
    collect_dashboard(space_id, space, tenants)


def agent_version(machine):
    """Return (kind, version, upgrade status) for Tentacles and Kubernetes agents, else None."""
    endpoint = machine.get("Endpoint") or {}
    style = endpoint.get("CommunicationStyle", "")
    if style not in AGENT_STYLES:
        return None
    details = endpoint.get("TentacleVersionDetails") or {}
    k8s = endpoint.get("KubernetesAgentDetails") or {}
    version = (details.get("Version") or k8s.get("AgentVersion") or k8s.get("Version")
               or endpoint.get("AgentVersion") or "unknown")
    if details.get("UpgradeRequired"):
        upgrade = "required"
    elif details.get("UpgradeSuggested"):
        upgrade = "suggested"
    else:
        upgrade = "current"
    return AGENT_STYLES[style], version, upgrade


def collect_machines(space_id, space):
    targets, by_env, versions, roles = {}, {}, {}, {}
    for machine in items(get(f"/api/{space_id}/machines/all")):
        style = (machine.get("Endpoint") or {}).get("CommunicationStyle", "Unknown")
        health = machine.get("HealthStatus") or "Unknown"
        disabled = "true" if machine.get("IsDisabled") else "false"
        key = (health, style, disabled)
        targets[key] = targets.get(key, 0) + 1
        for env_id in machine.get("EnvironmentIds") or []:
            env_key = (name_of("environments", env_id), health)
            by_env[env_key] = by_env.get(env_key, 0) + 1
        for role in machine.get("Roles") or []:
            roles[(role, health)] = roles.get((role, health), 0) + 1
        agent = agent_version(machine)
        if agent:
            vkey = ("target", style) + agent[1:]
            versions[vkey] = versions.get(vkey, 0) + 1
    for (health, style, disabled), value in targets.items():
        TARGETS.labels(space=space, health=health, style=style, disabled=disabled).set(value)
    for (environment, health), value in by_env.items():
        TARGETS_BY_ENV.labels(space=space, environment=environment, health=health).set(value)
    for (kind, style, version, upgrade), value in versions.items():
        set_agent_version(space, kind, style, version, upgrade, value)
    for (role, health), value in roles.items():
        ROLE_TARGETS.labels(space=space, role=role, health=health).set(value)


def set_agent_version(space, kind, style, version, upgrade, value):
    major = version.split(".")[0] if version[:1].isdigit() else "unknown"
    AGENT_VERSIONS.labels(space=space, kind=kind, style=style, version=version, major=major, upgrade=upgrade).set(value)


def collect_workers(space_id, space):
    try:
        pools = {p["Id"]: p.get("Name", p["Id"]) for p in items(get(f"/api/{space_id}/workerpools/all"))}
        workers = items(get(f"/api/{space_id}/workers/all"))
    except requests.HTTPError as err:
        advise(err, space)
        return
    counts, versions = {}, {}
    for worker in workers:
        health = worker.get("HealthStatus") or "Unknown"
        disabled = "true" if worker.get("IsDisabled") else "false"
        for pool_id in worker.get("WorkerPoolIds") or ["none"]:
            key = (pools.get(pool_id, pool_id), health, disabled)
            counts[key] = counts.get(key, 0) + 1
        agent = agent_version(worker)
        if agent:
            style = (worker.get("Endpoint") or {}).get("CommunicationStyle", "")
            vkey = ("worker", style) + agent[1:]
            versions[vkey] = versions.get(vkey, 0) + 1
    for (pool, health, disabled), value in counts.items():
        WORKERS.labels(space=space, pool=pool, health=health, disabled=disabled).set(value)
    for (kind, style, version, upgrade), value in versions.items():
        set_agent_version(space, kind, style, version, upgrade, value)


def collect_dashboard(space_id, space, tenants):
    """Latest deployment per project and environment, and tenant status, from the space dashboard."""
    dashboard_items = items(get(f"/api/{space_id}/dashboard"))
    latest_by_tenant = {}
    for item in dashboard_items:
        tenant_id = item.get("TenantId")
        if tenant_id and (item.get("CompletedTime") or "") >= (latest_by_tenant.get(tenant_id, {}).get("CompletedTime") or ""):
            latest_by_tenant[tenant_id] = item
    status = {"needs_attention": 0, "never_deployed": 0, "not_connected": 0, "healthy": 0}
    for tenant in tenants:
        latest = latest_by_tenant.get(tenant.get("Id"))
        if not tenant.get("ProjectEnvironments"):
            status["not_connected"] += 1
        elif not latest:
            status["never_deployed"] += 1
        elif latest.get("State") in ("Failed", "TimedOut"):
            status["needs_attention"] += 1
        else:
            status["healthy"] += 1
    for key, value in status.items():
        TENANT_STATUS.labels(space=space, status=key).set(value)
    for item in dashboard_items:
        project = name_of("projects", item.get("ProjectId"))
        environment = name_of("environments", item.get("EnvironmentId"))
        if ENABLE_RELEASE_VERSIONS:
            CURRENT_RELEASE.labels(
                space=space, project=project, environment=environment,
                version=item.get("ReleaseVersion") or "unknown", state=item.get("State") or "Unknown",
            ).set(1)
        done_at = parse_time(item.get("CompletedTime"))
        if done_at:
            LAST_DEPLOYMENT.labels(space=space, project=project, environment=environment).set(done_at.timestamp())


def collect_compliance(now):
    since = iso(now - timedelta(days=COMPLIANCE_LOOKBACK_DAYS))
    for space_id, space in names["spaces"].items():
        result = get(
            f"/api/{space_id}/events", eventCategories="CompliancePolicyEvaluatedNonCompliantBlocked", take=0,
            **{"from": since},
        )
        COMPLIANCE_BLOCKS.labels(space=space).set(result.get("TotalResults", 0))


def collect_defects():
    for space_id, space in names["spaces"].items():
        blocked = 0
        for project_id in _projects_by_space.get(space_id, [])[:DEFECT_SCAN_MAX_PROJECTS]:
            try:
                progression = get(f"/api/{space_id}/projects/{project_id}/progression")
            except requests.HTTPError as err:
                advise(err, space)
                continue
            blocked += sum(1 for r in progression.get("Releases", []) if r.get("HasUnresolvedDefect"))
        DEFECT_RELEASES.labels(space=space).set(blocked)


def deployment_freezes():
    """Yield current and future freezes. The endpoint requires both skip and take, and returns a Count."""
    skip = 0
    while True:
        page = get("/api/deploymentfreezes", includeComplete="false", skip=skip, take=PAGE_SIZE)
        freezes = page.get("DeploymentFreezes") or []
        yield from freezes
        skip += len(freezes)
        if not freezes or skip >= (page.get("Count") or 0):
            return


def collect_freezes(now):
    active = upcoming = 0
    for freeze in deployment_freezes():
        start, end = parse_time(freeze.get("Start")), parse_time(freeze.get("End"))
        if start and end and start <= now <= end:
            active += 1
        elif start and start > now:
            upcoming += 1
    FREEZES.labels(status="active").set(active)
    FREEZES.labels(status="upcoming").set(upcoming)


def set_limit(gauge, name, value):
    if value in (None, UNLIMITED):
        try:
            gauge.remove(name)
        except KeyError:
            pass
    else:
        gauge.labels(limit=name).set(value)


def collect_license():
    usage = get("/api/licenses/licenses-current-usage")
    for limit in usage.get("Limits", []):
        name = limit.get("Name", "Unknown")
        LICENSE_USAGE.labels(limit=name).set(limit.get("CurrentUsage") or 0)
        unlimited = limit.get("IsUnlimited")
        set_limit(LICENSE_LIMIT, name, None if unlimited else (limit.get("LicensedLimit") or limit.get("EffectiveLimit")))
        set_limit(LICENSE_EFFECTIVE, name, None if unlimited else limit.get("EffectiveLimit"))
    status = get("/api/licenses/licenses-current-status")
    LICENSE_COMPLIANT.set(1 if status.get("IsCompliant") else 0)
    if status.get("DaysToEffectiveExpiryDate") is not None:
        LICENSE_DAYS.set(status["DaysToEffectiveExpiryDate"])


def poll_inventory(now):
    started = time.monotonic()
    try:
        collect_spaces()
        reset(PROJECTS, ENVIRONMENTS, TENANTS, RELEASES, RUNBOOKS, DEPLOYMENTS_ALL_TIME, TEAM_MEMBERS,
              TARGETS, TARGETS_BY_ENV, WORKERS, AGENT_VERSIONS, ROLE_TARGETS, TENANT_STATUS, CURRENT_RELEASE,
              LAST_DEPLOYMENT)
        for space_id, space in names["spaces"].items():
            collect_space_inventory(space_id, space)
        # Optional parts: a refused endpoint or an older Octopus version skips just that part.
        optional = [collect_license, lambda: collect_freezes(now), lambda: collect_compliance(now)]
        if ENABLE_DEFECT_SCAN:
            optional.append(collect_defects)
        for part in optional:
            try:
                part()
            except requests.HTTPError as err:
                advise(err)
        INVENTORY_UP.set(1)
    except requests.HTTPError as err:
        if getattr(err.response, "status_code", None) in (401, 403):
            advise(err)
        log.error("Inventory poll failed: %s", err)
        INVENTORY_UP.set(0)
    except Exception:  # noqa: BLE001
        log.exception("Inventory poll failed")
        INVENTORY_UP.set(0)
    POLL_DURATION.labels(tier="inventory").set(time.monotonic() - started)


def poll():
    global _last_inventory
    started = time.monotonic()
    now = datetime.now(timezone.utc)
    if time.monotonic() - _last_inventory >= INVENTORY_INTERVAL or not names["spaces"]:
        poll_inventory(now)
        _last_inventory = time.monotonic()
    try:
        info = get("/api")
        SERVER_INFO.clear()
        SERVER_INFO.labels(version=info.get("Version", "unknown")).set(1)
        collect_active_tasks(now)
        collect_completed_tasks(now)
        for part in (collect_nodes, lambda: collect_interruptions(now)):
            try:
                part()
            except requests.HTTPError as err:
                advise(err)
        UP.set(1)
    except requests.HTTPError as err:
        if getattr(err.response, "status_code", None) in (401, 403):
            advise(err)
        log.error("Poll failed: %s", err)
        UP.set(0)
    except Exception:  # noqa: BLE001
        log.exception("Poll failed")
        UP.set(0)
    POLL_DURATION.labels(tier="fast").set(time.monotonic() - started)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not OCTOPUS_URL or not OCTOPUS_API_KEY:
        raise SystemExit("Set OCTOPUS_URL and OCTOPUS_API_KEY (or OCTOPUS_API_KEY_FILE)")
    url = urlparse(OCTOPUS_URL)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise SystemExit(f"OCTOPUS_URL must be an http:// or https:// address, not {OCTOPUS_URL!r}")
    if url.scheme == "http" and url.hostname not in LOCAL_HOSTS:
        log.warning("OCTOPUS_URL uses http://, so the API key crosses the network unencrypted. Use https://.")
    if not VERIFY_TLS:
        log.warning("VERIFY_TLS is false: the Octopus certificate isn't checked. To trust a private CA, "
                    "set REQUESTS_CA_BUNDLE to its PEM file instead.")
    if bool(METRICS_TLS_CERT_FILE) != bool(METRICS_TLS_KEY_FILE):
        raise SystemExit("Set both METRICS_TLS_CERT_FILE and METRICS_TLS_KEY_FILE, or neither")
    tls = {"certfile": METRICS_TLS_CERT_FILE, "keyfile": METRICS_TLS_KEY_FILE} if METRICS_TLS_CERT_FILE else {}
    start_http_server(LISTEN_PORT, addr=LISTEN_ADDRESS, **tls)
    log.info("Serving metrics on %s://%s:%d, polling %s every %ds (inventory every %ds)",
             "https" if tls else "http", LISTEN_ADDRESS, LISTEN_PORT, OCTOPUS_URL, POLL_INTERVAL, INVENTORY_INTERVAL)
    while True:
        poll()
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
