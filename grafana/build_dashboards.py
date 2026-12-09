#!/usr/bin/env python3
"""Generate the Grafana dashboards in grafana/dashboards/ from one definition.

Run after changing a panel:  python3 grafana/build_dashboards.py
The dashboards mirror the Octopus AI Assistant community dashboards (Value
Metrics, Task Cap, Interventions, Targets, Tenants, License) using the metrics
served by exporter.py.
"""

import json
import os

DS = {"type": "prometheus", "uid": "prometheus"}
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboards")

INST = 'octopus_instance=~"$instance"'
SPACE = 'space=~"$space"'
PROD = 'environment=~"$production"'


def sel(*parts):
    """Build a label selector from the instance filter plus any extra matchers."""
    return "{" + ",".join((INST,) + parts) + "}"


# Common selectors.
I = sel()
IS = sel(SPACE)
DEP = "octopus_deployments_completed_total"
OK = 'state="Success"'
BAD = 'state=~"Failed|TimedOut"'


class Board:
    def __init__(self, uid, title, description, space_var=True, prod_var=False):
        self.uid, self.title, self.description = uid, title, description
        self.panels, self.y, self.x, self.row_h = [], 0, 0, 0
        self.space_var, self.prod_var = space_var, prod_var

    def _place(self, w, h):
        if self.x + w > 24:
            self.x, self.y = 0, self.y + self.row_h
            self.row_h = 0
        pos = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.row_h = max(self.row_h, h)
        return pos

    def row(self, title):
        if self.x:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        self.panels.append({"type": "row", "title": title, "collapsed": False, "panels": [],
                            "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}})
        self.y += 1

    def add(self, ptype, title, targets, w, h, unit=None, desc="", defaults=None, options=None, **extra):
        panel = {
            "type": ptype, "title": title, "description": desc, "datasource": DS, "gridPos": self._place(w, h),
            "targets": [dict({"refId": chr(65 + i), "datasource": DS}, **t) for i, t in enumerate(targets)],
            "fieldConfig": {"defaults": dict(defaults or {}), "overrides": []}, "options": dict(options or {}),
        }
        if unit:
            panel["fieldConfig"]["defaults"]["unit"] = unit
        panel.update(extra)
        self.panels.append(panel)
        return panel

    def json(self):
        variables = [query_var("instance", "Octopus instance", "label_values(octopus_up, octopus_instance)")]
        if self.space_var:
            variables.append(query_var("space", "Space", "label_values(octopus_projects{%s}, space)" % INST))
        if self.prod_var:
            variables.append({"name": "production", "label": "Production environments (regex)", "type": "textbox",
                              "query": "(?i).*prod.*", "current": {"text": "(?i).*prod.*", "value": "(?i).*prod.*"}})
        for i, panel in enumerate(self.panels, 1):
            panel["id"] = i
        return {
            "uid": self.uid, "title": self.title, "description": self.description, "tags": ["octopus"],
            "timezone": "browser", "refresh": "1m", "schemaVersion": 39, "version": 1,
            "time": {"from": "now-7d", "to": "now"}, "templating": {"list": variables},
            "links": [{"type": "dashboards", "tags": ["octopus"], "asDropdown": True, "title": "Octopus dashboards",
                       "includeVars": True, "keepTime": True}],
            "panels": self.panels,
        }


def query_var(name, label, query):
    return {"name": name, "label": label, "type": "query", "datasource": DS,
            "query": {"query": query, "refId": name}, "definition": query, "includeAll": True, "multi": True,
            "allValue": ".*", "current": {"text": "All", "value": "$__all"}, "refresh": 2, "sort": 1}


def q(expr, legend="", instant=False, table=False):
    target = {"expr": expr, "legendFormat": legend}
    if instant:
        target["instant"] = True
        target["range"] = False
    if table:
        target["format"] = "table"
    return target


def steps(*pairs):
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for v, c in pairs]}


LAST = {"reduceOptions": {"calcs": ["lastNotNull"]}}
PCT = {"min": 0, "max": 1}
GOOD_HIGH = steps((None, "red"), (0.8, "orange"), (0.95, "green"))
BAD_HIGH = steps((None, "green"), (0.7, "orange"), (0.9, "red"))
ANY_RED = steps((None, "green"), (1, "red"))
ANY_ORANGE = steps((None, "green"), (1, "orange"))
BARS = {"custom": {"drawStyle": "bars", "fillOpacity": 80, "stacking": {"mode": "normal"}, "lineWidth": 1}}


def stat(b, title, expr, w=4, unit=None, thresholds=None, desc="", **defaults):
    d = dict(defaults)
    if thresholds:
        d["thresholds"] = thresholds
    return b.add("stat", title, [q(expr, instant=True)], w, 4, unit, desc, d, LAST)


def ts(b, title, targets, w=12, h=8, unit=None, desc="", bars=False, **extra):
    return b.add("timeseries", title, targets, w, h, unit, desc, BARS if bars else None, None, **extra)


def table(b, title, targets, names, w=12, h=8, desc="", units=None):
    """A table of instant queries merged on their labels; names maps 'Value #A' -> column title."""
    panel = b.add("table", title, [dict(t, instant=True, range=False, format="table") for t in targets], w, h,
                  desc=desc, options={"showHeader": True, "cellHeight": "sm"})
    rename = {"Value #%s" % chr(65 + i): n for i, n in enumerate(names)} if len(targets) > 1 else {"Value": names[0]}
    panel["transformations"] = [{"id": "merge"}, {"id": "organize", "options": {
        "excludeByName": {"Time": True, "__name__": True, "job": True, "instance": True, "octopus_instance": True},
        "renameByName": rename}}]
    for column, unit in (units or {}).items():
        panel["fieldConfig"]["overrides"].append(
            {"matcher": {"id": "byName", "options": column}, "properties": [{"id": "unit", "value": unit}]})
    return panel


def rng(metric, selector):
    return "sum(increase(%s%s[$__range]))" % (metric, selector)


# ---------------------------------------------------------------------------------------------------
# 1. Overview
# ---------------------------------------------------------------------------------------------------

def overview():
    b = Board("octopus-overview", "Octopus Deploy overview", "Health and capacity at a glance.", space_var=False)
    stat(b, "Exporter status", "min(octopus_up%s)" % I, unit=None, thresholds=steps((None, "red"), (1, "green")),
         mappings=[{"type": "value", "options": {"0": {"text": "Down", "color": "red"}, "1": {"text": "Up", "color": "green"}}}])
    stat(b, "Tasks queued", "sum(octopus_tasks%s)" % sel('state="Queued"'), thresholds=steps((None, "green"), (5, "orange"), (20, "red")),
         desc="Includes deployments scheduled for later.")
    stat(b, "Longest current wait", "max(octopus_task_oldest_queued_seconds%s)" % I, unit="s",
         thresholds=steps((None, "green"), (600, "orange"), (1800, "red")))
    b.add("gauge", "Task cap used", [q("sum(octopus_node_running_tasks%s) / sum(octopus_task_cap%s)" % (I, I), instant=True)],
          4, 4, "percentunit", "", dict(PCT, thresholds=BAD_HIGH), LAST)
    stat(b, "Deployment success rate", "%s / %s" % (rng(DEP, sel(OK)), rng(DEP, I)), unit="percentunit",
         thresholds=GOOD_HIGH, desc="Over the dashboard time range.", **PCT)
    b.add("stat", "Octopus version", [q("octopus_server_info%s" % I, "{{version}}", instant=True)], 4, 4,
          options={"textMode": "name", "colorMode": "none", "reduceOptions": {"calcs": ["lastNotNull"]}})
    ts(b, "Queue depth, running tasks and task cap", [
        q("sum(octopus_tasks%s)" % sel('state="Queued"'), "Queued"),
        q("sum(octopus_tasks%s)" % sel('state="Executing"'), "Executing"),
        q("sum(octopus_task_cap%s)" % I, "Task cap")],
        desc="A rising queue while Executing sits at the task cap means Octopus needs more capacity.")
    ts(b, "Longest current wait", [q("max(octopus_task_oldest_queued_seconds%s)" % I, "Oldest queued task")], unit="s")
    ts(b, "Queue wait, 95th percentile", [q("histogram_quantile(0.95, sum by (le, task) (rate(octopus_task_queue_wait_seconds_bucket%s[1h])))" % I, "{{task}}")], unit="s")
    ts(b, "Task duration, 95th percentile", [q("histogram_quantile(0.95, sum by (le, task) (rate(octopus_task_duration_seconds_bucket%s[1h])))" % I, "{{task}}")], unit="s")
    ts(b, "Deployments per day", [q("sum by (state) (increase(%s%s[1d]))" % (DEP, I), "{{state}}")], bars=True, interval="1d")
    b.add("bargauge", "Running tasks per node", [q("octopus_node_running_tasks%s" % I, "{{node}}", instant=True)], 6, 8,
          options={"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})
    b.add("bargauge", "License usage", [q("octopus_license_usage%s / octopus_license_limit%s" % (I, I), "{{limit}}", instant=True)],
          6, 8, "percentunit", "", dict(PCT, thresholds=steps((None, "green"), (0.8, "orange"), (0.9, "red"))),
          {"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})
    return b


# ---------------------------------------------------------------------------------------------------
# 2. Value metrics: overview, trends, velocity, reliability and DORA
# ---------------------------------------------------------------------------------------------------

def value_metrics():
    b = Board("octopus-value-metrics", "Octopus Deploy value metrics",
              "Deployment volume, success, speed and DORA metrics. Mirrors the Value Metrics community dashboard.",
              prod_var=True)
    D = sel(SPACE)
    b.row("Summary for the selected time range")
    stat(b, "Deployments", rng(DEP, D))
    stat(b, "Success rate", "%s / %s" % (rng(DEP, sel(SPACE, OK)), rng(DEP, D)), unit="percentunit", thresholds=GOOD_HIGH, **PCT)
    stat(b, "Deployments per day", "%s / ($__range_s / 86400)" % rng(DEP, D), unit="short", decimals=1)
    stat(b, "Average deployment time", "%s / %s" % (rng("octopus_deployment_duration_seconds_sum", D), rng("octopus_deployment_duration_seconds_count", D)), unit="s")
    stat(b, "Active projects", "count(sum by (space, project) (increase(%s%s[$__range])) > 0)" % (DEP, D),
         desc="Projects with at least one deployment in the time range.")
    stat(b, "Total projects", "sum(octopus_projects%s)" % IS)
    stat(b, "Deployment targets", "sum(octopus_targets%s)" % sel(SPACE, 'disabled="false"'))
    stat(b, "Target health", "sum(octopus_targets%s) / sum(octopus_targets%s)" % (sel(SPACE, 'disabled="false"', 'health="Healthy"'), sel(SPACE, 'disabled="false"')),
         unit="percentunit", thresholds=GOOD_HIGH, **PCT)
    stat(b, "Releases", "sum(octopus_releases%s)" % IS)
    stat(b, "Runbooks", "sum(octopus_runbooks%s)" % IS)
    stat(b, "Deployments, all time", "sum(octopus_deployments_all_time%s)" % IS)
    stat(b, "Active spaces", "count(sum by (space) (increase(%s%s[$__range])) > 0)" % (DEP, I))

    b.row("DORA metrics for production environments")
    P = sel(SPACE, PROD)
    stat(b, "Deployment frequency (per day)", "%s / ($__range_s / 86400)" % rng(DEP, P), w=6, decimals=2,
         desc="Successful and failed deployments to environments matching the Production regex, per day.")
    stat(b, "Lead time for changes (median)",
         "histogram_quantile(0.5, sum by (le) (increase(octopus_deployment_lead_time_seconds_bucket%s[$__range])))" % P, w=6, unit="s",
         desc="Release creation to successful production deployment.")
    stat(b, "Change failure rate", "%s / %s" % (rng(DEP, sel(SPACE, PROD, BAD)), rng(DEP, P)), w=6, unit="percentunit",
         thresholds=steps((None, "green"), (0.15, "orange"), (0.3, "red")), desc="Failed production deployments as a share of all.", **PCT)
    stat(b, "Time to restore (median)",
         "histogram_quantile(0.5, sum by (le) (increase(octopus_deployment_recovery_seconds_bucket%s[$__range])))" % P, w=6, unit="s",
         desc="Failed production deployment to the next successful deployment of the same project and environment.")

    b.row("Trends")
    ts(b, "Deployments per day by result", [q("sum by (state) (increase(%s%s[1d]))" % (DEP, D), "{{state}}")], bars=True, interval="1d")
    ts(b, "Success rate, 7-day rolling", [q("%s / %s" % ("sum(increase(%s%s[7d]))" % (DEP, sel(SPACE, OK)), "sum(increase(%s%s[7d]))" % (DEP, D)), "Success rate")],
       unit="percentunit")
    ts(b, "Deployment time percentiles", [
        q("histogram_quantile(0.5, sum by (le) (rate(octopus_deployment_duration_seconds_bucket%s[1h])))" % D, "p50"),
        q("histogram_quantile(0.9, sum by (le) (rate(octopus_deployment_duration_seconds_bucket%s[1h])))" % D, "p90"),
        q("histogram_quantile(0.95, sum by (le) (rate(octopus_deployment_duration_seconds_bucket%s[1h])))" % D, "p95")], unit="s")
    ts(b, "Failure rate per week", [q("sum(increase(%s%s[1w])) / sum(increase(%s%s[1w]))" % (DEP, sel(SPACE, BAD), DEP, D), "Failure rate")],
       unit="percentunit", interval="1d")
    b.add("piechart", "Success vs failure", [q("sum by (state) (increase(%s%s[$__range]))" % (DEP, D), "{{state}}", instant=True)], 8, 8,
          options={"pieType": "donut", "legend": {"displayMode": "table", "placement": "right", "values": ["value", "percent"]},
                   "reduceOptions": {"calcs": ["lastNotNull"]}})
    b.add("bargauge", "Deployments by space", [q("sum by (space) (increase(%s%s[$__range]))" % (DEP, D), "{{space}}", instant=True)], 8, 8,
          options={"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})
    b.add("bargauge", "Deployments by environment", [q("sum by (environment) (increase(%s%s[$__range]))" % (DEP, D), "{{environment}}", instant=True)], 8, 8,
          options={"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})

    b.row("Environments and projects")
    table(b, "Environments", [
        q("sum by (environment) (increase(%s%s[$__range]))" % (DEP, D)),
        q("sum by (environment) (increase(%s%s[$__range])) / sum by (environment) (increase(%s%s[$__range]))" % (DEP, sel(SPACE, OK), DEP, D)),
        q("histogram_quantile(0.95, sum by (le, environment) (increase(octopus_deployment_duration_seconds_bucket%s[$__range])))" % D),
        q("sum by (environment) (octopus_environment_targets%s)" % IS)],
        ["Deployments", "Success rate", "p95 deployment time", "Targets"], units={"Success rate": "percentunit", "p95 deployment time": "s"})
    table(b, "Projects", [
        q("sum by (space, project) (increase(%s%s[$__range]))" % (DEP, D)),
        q("sum by (space, project) (increase(%s%s[$__range])) / sum by (space, project) (increase(%s%s[$__range]))" % (DEP, sel(SPACE, OK), DEP, D)),
        q("max by (space, project) (octopus_last_deployment_timestamp_seconds%s) * 1000" % IS)],
        ["Deployments", "Success rate", "Last deployment"], units={"Success rate": "percentunit", "Last deployment": "dateTimeFromNow"})
    table(b, "Current release by project and environment", [
        q("max by (space, project, environment, version, state) (octopus_current_release_info%s)" % IS)], ["Current"], w=24,
        desc="The release on each project and environment's dashboard cell, with its last deployment result.")
    return b


# ---------------------------------------------------------------------------------------------------
# 3. Task cap and queue: Task Cap page and Task Timeline
# ---------------------------------------------------------------------------------------------------

def task_cap():
    b = Board("octopus-task-cap", "Octopus Deploy task cap and queue",
              "Concurrency, queueing and node capacity. Mirrors the Task Cap and Task Timeline community dashboards.",
              space_var=False)
    EX = "sum(octopus_tasks%s)" % sel('state="Executing"')
    CAP = "sum(octopus_task_cap%s)" % I
    stat(b, "Executing now", EX)
    stat(b, "Task cap", CAP)
    stat(b, "Queued now", "sum(octopus_tasks%s)" % sel('state="Queued"'), thresholds=steps((None, "green"), (5, "orange"), (20, "red")))
    stat(b, "Peak concurrent tasks", "max_over_time(%s[$__range:1m])" % EX, desc="Highest executing count in the time range.")
    stat(b, "Average utilisation", "avg_over_time((%s / %s)[$__range:1m])" % (EX, CAP), unit="percentunit", thresholds=BAD_HIGH, **PCT)
    stat(b, "Paused for intervention", "sum(octopus_tasks_waiting_for_intervention%s)" % I, thresholds=ANY_ORANGE)
    stat(b, "Time at task cap", "sum_over_time((%s >= bool %s)[$__range:1m]) * 60" % (EX, CAP), unit="s",
         desc="Total time in the range with every task slot in use.")
    stat(b, "Time near task cap", "sum_over_time((%s >= bool (0.8 * %s))[$__range:1m]) * 60" % (EX, CAP), unit="s",
         desc="Total time in the range with 80% or more of the task slots in use.")
    stat(b, "Longest current wait", "max(octopus_task_oldest_queued_seconds%s)" % I, unit="s", thresholds=steps((None, "green"), (1800, "orange"), (7200, "red")))
    stat(b, "Longest wait in range", "max_over_time(max(octopus_task_oldest_queued_seconds%s)[$__range:1m])" % I, unit="s")
    stat(b, "Queue wait, p95 in range", "histogram_quantile(0.95, sum by (le) (increase(octopus_task_queue_wait_seconds_bucket%s[$__range])))" % I, unit="s")
    stat(b, "Tasks completed in range", rng("octopus_tasks_completed_total", I))
    ts(b, "Concurrent tasks vs task cap", [q(EX, "Executing"), q(CAP, "Task cap"), q("sum(octopus_tasks%s)" % sel('state="Queued"'), "Queued")], w=24,
       desc="Hold the Executing line under the cap; a queue that grows while Executing is flat at the cap means work is waiting for a slot.")
    ts(b, "Task cap utilisation", [q("%s / %s" % (EX, CAP), "Utilisation")], unit="percentunit")
    ts(b, "Longest current wait", [q("max(octopus_task_oldest_queued_seconds%s)" % I, "Oldest queued task")], unit="s")
    ts(b, "Queue wait p95 by task type", [q("histogram_quantile(0.95, sum by (le, task) (rate(octopus_task_queue_wait_seconds_bucket%s[1h])))" % I, "{{task}}")], unit="s")
    ts(b, "Task run time p95 by task type", [q("histogram_quantile(0.95, sum by (le, task) (rate(octopus_task_duration_seconds_bucket%s[1h])))" % I, "{{task}}")], unit="s")
    ts(b, "Tasks completed per hour by type", [q("sum by (task) (increase(octopus_tasks_completed_total%s[1h]))" % I, "{{task}}")], bars=True, interval="1h")
    ts(b, "Queued and executing tasks by space", [q("sum by (space, state) (octopus_space_tasks%s)" % I, "{{space}} {{state}}")])
    b.add("bargauge", "Task volume by space", [q("sum by (space) (increase(octopus_tasks_completed_total%s[$__range]))" % I, "{{space}}", instant=True)], 12, 8,
          options={"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})
    table(b, "Deployments and runbook runs by project", [
        q("sum by (space, project) (increase(%s%s[$__range]))" % (DEP, I)),
        q("sum by (space, project) (increase(%s%s[$__range]))" % (DEP, sel(BAD))),
        q("sum by (space, project) (increase(octopus_runbook_runs_completed_total%s[$__range]))" % I),
        q("sum by (space, project) (increase(octopus_runbook_runs_completed_total%s[$__range]))" % sel(BAD))],
        ["Deployments", "Failed deployments", "Runbook runs", "Failed runbook runs"],
        desc="Mirrors the project panel of the Task Timeline community dashboard.")
    table(b, "Server nodes", [q("octopus_node_running_tasks%s" % I), q("octopus_node_task_cap%s" % I), q("octopus_node_offline%s" % I), q("octopus_node_maintenance_mode%s" % I)],
          ["Running tasks", "Task cap", "Offline", "Maintenance mode"])
    return b


# ---------------------------------------------------------------------------------------------------
# 4. Interventions and compliance
# ---------------------------------------------------------------------------------------------------

def interventions():
    b = Board("octopus-interventions", "Octopus Deploy interventions and compliance",
              "What is blocking deployments, and how long people take to unblock them. Mirrors the Interventions community dashboard.")
    W = "octopus_interruption_wait_seconds"
    stat(b, "Awaiting action", "sum(octopus_interruptions_pending%s)" % IS, thresholds=ANY_ORANGE, desc="Pending manual interventions and guided failures.")
    stat(b, "Oldest pending", "max(octopus_interruption_oldest_pending_seconds%s)" % IS, unit="s", thresholds=steps((None, "green"), (3600, "orange"), (14400, "red")))
    stat(b, "Awaiting approval", "sum(octopus_tasks_awaiting_approval%s)" % IS, thresholds=ANY_ORANGE, desc="Queued tasks held by an approval or ITSM change request.")
    stat(b, "Blocked by defects", "sum(octopus_releases_with_unresolved_defects%s)" % IS, thresholds=ANY_RED, desc="Releases with an unresolved defect.")
    stat(b, "Compliance blocks", "sum(octopus_compliance_policy_blocks%s)" % IS, thresholds=ANY_RED, desc="Deployments blocked by a compliance policy in the exporter's lookback window (90 days by default).")
    stat(b, "Deployment freezes", "sum(octopus_deployment_freezes%s)" % sel('status="active"'), thresholds=ANY_ORANGE, desc="Freezes in effect now.")
    stat(b, "Upcoming freezes", "sum(octopus_deployment_freezes%s)" % sel('status="upcoming"'))
    stat(b, "Resolved in range", rng(W + "_count", IS))
    stat(b, "Average time to resolve", "%s / %s" % (rng(W + "_sum", IS), rng(W + "_count", IS)), unit="s")
    stat(b, "Median time to resolve", "histogram_quantile(0.5, sum by (le) (increase(%s_bucket%s[$__range])))" % (W, IS), unit="s")
    stat(b, "Slowest 10% (p90)", "histogram_quantile(0.9, sum by (le) (increase(%s_bucket%s[$__range])))" % (W, IS), unit="s")
    stat(b, "Paused for intervention", "sum(octopus_tasks_waiting_for_intervention%s)" % I, desc="Executing tasks paused right now (all spaces).")
    ts(b, "Pending interventions by type", [q("sum by (type) (octopus_interruptions_pending%s)" % IS, "{{type}}")])
    ts(b, "Blockers over time", [
        q("sum(octopus_tasks_awaiting_approval%s)" % IS, "Awaiting approval"),
        q("sum(octopus_releases_with_unresolved_defects%s)" % IS, "Blocked by defects"),
        q("sum(octopus_deployment_freezes%s)" % sel('status="active"'), "Active freezes")])
    ts(b, "Average time to resolve, by week", [q("sum(increase(%s_sum%s[1w])) / sum(increase(%s_count%s[1w]))" % (W, IS, W, IS), "Average")], unit="s", interval="1d")
    ts(b, "Interventions resolved per day by type", [q("sum by (type) (increase(%s_count%s[1d]))" % (W, IS), "{{type}}")], bars=True, interval="1d")
    table(b, "Pending by space", [q("sum by (space, type) (octopus_interruptions_pending%s)" % IS), q("max by (space) (octopus_interruption_oldest_pending_seconds%s)" % IS)],
          ["Pending", "Oldest pending"], units={"Oldest pending": "s"})
    table(b, "Blockers by space", [q("sum by (space) (octopus_tasks_awaiting_approval%s)" % IS), q("sum by (space) (octopus_releases_with_unresolved_defects%s)" % IS),
                                   q("sum by (space) (octopus_compliance_policy_blocks%s)" % IS)],
          ["Awaiting approval", "Blocked by defects", "Compliance blocks"])
    return b


# ---------------------------------------------------------------------------------------------------
# 5. Infrastructure and agents: Targets / Target Agent Versions / Infrastructure
# ---------------------------------------------------------------------------------------------------

def infrastructure():
    b = Board("octopus-infrastructure", "Octopus Deploy infrastructure and agents",
              "Deployment targets, workers and agent versions. Mirrors the Targets, Target Agent Versions and Infrastructure community dashboards.")
    T = "octopus_targets"
    EN = sel(SPACE, 'disabled="false"')
    A = "octopus_agent_versions"
    stat(b, "Deployment targets", "sum(%s%s)" % (T, EN))
    stat(b, "Healthy", "sum(%s%s) / sum(%s%s)" % (T, sel(SPACE, 'disabled="false"', 'health=~"Healthy|HasWarnings|HealthyWithWarnings"'), T, EN),
         unit="percentunit", thresholds=GOOD_HIGH, **PCT)
    stat(b, "Needs attention", "sum(%s%s) or vector(0)" % (T, sel(SPACE, 'disabled="false"', 'health=~"Unhealthy|Unavailable"')), thresholds=ANY_RED)
    stat(b, "Disabled", "sum(%s%s) or vector(0)" % (T, sel(SPACE, 'disabled="true"')))
    stat(b, "Workers", "sum(octopus_workers%s)" % sel(SPACE, 'disabled="false"'))
    stat(b, "Workers needing attention", "sum(octopus_workers%s) or vector(0)" % sel(SPACE, 'disabled="false"', 'health=~"Unhealthy|Unavailable"'), thresholds=ANY_RED)
    stat(b, "Agents up to date", "sum(%s%s) / sum(%s%s)" % (A, sel(SPACE, 'upgrade="current"'), A, IS), unit="percentunit", thresholds=GOOD_HIGH, **PCT)
    stat(b, "Upgrade suggested", "sum(%s%s) or vector(0)" % (A, sel(SPACE, 'upgrade="suggested"')), thresholds=ANY_ORANGE)
    stat(b, "Upgrade required", "sum(%s%s) or vector(0)" % (A, sel(SPACE, 'upgrade="required"')), thresholds=ANY_RED)
    stat(b, "Tentacles", "sum(%s%s) or vector(0)" % (A, sel(SPACE, 'style=~"TentacleActive|TentaclePassive"')))
    stat(b, "Kubernetes agents", "sum(%s%s) or vector(0)" % (A, sel(SPACE, 'style="KubernetesTentacle"')))
    stat(b, "Distinct agent versions", "count(count by (version) (%s%s))" % (A, IS))
    b.add("piechart", "Targets by health", [q("sum by (health) (%s%s)" % (T, EN), "{{health}}", instant=True)], 8, 8,
          options={"pieType": "donut", "legend": {"displayMode": "table", "placement": "right", "values": ["value"]}, "reduceOptions": {"calcs": ["lastNotNull"]}})
    b.add("bargauge", "Targets by communication style", [q("sum by (style) (%s%s)" % (T, EN), "{{style}}", instant=True)], 8, 8,
          options={"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})
    b.add("bargauge", "Agents by major version", [q("sum by (major) (%s%s)" % (A, IS), "v{{major}}", instant=True)], 8, 8,
          options={"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})
    ts(b, "Target health over time", [q("sum by (health) (%s%s)" % (T, EN), "{{health}}")], w=24)
    table(b, "Targets by environment and health", [q("sum by (space, environment, health) (octopus_environment_targets%s)" % IS)], ["Targets"])
    table(b, "Agent versions", [q("sum by (space, kind, style, version, upgrade) (%s%s)" % (A, IS))], ["Agents"])
    table(b, "Workers by pool", [q("sum by (space, pool, health, disabled) (octopus_workers%s)" % IS)], ["Workers"])
    table(b, "Targets by tag (role)", [q("sum by (space, role, health) (octopus_role_targets%s)" % IS)], ["Targets"])
    return b


# ---------------------------------------------------------------------------------------------------
# 6. Tenants
# ---------------------------------------------------------------------------------------------------

def tenants():
    b = Board("octopus-tenants", "Octopus Deploy tenants",
              "Deployment activity and results per tenant. Mirrors the Tenants community dashboard.")
    TD = "octopus_tenant_deployments_completed_total"
    stat(b, "Tenants", "sum(octopus_tenants%s)" % IS)
    stat(b, "Tenants deployed to", "count(sum by (space, tenant) (increase(%s%s[$__range])) > 0) or vector(0)" % (TD, IS))
    stat(b, "Tenants with failures", "count(sum by (space, tenant) (increase(%s%s[$__range])) > 0) or vector(0)" % (TD, sel(SPACE, 'state=~"Failed|TimedOut|Canceled"')), thresholds=ANY_RED)
    stat(b, "Needs attention", "sum(octopus_tenant_status%s)" % sel(SPACE, 'status="needs_attention"'), thresholds=ANY_RED,
         desc="Tenants whose latest deployment failed or timed out.")
    stat(b, "Never deployed", "sum(octopus_tenant_status%s)" % sel(SPACE, 'status="never_deployed"'), thresholds=ANY_ORANGE,
         desc="Tenants connected to a project but with nothing deployed yet.")
    stat(b, "Not connected", "sum(octopus_tenant_status%s)" % sel(SPACE, 'status="not_connected"'),
         desc="Tenants with no project or environment connections.")
    stat(b, "Tenanted deployments", rng(TD, IS))
    stat(b, "Tenant success rate", "%s / %s" % (rng(TD, sel(SPACE, OK)), rng(TD, IS)), unit="percentunit", thresholds=GOOD_HIGH, **PCT)
    stat(b, "Deployments per tenant per week", "%s / count(sum by (space, tenant) (increase(%s%s[$__range])) > 0) / ($__range_s / 604800)" % (rng(TD, IS), TD, IS), decimals=1)
    ts(b, "Tenanted deployments per day by result", [q("sum by (state) (increase(%s%s[1d]))" % (TD, IS), "{{state}}")], bars=True, interval="1d")
    ts(b, "Busiest 10 tenants, deployments per day", [q("topk(10, sum by (tenant) (increase(%s%s[1d])))" % (TD, IS), "{{tenant}}")], interval="1d")
    table(b, "Tenants", [
        q("sum by (space, tenant) (increase(%s%s[$__range]))" % (TD, IS)),
        q("sum by (space, tenant) (increase(%s%s[$__range])) or (sum by (space, tenant) (increase(%s%s[$__range])) * 0)" % (TD, sel(SPACE, 'state=~"Failed|TimedOut|Canceled"'), TD, IS)),
        q("sum by (space, tenant) (increase(%s%s[$__range])) / sum by (space, tenant) (increase(%s%s[$__range]))" % (TD, sel(SPACE, OK), TD, IS))],
        ["Deployments", "Failed", "Success rate"], w=24, units={"Success rate": "percentunit"})
    return b


# ---------------------------------------------------------------------------------------------------
# 7. License
# ---------------------------------------------------------------------------------------------------

def license_board():
    b = Board("octopus-license", "Octopus Deploy license",
              "License usage, headroom and a 30-day forecast. Mirrors the license card on the Value Metrics community dashboard.",
              space_var=False)
    stat(b, "License compliant", "min(octopus_license_compliant%s)" % I, w=6, thresholds=steps((None, "red"), (1, "green")),
         mappings=[{"type": "value", "options": {"0": {"text": "No", "color": "red"}, "1": {"text": "Yes", "color": "green"}}}])
    stat(b, "Days to expiry", "min(octopus_license_days_to_expiry%s)" % I, w=6, thresholds=steps((None, "red"), (30, "orange"), (90, "green")))
    stat(b, "Projects used", "max(octopus_license_usage%s)" % sel('limit=~"(?i).*project.*"'), w=4)
    stat(b, "Tenants used", "max(octopus_license_usage%s)" % sel('limit=~"(?i).*tenant.*"'), w=4)
    stat(b, "Targets used", "max(octopus_license_usage%s)" % sel('limit=~"(?i).*(target|machine).*"'), w=4)
    b.add("bargauge", "Usage against licensed limit", [q("octopus_license_usage%s / octopus_license_limit%s" % (I, I), "{{limit}}", instant=True)], 12, 8,
          "percentunit", "", dict(PCT, thresholds=steps((None, "green"), (0.8, "orange"), (0.9, "red"))),
          {"orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"]}})
    table(b, "Limits", [q("octopus_license_usage%s" % I), q("octopus_license_limit%s" % I), q("octopus_license_effective_limit%s" % I),
                        q("predict_linear(octopus_license_usage%s[14d], 30 * 86400)" % I)],
          ["Used", "Licensed", "Including grace", "Forecast in 30 days"])
    ts(b, "Usage and limit over time", [q("octopus_license_usage%s" % I, "{{limit}} used"), q("octopus_license_limit%s" % I, "{{limit}} limit")], w=24,
       desc="The forecast column uses the last 14 days' growth rate.")
    return b


def main():
    os.makedirs(OUT, exist_ok=True)
    for board in (overview(), value_metrics(), task_cap(), interventions(), infrastructure(), tenants(), license_board()):
        path = os.path.join(OUT, board.uid + ".json")
        with open(path, "w") as f:
            json.dump(board.json(), f, indent=1)
            f.write("\n")
        print("wrote", path, "-", len([p for p in board.panels if p["type"] != "row"]), "panels")


if __name__ == "__main__":
    main()
