#!/usr/bin/env python3
"""Fail closed before a PR worker receives an RCA handoff."""

import json
import re
import sys
from pathlib import Path


def validate(path, report_dir=Path("/reports")):
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    incident_id = doc.get("incident_id", "")
    if not re.fullmatch(r"(?:screener|infra)-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}", incident_id):
        raise ValueError("Invalid incident ID")
    if doc.get("schema_version") != 1 or doc.get("stage") != "rca":
        raise ValueError("A version 1 RCA handoff is required")
    status = doc.get("status")
    if not isinstance(status, str) or status.strip().casefold() != "active":
        raise ValueError("RCA has no confirmed active problem for a PR")
    if doc.get("root_cause_confirmed") is not True:
        raise ValueError("RCA has no confirmed root cause")
    expected_scope = "cluster" if incident_id.startswith("infra-") else "application"
    if doc.get("scope") != expected_scope:
        raise ValueError("RCA scope does not match the incident")
    if doc.get("pr_candidate") is not True or not isinstance(doc.get("proposed_change"), str):
        raise ValueError("RCA does not propose a code change")
    if len(doc["proposed_change"].strip()) < 20:
        raise ValueError("Proposed change is too vague")
    if not any(isinstance(h, dict) and h.get("evidence") for h in doc.get("hypotheses", [])):
        raise ValueError("No supported causal hypothesis")
    if not doc.get("report_path") or not doc.get("summary"):
        raise ValueError("RCA report reference and summary are required")
    report = Path(doc["report_path"])
    if report.parent != Path("/home/cao/reports") or not re.fullmatch(r"[A-Za-z0-9_.-]+\.md", report.name):
        raise ValueError("RCA report reference is outside reports")
    if not (report_dir / report.name).is_file():
        raise ValueError("RCA report is not mounted")
    return doc


if __name__ == "__main__":
    try:
        print(validate(sys.argv[1])["incident_id"])
    except (IndexError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"PR gate rejected handoff: {exc}", file=sys.stderr)
        sys.exit(1)
