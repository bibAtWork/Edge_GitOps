#!/usr/bin/env python3
"""Merge only bounded private screener PRs after deterministic CI gates."""

import json
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

from pr_gate import validate

REPO = "bibAtWork/real-estate-screener"
STATE = Path(os.environ.get("CAO_PR_STATE", "/pr-state"))
HANDOFFS = Path(os.environ.get("CAO_PR_HANDOFFS", "/handoffs"))
REPORTS = Path(os.environ.get("CAO_PR_REPORTS", "/reports"))
ALLOWED = ("src/", "test/", "web/")
SENSITIVE = re.compile(r"(^|[/._-])(auth|oauth|oidc|login|rbac|security|secret|permission|config)([/._-]|$)", re.I)


def command(*args):
    result = subprocess.run(("gh", *args), capture_output=True, text=True, timeout=45, check=False)
    if result.returncode:
        raise RuntimeError(f"GitHub command failed: {args[:3]}")
    return result.stdout


def safe_change(files):
    return (bool(files) and len(files) <= 3
            and sum(f.get("additions", 0) + f.get("deletions", 0) for f in files) <= 120
            and all(f.get("status") != "removed" and
                    isinstance(f.get("filename"), str) and
                    isinstance(f.get("patch"), str) and
                    f["filename"].startswith(ALLOWED) and
                    not SENSITIVE.search(f["filename"]) and
                    ".." not in Path(f["filename"]).parts for f in files))


def ready(record, handoff, pr, files):
    hypotheses = handoff.get("hypotheses") or []
    confidence = hypotheses[0].get("confidence") if hypotheses and isinstance(hypotheses[0], dict) else None
    checks = pr.get("statusCheckRollup") or []
    passed = {item.get("name") for item in checks if item.get("conclusion") == "SUCCESS"}
    return (record.get("repo") == REPO and record.get("number") == pr.get("number")
            and record.get("agent_tests_passed") is True
            and isinstance(record.get("agent_fix_confidence"), (int, float))
            and record["agent_fix_confidence"] >= 0.95
            and pr.get("state") == "OPEN" and pr.get("mergeable") == "MERGEABLE"
            and pr.get("headRefName") == f"cao-sre/{handoff['incident_id']}"
            and pr.get("baseRefName") == "main"
            and pr.get("headRefOid") == record.get("head_oid")
            and isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
            and confidence >= 0.95 and {"tests / test", "container"} <= passed
            and all(item.get("status") == "COMPLETED" for item in checks)
            and all(item.get("conclusion") in ("SUCCESS", "SKIPPED") for item in checks)
            and safe_change(files))


def reconcile():
    for path in sorted(STATE.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("state") not in ("open", "ready") or record.get("repo") != REPO:
                continue
            incident = record["incident_id"]
            if path.stem != incident:
                continue
            handoff_path = HANDOFFS / f"{incident}-rca.json"
            if hashlib.sha256(handoff_path.read_bytes()).hexdigest() != record.get("handoff_sha256"):
                continue
            handoff = validate(handoff_path, REPORTS)
            if handoff["incident_id"] != incident:
                continue
            number = int(record["number"])
            pr = json.loads(command("pr", "view", str(number), "--repo", REPO,
                                    "--json", "number,state,isDraft,mergeable,headRefName,headRefOid,baseRefName,statusCheckRollup"))
            files = json.loads(command("api", f"repos/{REPO}/pulls/{number}/files", "--paginate"))
            if not ready(record, handoff, pr, files):
                continue
            if record["state"] == "open":
                if pr["isDraft"]:
                    command("pr", "ready", str(number), "--repo", REPO)
                record["state"] = "ready"
                path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
                continue  # Re-evaluate checks after the ready-for-review event.
            if pr["isDraft"]:
                continue
            command("pr", "merge", str(number), "--repo", REPO, "--squash",
                    "--delete-branch", "--match-head-commit", record["head_oid"])
            record["state"] = "merged"
            path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
            print(f"Merged verified private PR {number} for {incident}")
        except (KeyError, OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"PR merge deferred for {path.name}: {type(exc).__name__}", file=sys.stderr)


if __name__ == "__main__":
    reconcile()
