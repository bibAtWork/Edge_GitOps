#!/usr/bin/env python3
"""Publish a fixed, sanitized view of a CAO incident to a private issue tracker."""

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


LABEL = "sre-handoff"
INCIDENT = re.compile(r"(screener|infra)-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}")
CASE = re.compile(r"SRE-[a-f0-9]{32}")
PILOT_CASE = "SRE-00000000000040008000000000000001"
MAX_INPUT = 512 * 1024


def http_result(receipts):
    codes = [item.get("status") for item in receipts]
    if not codes or any(type(code) is not int or not 100 <= code <= 599 for code in codes):
        return "unknown"
    return "passed" if all(200 <= code < 300 for code in codes) else "failed"


def issue_payload(case, packet):
    if not CASE.fullmatch(case) or type(packet.get("schema_version")) is not int or packet["schema_version"] != 1:
        raise ValueError("Invalid handoff schema")
    receipts = packet.get("tool_receipts")
    if not isinstance(receipts, list) or not 1 <= len(receipts) <= 64:
        raise ValueError("Invalid collector receipts")
    receipts = [item for item in receipts if isinstance(item, dict) and item.get("method") == "GET"]
    results = (
        ("Kubernetes status collection", http_result(
            item for item in receipts if str(item.get("target", "")).startswith(("/api/", "/apis/")))),
        ("Service health", http_result(item for item in receipts if item.get("target") == "/health/checks")),
        ("Ingestion health", http_result(item for item in receipts if item.get("target") == "/health/ingestion")),
    )
    if all(value == "unknown" for _, value in results):
        raise ValueError("No approved deterministic result")
    summary = "\n".join(f"- {name}: {value}" for name, value in results)
    return {"title": case, "body": f"Case: {case}\n\nApproved check results\n\n{summary}\n", "labels": [LABEL]}


def github(*args, payload=None):
    command = ["gh", "api", "--hostname", "github.com", *args]
    if payload is not None:
        command.extend(("--method", "POST", "--input", "-"))
    result = subprocess.run(command, input=json.dumps(payload) if payload is not None else None,
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        # GitHub's error body can quote the submitted content or identify the account.
        raise RuntimeError("GitHub request failed")
    return json.loads(result.stdout)


def private_repository(repo_id):
    repo = github(f"/repositories/{repo_id}")
    name = repo.get("full_name", "")
    if (repo.get("id") != repo_id or repo.get("private") is not True
            or repo.get("visibility") != "private" or repo.get("has_issues") is not True
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", name)):
        raise ValueError("Destination must be the configured private issue repository")
    return f"/repos/{name}", name


def find_issue(endpoint, title):
    pages = github("--paginate", "--slurp", f"{endpoint}/issues?state=all&labels={LABEL}&per_page=100")
    matches = [issue["number"] for page in pages for issue in page
               if issue.get("title") == title and "pull_request" not in issue]
    if len(matches) > 1:
        raise ValueError("Duplicate issue marker")
    return matches[0] if matches else None


def write_state(path, state):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        json.dump(state, handle)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_record(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_INPUT:
        raise ValueError("Invalid incident record")
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("Invalid incident record")
    return record


def publish(repo_id, payload, state_path=None):
    endpoint, name = private_repository(repo_id)
    state = read_record(state_path) if state_path and state_path.exists() else {}
    title = payload["title"]
    if state and state.get("case") != title:
        raise ValueError("Issue marker does not match the case")
    if state.get("number"):
        return state["number"], name
    number = find_issue(endpoint, title)
    if number is None:
        if state.get("pending"):
            # A POST may have succeeded before a timeout. Recover by title only.
            raise RuntimeError("Previous issue creation is unconfirmed; operator review required")
        if state_path:
            write_state(state_path, {"case": title, "pending": True})
        endpoint, name = private_repository(repo_id)
        number = github(f"{endpoint}/issues", payload=payload)["number"]
    issue = github(f"{endpoint}/issues/{number}")
    if (issue.get("title") != title or issue.get("body") != payload["body"]
            or LABEL not in {label["name"] for label in issue.get("labels", [])}):
        raise RuntimeError("Private issue did not match the approved handoff")
    if state_path:
        write_state(state_path, {"case": title, "number": number})
    return number, name


def run_queue(repo_id, activated_at, case_key, queue, packets, state_dir):
    for path in sorted(queue.glob("*.json")):
        if not INCIDENT.fullmatch(path.stem):
            continue
        record = read_record(path)
        completed = record.get("completed_at")
        if (record.get("incident_id") != path.stem or record.get("state") != "completed"
                or type(completed) is not int or completed < activated_at):
            continue
        state_path = state_dir / path.name
        saved = read_record(state_path) if state_path.exists() else {}
        case = "SRE-" + hmac.new(case_key, path.stem.encode(), hashlib.sha256).hexdigest()[:32]
        if saved.get("case") == case and saved.get("number"):
            continue
        packet = read_record(packets / path.name)
        if packet.get("incident_id") != path.stem:
            raise ValueError("Incident packet does not match the queue record")
        payload = issue_payload(case, packet)
        publish(repo_id, payload, state_path)
        print(f"Recorded private issue for {case}")
        return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-id", required=True, type=int)
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--state-dir", type=Path, default=Path("/issue-state"))
    parser.add_argument("--activated-at", type=int)
    args = parser.parse_args()
    try:
        if args.synthetic:
            args.state_dir.mkdir(parents=True, exist_ok=True)
            payload = issue_payload(PILOT_CASE, {"schema_version": 1, "tool_receipts": [
                {"method": "GET", "target": "/api/v1/test", "status": 200},
                {"method": "GET", "target": "/health/checks", "status": 503},
                {"method": "GET", "target": "/health/ingestion", "status": 200},
            ]})
            number, repo = publish(args.repo_id, payload, args.state_dir / "synthetic.json")
            print(f"https://github.com/{repo}/issues/{number}")
        elif args.activated_at and args.activated_at > 0:
            case_key = os.environ.get("CAO_INCIDENT_CASE_KEY", "").encode()
            if len(case_key) < 32 or not os.environ.get("GH_TOKEN"):
                raise ValueError("Scheduled publisher requires a dedicated credential and case key")
            run_queue(args.repo_id, args.activated_at, case_key, Path("/queue"), Path("/incidents"), args.state_dir)
        else:
            parser.error("--activated-at is required for scheduled publication")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.TimeoutExpired):
        raise SystemExit("Private incident publication did not complete") from None


if __name__ == "__main__":
    main()
