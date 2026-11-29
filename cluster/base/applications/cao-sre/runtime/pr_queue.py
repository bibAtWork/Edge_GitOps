#!/usr/bin/env python3
"""Select one fresh, completed CAO RCA for the isolated PR Job."""

import json
import hashlib
import os
import shutil
import sys
import time
from pathlib import Path

from pr_gate import validate

QUEUE = Path(os.environ.get("CAO_PR_QUEUE", "/queue"))
HANDOFFS = Path(os.environ.get("CAO_PR_HANDOFFS", "/handoffs"))
REPORTS = Path(os.environ.get("CAO_PR_REPORTS", "/reports"))
STATE = Path(os.environ.get("CAO_PR_STATE", "/pr-state"))
OUTPUT = Path(os.environ.get("CAO_PR_OUTPUT", "/handoff"))
ACTIVATED_AFTER = 1795957200  # 2026-11-29 13:00 UTC; never replay older incidents.


def candidates(now=None):
    now = int(time.time() if now is None else now)
    for path in sorted(QUEUE.glob("*.json"), reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            incident = record["incident_id"]
            completed = record["completed_at"]
            marker = STATE / f"{incident}.json"
            previous = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else {}
            if (path.stem != incident or record.get("state") != "completed"
                    or not isinstance(completed, int) or completed < ACTIVATED_AFTER
                    or not 0 <= now - completed <= 24 * 3600
                    or (marker.exists() and (previous.get("state") != "retry"
                                      or previous.get("attempts", 3) >= 3
                                      or now < previous.get("next_retry_at", now + 1)))):
                continue
            handoff_path = HANDOFFS / f"{incident}-rca.json"
            handoff = validate(handoff_path, REPORTS)
            if handoff["incident_id"] != incident:
                continue
            yield incident, handoff_path, REPORTS / Path(handoff["report_path"]).name
        except (KeyError, OSError, ValueError, TypeError, json.JSONDecodeError):
            continue


def select():
    selected = next(candidates(), None)
    if selected is None:
        return False
    incident, handoff_path, report_path = selected
    OUTPUT.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(handoff_path, OUTPUT / "rca.json")
    shutil.copyfile(report_path, OUTPUT / "rca-report.md")
    (OUTPUT / "incident-id").write_text(incident + "\n", encoding="utf-8")
    return True


def record_pr(incident, repo, response, agent=None):
    expected = ("bibAtWork/real-estate-screener" if incident.startswith("screener-")
                else "bibAtWork/Edge_GitOps" if incident.startswith("infra-") else None)
    if repo != expected:
        raise ValueError("PR target does not match incident scope")
    handoff = validate(HANDOFFS / f"{incident}-rca.json", REPORTS)
    if handoff["incident_id"] != incident:
        raise ValueError("PR handoff mismatch")
    prs = json.loads(response)
    if len(prs) != 1 or not str(prs[0].get("url", "")).startswith(
            f"https://github.com/{repo}/pull/"):
        raise ValueError("Expected exactly one open PR for incident branch")
    entry = {"incident_id": incident, "repo": repo, "number": prs[0]["number"],
             "url": prs[0]["url"], "head_oid": prs[0]["headRefOid"],
             "handoff_sha256": hashlib.sha256((HANDOFFS / f"{incident}-rca.json").read_bytes()).hexdigest(),
             "agent_tests_passed": bool(agent and agent.get("tests_passed") is True),
             "agent_fix_confidence": agent.get("fix_confidence", 0) if agent else 0,
             "state": "open"}
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / f"{incident}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    print(entry["url"])


def mark(incident, state, now=None):
    if state not in ("retry", "no_patch", "unsupported_patch"):
        raise ValueError("Invalid PR marker state")
    handoff = validate(HANDOFFS / f"{incident}-rca.json", REPORTS)
    if handoff["incident_id"] != incident:
        raise ValueError("PR marker incident mismatch")
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / f"{incident}.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    timestamp = int(time.time() if now is None else now)
    attempts = previous.get("attempts", 0) + 1 if state == "retry" else previous.get("attempts", 0)
    entry = {"incident_id": incident, "state": state, "attempts": attempts,
             "next_retry_at": timestamp + 3600 if state == "retry" else 0}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--attempt"]:
            mark(sys.argv[2], "retry")
        else:
            sys.exit(0 if select() else 3)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"PR selection failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
