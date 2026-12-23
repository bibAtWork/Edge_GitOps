#!/usr/bin/env python3
"""Low-cardinality metrics for the deterministic SRE gate and durable queue."""

import json
import os
from collections import Counter
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

QUEUE = Path(os.environ.get("CAO_CREW_QUEUE", "/home/cao/crew-queue"))
GATE_STATUS = Path(os.environ.get("CAO_GATE_STATUS", "/home/cao/gate-status.json"))
INFRA_STATUS = Path(os.environ.get("CAO_INFRA_GATE_STATUS", "/home/cao/infra-gate-status.json"))
FREDY_STATUS = Path(os.environ.get("CAO_FREDY_STATUS", "/home/cao/fredy-review/status.json"))
STATES = ("queued", "running", "waiting", "completed", "needs_review")
RECOVERY = Path(os.environ.get("CAO_RECOVERY_DIR", "/home/cao/recovery"))
VERIFICATIONS = ("pending", "recovered", "recurred", "durable")


def verification_counts():
    """Count confirmed RCA causes by what later observations showed."""
    counts = Counter()
    for path in RECOVERY.glob("*.json"):
        kind = path.name.split("-", 1)[0]
        if kind not in ("screener", "infra"):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        status = record.get("status") or ("recovered" if record.get("recovered") else "pending")
        if status in VERIFICATIONS:
            counts[(kind, status)] += 1
    return counts


def fredy_lines():
    """The daily upstream review, once it has run. Before its first run there is nothing to report,
    and an alert on a missing series would fire for the day it takes to arrive."""
    try:
        status = json.loads(FREDY_STATUS.read_text(encoding="utf-8"))
        failures = int(status["failures"])
    except (OSError, ValueError, KeyError, TypeError):
        return []
    lines = [
        "# HELP cao_sre_fredy_review_consecutive_failures Daily Fredy review gate runs that failed in a row.",
        "# TYPE cao_sre_fredy_review_consecutive_failures gauge",
        f"cao_sre_fredy_review_consecutive_failures {failures}",
    ]
    if status.get("last_success"):
        lines.extend((
            "# HELP cao_sre_fredy_review_last_success_timestamp_seconds Last successful Fredy review gate run.",
            "# TYPE cao_sre_fredy_review_last_success_timestamp_seconds gauge",
            f"cao_sre_fredy_review_last_success_timestamp_seconds {int(status['last_success'])}",
        ))
    return lines


def snapshot():
    counts = Counter()
    latest_completion = 0
    for path in QUEUE.glob("*.json"):
        if not path.name.startswith(("screener-", "infra-")):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        state = record.get("state")
        if state in STATES:
            counts[state] += 1
        if state == "completed":
            latest_completion = max(latest_completion, int(record.get("completed_at") or 0))
    try:
        gate = json.loads(GATE_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        gate = {}
    try:
        infra = json.loads(INFRA_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        infra = {}
    lines = [
        "# HELP cao_sre_gate_last_success_timestamp_seconds Last successful gate observation.",
        "# TYPE cao_sre_gate_last_success_timestamp_seconds gauge",
        f"cao_sre_gate_last_success_timestamp_seconds {int(gate.get('last_success') or 0)}",
        "# HELP cao_sre_gate_last_attempt_timestamp_seconds Last gate observation attempt.",
        "# TYPE cao_sre_gate_last_attempt_timestamp_seconds gauge",
        f"cao_sre_gate_last_attempt_timestamp_seconds {int(gate.get('last_attempt') or 0)}",
        "# HELP cao_sre_infra_gate_last_success_timestamp_seconds Last successful infrastructure gate observation.",
        "# TYPE cao_sre_infra_gate_last_success_timestamp_seconds gauge",
        f"cao_sre_infra_gate_last_success_timestamp_seconds {int(infra.get('last_success') or 0)}",
        "# HELP cao_sre_crew_records Number of durable incident records by state.",
        "# TYPE cao_sre_crew_records gauge",
    ]
    lines.extend(f'cao_sre_crew_records{{state="{state}"}} {counts[state]}' for state in STATES)
    lines.extend((
        "# HELP cao_sre_crew_last_completion_timestamp_seconds Last successful crew completion.",
        "# TYPE cao_sre_crew_last_completion_timestamp_seconds gauge",
        f"cao_sre_crew_last_completion_timestamp_seconds {latest_completion}",
    ))
    lines.extend(fredy_lines())
    verified = verification_counts()
    lines.extend((
        "# HELP cao_sre_rca_verifications Confirmed RCA causes by later observed outcome.",
        "# TYPE cao_sre_rca_verifications gauge",
    ))
    lines.extend(f'cao_sre_rca_verifications{{crew="{kind}",status="{status}"}} {verified[(kind, status)]}'
                 for kind in ("screener", "infra") for status in VERIFICATIONS)
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        data = snapshot().encode("ascii")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format, *_args):
        pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 9890), Handler).serve_forever()
