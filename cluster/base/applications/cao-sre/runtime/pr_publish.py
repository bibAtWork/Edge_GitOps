#!/usr/bin/env python3
"""Publish an uncredentialed agent patch from a separate clean checkout."""

import filecmp
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from pr_gate import validate
from pr_queue import HANDOFFS, REPORTS, mark, record_pr

ROOT = Path("/workspace/source")  # Agent-writable tree without .git.
CLEAN = Path("/pristine/repo")     # Checkout never mounted in the agent stage.
ALLOWED = {
    "bibAtWork/real-estate-screener": ("src/", "test/", "web/", "docs/"),
    "bibAtWork/Edge_GitOps": ("cluster/", "scripts/", "docs/"),
}
FORBIDDEN = re.compile(r"(^|[/._-])(auth|oauth|oidc|rbac|security|secret|credential|token|\.env|private)([/._-]|$)", re.I)
GENERATED = {"node_modules", "__pycache__", ".next", ".cache", "coverage", "dist"}


def run(*args, cwd=None):
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True,
                            timeout=90, check=False)
    if result.returncode:
        raise RuntimeError(f"Publisher command failed: {args[0]} {args[1:3]}")
    return result.stdout.strip()


def changed_files(source, clean, allowed):
    changed = []
    for directory, dirs, files in os.walk(source):
        if any((Path(directory) / name).is_symlink() for name in dirs):
            raise ValueError("Agent tree contains a symlink")
        dirs[:] = [name for name in dirs if name not in GENERATED]
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError("Agent tree contains a symlink")
            relative = path.relative_to(source).as_posix()
            if relative.endswith((".pyc", ".log")):
                continue
            original = clean / relative
            if original.is_file() and filecmp.cmp(path, original, shallow=False):
                continue
            if (not relative.startswith(allowed) or FORBIDDEN.search(relative)
                    or path.stat().st_size > 128_000):
                raise ValueError("Agent changed a disallowed or oversized file")
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeError as exc:
                raise ValueError("Agent changed a non-text file") from exc
            if "\x00" in content:
                raise ValueError("Agent changed a binary file")
            changed.append(relative)
            if len(changed) > 10:
                raise ValueError("Agent changed too many files")
    for path in clean.rglob("*"):
        if ".git" in path.relative_to(clean).parts or not path.is_file():
            continue
        if not (source / path.relative_to(clean)).is_file():
            raise ValueError("Agent deleted a file")
    return changed


def agent_result(path):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"tests_passed": False, "fix_confidence": 0, "tests": "not reported"}
    confidence = result.get("fix_confidence")
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or not 0 <= confidence <= 1:
        confidence = 0
    return {"tests_passed": result.get("tests_passed") is True,
            "fix_confidence": confidence,
            "tests": str(result.get("tests", "not reported"))[:150].replace("\n", " ")}


def publish():
    incident = Path("/handoff/incident-id").read_text(encoding="utf-8").strip()
    handoff = validate(HANDOFFS / f"{incident}-rca.json", REPORTS)
    if handoff["incident_id"] != incident:
        raise ValueError("Publisher incident mismatch")
    repo, base = (("bibAtWork/real-estate-screener", "main") if incident.startswith("screener-")
                  else ("bibAtWork/Edge_GitOps", "ops/talos_linux"))
    branch = f"cao-sre/{incident}"
    result = agent_result(Path("/workspace/agent-result.json"))
    try:
        paths = changed_files(ROOT, CLEAN, ALLOWED[repo])
    except ValueError:
        mark(incident, "unsupported_patch")
        raise
    if not paths:
        mark(incident, "no_patch")
        print(f"No supported patch for {incident}")
        return
    for relative in paths:
        target = CLEAN / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    run("git", "add", "--all", cwd=CLEAN)
    run("git", "diff", "--cached", "--check", cwd=CLEAN)
    numstat = run("git", "diff", "--cached", "--numstat", cwd=CLEAN)
    lines = sum(int(a) + int(d) for line in numstat.splitlines()
                for a, d in [line.split("\t", 2)[:2]] if a.isdecimal() and d.isdecimal())
    if lines > 400:
        raise ValueError("Agent patch exceeds 400 changed lines")
    existing = json.loads(run("gh", "pr", "list", "--repo", repo, "--head", branch,
                              "--state", "open", "--json", "number,url,headRefOid", "--limit", "2"))
    if existing:
        # A prior partial run may have published different code. Never grant
        # that existing head the new agent's confidence or test result.
        result = {"tests_passed": False, "fix_confidence": 0, "tests": "prior PR"}
    if not existing:
        run("git", "switch", "-c", branch, cwd=CLEAN)
        run("git", "-c", "user.name=cao-sre-pr-worker",
            "-c", "user.email=cao-sre-pr-worker@users.noreply.github.com",
            "commit", "-m", f"fix(cao): address {incident}", cwd=CLEAN)
        run("git", "push", "origin", branch, cwd=CLEAN)
        body = (f"CAO RCA incident: `{incident}`. The agent proposed a focused fix.\n\n"
                f"Changed files: {', '.join(paths)}.\n"
                f"Agent-reported tests passed: {result['tests_passed']}.\n\n"
                "This draft needs review unless the private-repository deterministic merge gate passes.\n")
        body_path = Path("/workspace/pr-body.md")
        body_path.write_text(body, encoding="utf-8")
        run("gh", "pr", "create", "--draft", "--repo", repo, "--base", base,
            "--head", branch, "--title", f"fix(cao): address {incident}",
            "--body-file", str(body_path), cwd=CLEAN)
    prs = run("gh", "pr", "list", "--repo", repo, "--head", branch,
              "--state", "open", "--json", "number,url,headRefOid", "--limit", "2")
    record_pr(incident, repo, prs, result)


if __name__ == "__main__":
    publish()
