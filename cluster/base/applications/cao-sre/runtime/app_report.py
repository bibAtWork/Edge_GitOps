#!/usr/bin/env python3
"""Once a week, write how the screener apps were used and what failed in them.

Every figure comes from a fixed query. No agent takes part, and no log text is
copied: an error appears as its type or code and how often it occurred.
"""

import argparse
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import urlopen

import github_app
import lesson_dashboard as board

TITLE = "Screener apps weekly report"
# An application is its namespace.
APPS = (("Immo-screener", "real-estate-screener"), ("Value-screener", "value-screener"))
METRICS = os.environ.get("REPORT_METRICS_URL",
                         "http://vmsingle-vmstack-victoria-metrics-k8s-stack.monitoring.svc:8428")
LOGS = os.environ.get("REPORT_LOGS_URL",
                      "http://vlsingle-vmstack-victoria-metrics-k8s-stack.monitoring.svc:9428")
WEEK = 7 * 86400
DATABASE_CONTAINERS = ("postgres", "plugin-barman-cloud", "bootstrap-instance", "bootstrap-controller")
# The codes seen so far, in words. Any other appears as its code.
SQLSTATE = {"23505": "duplicate key", "25006": "write in a read-only session",
            "3D000": "database does not exist", "42883": "unknown function",
            "42P01": "query of a table that does not exist", "53300": "too many connections",
            "57014": "query cancelled", "57P01": "connection closed by a restart",
            "57P03": "database starting or stopping"}


def metric(query, at):
    """The series of an instant query: labels and value."""
    url = f"{METRICS}/api/v1/query?{urlencode({'query': query, 'time': at})}"
    with urlopen(url, timeout=30) as response:
        result = json.load(response)["data"]["result"]
    return [(item["metric"], float(item["value"][1])) for item in result]


def logs(query, start, end):
    """The rows of a LogsQL statistics query."""
    url = f"{LOGS}/select/logsql/query?{urlencode({'query': query, 'start': start, 'end': end})}"
    with urlopen(url, timeout=60) as response:
        return [json.loads(line) for line in response.read().decode("utf-8").splitlines() if line]


def _one(series):
    value = series[0][1] if series else None
    return None if value is None or value != value else value


def figures(namespace, end, query):
    """One application's numbers for the week that ends at `end`."""
    route = f'envoy_cluster_name=~"httproute/{namespace}/.*"'
    requests = query("sum by (envoy_response_code_class) "
                     f"(increase(envoy_cluster_upstream_rq_xx{{{route}}}[7d]))", end)
    classes = {labels.get("envoy_response_code_class"): value for labels, value in requests}
    created = (f"time() - max by (namespace, job_name) "
               f'(last_over_time(kube_job_created{{namespace="{namespace}"}}[7d])) < {WEEK}')
    failed = query("max by (namespace, job_name) (max_over_time("
                   f'kube_job_status_failed{{namespace="{namespace}", reason!=""}}[7d]) > 0) '
                   f"and on (namespace, job_name) ({created})", end)
    broken = query("count_over_time((max by (target, signal) "
                   f'(homelab:broken{{namespace="{namespace}"}}))[7d:1m])', end)
    return {
        "requests": sum(classes.values()) if classes else None,
        "server_errors": classes.get("5", 0) if classes else None,
        "refused": classes.get("4", 0) if classes else None,
        "p95_ms": _one(query("histogram_quantile(0.95, sum by (le) "
                             f"(increase(envoy_cluster_upstream_rq_time_bucket{{{route}}}[7d])))", end)),
        "check": _one(query(f'avg_over_time(probe_success{{target_namespace="{namespace}"}}[7d])', end)),
        "jobs": _one(query(f"count({created})", end)) or 0,
        "failed": sorted(labels["job_name"] for labels, _ in failed),
        "restarts": _one(query("sum(increase(kube_pod_container_status_restarts_total"
                               f'{{namespace="{namespace}"}}[7d]))', end)) or 0,
        "broken": {(re.sub(r"(-[a-z0-9]{6,10}-[a-z0-9]{5}|-[0-9]{6,}(-[a-z0-9]{5})?)$", "",
                           labels.get("target", "")), labels.get("signal", "")): value
                   for labels, value in broken},
    }


def errors(namespace, start, end, search):
    """How often each kind of error was logged: (where, kind) to count."""
    containers = ", ".join(DATABASE_CONTAINERS)
    source = (f'log.file.path:~"pods/{namespace}_" '
              '| extract "pods/<space>_<pod>_<uid>/<container>/" from log.file.path ')
    application = source + f"| filter -container:in({containers}) "
    exceptions = search(
        application + "| extract_regexp `^(?:[A-Za-z_]\\w*\\.)*(?P<kind>[A-Z]\\w*(?:Error|Exception))\\b` "
        "from _msg | filter kind:* | stats by (container, kind) count() n", start, end)
    levels = search(
        application + '| filter _msg:~`Traceback|\\bERROR\\b|\\bCRITICAL\\b|"level":\\s*"(error|critical|fatal)"` '
        "| stats by (container) count() n", start, end)
    database = search(
        source + '| filter container:=postgres _msg:~`"error_severity":"(ERROR|FATAL|PANIC)"` '
        '| extract_regexp `"sql_state_code":"(?P<kind>[0-9A-Z]{5})"` from _msg '
        "| stats by (kind) count() n", start, end)
    found = {(row["container"], row["kind"]): int(row["n"]) for row in exceptions}
    found.update({(row["container"], "lines at level error"): int(row["n"]) for row in levels})
    found.update({("database", SQLSTATE.get(row.get("kind", ""), f"code {row.get('kind') or 'unknown'}")):
                  int(row["n"]) for row in database})
    return {key: count for key, count in found.items() if count}


def collect(end, query=metric, search=logs):
    return {name: {"now": figures(namespace, end, query), "before": figures(namespace, end - WEEK, query),
                   "errors": errors(namespace, end - WEEK, end, search),
                   "errors_before": errors(namespace, end - 2 * WEEK, end - WEEK, search)}
            for name, namespace in APPS}


def _count(value):
    return "-" if value is None else f"{round(value):,}"


def _milliseconds(value):
    return "-" if value is None else f"{value:,.0f} ms"


def _share(value):
    # Rounded down, so that anything short of every check passing never reads as 100%.
    return "-" if value is None else f"{int(value * 1000) / 10:.1f}%"


ROWS = (("Page requests", "requests", _count), ("Server errors (5xx)", "server_errors", _count),
        ("Refused requests (4xx)", "refused", _count), ("95% answered within", "p95_ms", _milliseconds),
        ("Function check passing", "check", _share), ("Jobs started", "jobs", _count),
        ("Jobs failed", "failed", lambda names: _count(len(names))),
        ("Container restarts", "restarts", _count))


def marker(end):
    year, week, _ = datetime.fromtimestamp(end, timezone.utc).isocalendar()
    return f"<!-- app-report:{year}-W{week:02d} -->"


def _safe(value):
    return " ".join(re.sub(r"[^A-Za-z0-9._ -]", " ", str(value)).split())[:60]


def render(data, end):
    day = datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    names = list(data)
    text = (f"{marker(end)}\n## Seven days to {day}\n\nIn brackets: the seven days before.\n\n"
            f"| | {' | '.join(names)} |\n|---|{'---|' * len(names)}\n")
    for label, key, show in ROWS:
        cells = [f"{show(data[name]['now'][key])} ({show(data[name]['before'][key])})" for name in names]
        text += f"| {label} | {' | '.join(cells)} |\n"

    trouble = []
    for name in names:
        now = data[name]["now"]
        for job in now["failed"]:
            trouble.append(f"- {name}: job `{_safe(job)}` failed")
        for (target, signal), minutes in sorted(now["broken"].items()):
            if signal != "job-failed":
                trouble.append(f"- {name}: `{_safe(target)}` was {_safe(signal)} for {minutes:.0f} minutes")
    text += "\n### Failed or broken\n\n" + ("\n".join(trouble[:25]) if trouble else "Nothing.") + "\n"

    rows = []
    for name in names:
        current, previous = data[name]["errors"], data[name]["errors_before"]
        for (where, kind), count in sorted(current.items(), key=lambda item: (item[0] in previous, -item[1])):
            new = "" if (where, kind) in previous else " **new**"
            rows.append(f"| {name} | {_safe(where)} | {_safe(kind)}{new} | {count:,} "
                        f"| {previous.get((where, kind), 0):,} |")
    text += "\n### Errors in the logs\n\n"
    if not rows:
        return text + "None.\n"
    return (text + "| App | Where | Kind | This week | Week before |\n|---|---|---|---|---|\n"
            + "\n".join(rows[:30]) + "\n")


def publish(dashboard, app, text, end):
    """Comment the report on its issue, once per week. Returns what happened."""
    issue = dashboard.find(app)
    if not issue:
        number, _ = dashboard.create("One comment a week: how Immo-screener and Value-screener were "
                                     "used and what failed in them. Every figure comes from a fixed "
                                     "query; no agent writes here.")
        issue = dashboard.read(number)
    if any(marker(end) in body for body in dashboard.comments(issue["number"])):
        return f"this week is already reported on issue {issue['number']}"
    dashboard.comment(issue["id"], text)
    return f"reported on issue {issue['number']}"


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--preview", action="store_true", help="print the report, change nothing")
    options = parser.parse_args(arguments)
    end = int(time.time())
    text = render(collect(end), end)
    if options.preview:
        print(text)
        return 0
    installation = github_app.installation([board.REPOSITORY])
    if not installation:
        print("No GitHub App is mounted")
        return 1
    dashboard = board.Dashboard(board.graphql_client(installation.token), title=TITLE)
    print(publish(dashboard, installation.slug, text, end))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
