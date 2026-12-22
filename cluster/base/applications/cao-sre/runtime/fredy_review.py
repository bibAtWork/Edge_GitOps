#!/usr/bin/env python3
"""Collect public Fredy release evidence for a credential-free CAO review."""

import base64
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

UPSTREAM = "orangecoding/fredy"
STATE = Path("/home/cao/fredy-review")
REVIEWED = "8e33ac4fd24f90e8d5cd7138e65a9149f501eca4"  # 31.6.0 reviewed on 2026-12-03.
SHA = re.compile(r"[a-f0-9]{40}")
TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
PIN = re.compile(r"(?m)^export const FREDY_COMMIT = '([a-f0-9]{40})';$")
DEPENDENCIES = {"cheerio", "clearcote", "cloakbrowser", "lz-string", "node-fetch", "package-up",
                "puppeteer-core", "query-string"}
PROVIDERS = {f"lib/provider/{name}.js" for name in ("immoscout", "immowelt", "kleinanzeigen", "sparkasse", "immoswp")}
SUPPORT = ("lib/services/extractor/", "lib/services/immoscout/", "lib/services/immowelt/", "lib/utils/")


def api(path):
    request = Request(f"https://api.github.com/repos/{UPSTREAM}/{path}",
                      headers={"Accept": "application/vnd.github+json", "User-Agent": "homelab-fredy-review"})
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def stable_release():
    release = api("releases/latest")
    tag = release["tag_name"]
    if not TAG.fullmatch(tag) or release.get("prerelease") or release.get("draft"):
        raise ValueError("Invalid Fredy release")
    sha = api(f"commits/{tag}")["sha"]
    if not SHA.fullmatch(sha):
        raise ValueError("Invalid release commit")
    return tag, sha


def deps(sha):
    package = api(f"contents/package.json?ref={sha}")["content"]
    data = json.loads(base64.b64decode(package))
    return {name: data.get("dependencies", {}).get(name) for name in DEPENDENCIES}


def blobs(sha):
    """Every file of a release as {path: blob id}."""
    tree = api(f"git/trees/{sha}?recursive=1")
    if tree.get("truncated"):
        raise ValueError("GitHub truncated the upstream file tree")
    return {item["path"]: item["sha"] for item in tree["tree"] if item["type"] == "blob"}


def relevant_paths(base, sha):
    # The comparison lists at most 300 files, and a release of a month's work passes that. It
    # answers only whether the release descends from the reviewed commit; what changed is read
    # from the two trees, which have no such limit.
    if api(f"compare/{base}...{sha}?per_page=1")["status"] != "ahead":
        raise ValueError("Fredy release is not descended from the reviewed commit")
    before, after = blobs(base), blobs(sha)
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    result = {name for name in changed if name in PROVIDERS or name == "lib/services/ensureValidBinary.js"
              or (name.startswith(SUPPORT) and re.fullmatch(r"lib/[\w./-]+\.js", name) and ".." not in name)}
    if "package.json" in changed and deps(base) != deps(sha):
        result.add("package.json")
    return sorted(result)


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data) + "\n", encoding="utf-8")
    temporary.replace(path)


def load(path):
    if path.is_symlink():
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            details = os.fstat(stream.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_size > 65536:
                return None
            data = json.loads(stream.read(65537))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def review_candidate(candidate, report):
    if not isinstance(report, dict) or type(report.get("relevant")) is not bool:
        return None
    paths = report.get("paths")
    relevant = candidate.get("paths")
    if not isinstance(relevant, list) or not isinstance(paths, list) or not all(
        isinstance(path, str) and path in relevant for path in paths
    ):
        return None
    if report["relevant"] and not paths:
        return None
    return report["relevant"], sorted(set(paths))


def gate():
    tag, sha = stable_release()
    previous = load(STATE / "watermark.json") or {"sha": REVIEWED}
    if sha == previous["sha"]:
        return {"execute": False, "output": {}}
    path = STATE / f"{sha}.candidate.json"
    candidate = load(path)
    if candidate is None:
        candidate = {"tag": tag, "sha": sha, "base": previous["sha"], "paths": relevant_paths(previous["sha"], sha)}
        save(path, candidate)
    review_path = STATE / f"{sha}.review.json"
    if not candidate["paths"] or review_candidate(candidate, load(review_path)) is not None:
        save(STATE / "watermark.json", {"sha": sha})
        return {"execute": False, "output": {}}
    return {"execute": True, "output": {"candidate_path": str(path), "review_path": str(review_path),
                                        "tag": tag, "base": candidate["base"], "sha": sha}}


def record(error=None, now=None):
    """Keep what the metrics and the alert need: when the gate last worked and how often in a row it did not."""
    now = int(time.time() if now is None else now)
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    status = load(STATE / "status.json") or {}
    failures = int(status.get("failures") or 0)
    # The alert speaks of days. A pod restart or a manual run on a day that already failed is not another one.
    if error is None:
        failures = 0
    elif status.get("failed_on") != today:
        failures += 1
        status["failed_on"] = today
    status.update(last_attempt=now, failures=failures, error=error)
    if error is None:
        status["last_success"] = now
    try:
        save(STATE / "status.json", status)
    except OSError as problem:
        print(f"Fredy review status not saved: {type(problem).__name__}", file=sys.stderr)


def main():
    """Always answer the scheduler. CAO moves a flow's next run only after its script exits 0, so a
    gate that fails is started again every minute; this one skips the day and reports the failure."""
    try:
        result = gate()
        record()
    except Exception as error:
        print(f"Fredy review failed: {type(error).__name__}", file=sys.stderr)
        record(type(error).__name__)
        result = {"execute": False, "output": {}}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
