#!/usr/bin/env python3
"""Reconcile Renovate PRs into a private, personal GitHub Project."""

import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


OWNER = "bibAtWork"
REPO = f"{OWNER}/Edge_GitOps"
BRANCH = "ops/talos_linux"
SOURCE = f"/repos/{REPO}"
LINK = f"https://github.com/{REPO}"
WORKFLOW = ".github/workflows/trivy-automerge.yml"
SHA = re.compile(r"[0-9a-f]{40}")
PILOT_FILES = {
    ".github/renovate-coverage/package.json",
    ".github/renovate-coverage/package-lock.json",
}
HOLDS = {"manual-review", "major-update", "rollout-regression", "cvss-high"}


class APIError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token=None):
        self.token = token
        self.opener = build_opener(NoRedirect())

    def request(self, path, payload=None, method=None):
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "homelab-cluster-maintainer",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(f"https://api.github.com{path}", data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=12) as response:
                body = response.read()
        except HTTPError as exc:
            raise APIError(f"GitHub HTTP {exc.code}") from None
        except (URLError, TimeoutError):
            raise APIError("GitHub connection failed") from None
        return json.loads(body)

    def pages(self, path):
        separator = "&" if "?" in path else "?"
        page = 1
        while True:
            items = self.request(f"{path}{separator}per_page=100&page={page}")
            yield from items
            if len(items) < 100:
                return
            page += 1

    def graphql(self, query, **variables):
        result = self.request("/graphql", {"query": query, "variables": variables})
        if result.get("errors"):
            raise APIError("GitHub Project operation rejected")
        return result["data"]


PROJECT_QUERY = """
query($owner: String!, $number: Int!, $cursor: String) {
  user(login: $owner) {
    login
    projectV2(number: $number) {
      id public closed
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { content { ... on DraftIssue { id title body } } }
      }
    }
  }
}
"""
ADD_DRAFT = """
mutation($project: ID!, $title: String!, $body: String!) {
  addProjectV2DraftIssue(input: {projectId: $project, title: $title, body: $body}) {
    projectItem { content { ... on DraftIssue { id } } }
  }
}
"""
UPDATE_DRAFT = """
mutation($draft: ID!, $body: String!) {
  updateProjectV2DraftIssue(input: {draftIssueId: $draft, body: $body}) {
    draftIssue { id }
  }
}
"""
TITLE = re.compile(r"Renovate audit #(\d+)")


class JobAudit:
    def __init__(self):
        self.entries = {}

    def record(self, number, head, base, decision, merged=None):
        print(json.dumps({
            "event": "renovate_decision",
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pr": number,
            "head": head,
            "base": base,
            "decision": decision,
            "merge": merged,
        }), flush=True)


def last_line(body):
    return (body or "").rstrip().rpartition("\n")[2]


class AuditProject:
    def __init__(self, github, number):
        self.github = github
        self.number = number
        self.entries = {}
        self.project_id = None
        cursor = None
        while True:
            owner = github.graphql(PROJECT_QUERY, owner=OWNER, number=number, cursor=cursor)["user"]
            project = (owner or {}).get("projectV2") or {}
            if (owner or {}).get("login", "").casefold() != OWNER.casefold() or (
                project.get("public") is not False or project.get("closed") is not False
            ):
                raise APIError("The configured private Project is unavailable")
            self.project_id = project["id"]
            for item in project["items"]["nodes"]:
                draft = item.get("content") or {}
                if match := TITLE.fullmatch(draft.get("title", "")):
                    pr = int(match[1])
                    if pr in self.entries:
                        raise APIError("Duplicate PR audit entries in the Project")
                    self.entries[pr] = draft
            info = project["items"]["pageInfo"]
            if not info["hasNextPage"]:
                return
            cursor = info["endCursor"]

    def record(self, number, head, base, decision, merged=None):
        marker = f"`{head}` / `{base}` — {decision}"
        if merged and SHA.fullmatch(merged):
            marker += f" — merge `{merged}`"
        latest = self.entries.get(number)
        if latest and last_line(latest["body"]).endswith(marker):
            return
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        line = f"- {stamp} — {marker}"
        if latest:
            body = latest["body"].rstrip() + "\n" + line
            self.github.graphql(UPDATE_DRAFT, draft=latest["id"], body=body)
            latest["body"] = body
        else:
            body = f"[Renovate PR #{number}]({LINK}/pull/{number})\n\nHead / base — decision\n\n{line}"
            result = self.github.graphql(
                ADD_DRAFT, project=self.project_id, title=f"Renovate audit #{number}", body=body,
            )
            draft = result["addProjectV2DraftIssue"]["projectItem"]["content"]
            self.entries[number] = {"id": draft["id"], "body": body}


def trusted_origin(pr):
    return (
        pr["user"]["login"] == "renovate[bot]"
        and pr["user"]["type"] == "Bot"
        and pr["base"]["ref"] == BRANCH
        and (pr["head"]["repo"] or {}).get("full_name", "").casefold() == REPO.casefold()
        and SHA.fullmatch(pr["head"]["sha"])
    )


def approval(github, number, head, base):
    statuses = github.pages(f"{SOURCE}/commits/{head}/statuses")
    for status in statuses:
        if status["context"] != f"renovate/verified/{base}" or (
            (status.get("creator") or {}).get("login") != "github-actions[bot]"
        ):
            continue
        target = status.get("target_url") or ""
        match = re.fullmatch(re.escape(LINK) + r"/actions/runs/(\d+)/attempts/(\d+)", target)
        if status["state"] != "success" or not match:
            return False
        run = github.request(f"{SOURCE}/actions/runs/{match[1]}")
        return (
            run["event"] == "pull_request"
            and run["path"] == WORKFLOW
            and run["head_sha"] == head
            and run["status"] == "completed"
            and run["conclusion"] == "success"
            and run["run_attempt"] == int(match[2])
            and run["actor"]["login"] == "renovate[bot]"
            and any(
                item["number"] == number and item["base"]["ref"] == BRANCH
                and item["head"]["sha"] == head for item in run["pull_requests"]
            )
        )
    return False


def policy_hold(pr):
    labels = {label["name"] for label in pr["labels"]}
    if holds := sorted(labels & HOLDS):
        return "human review (" + ", ".join(holds) + ")"
    if pr["draft"] or not labels & {"minor-update", "security"}:
        return "outside update policy"
    if pr.get("auto_merge"):
        return "human review (another merge owner)"


def decision(github, pr, base):
    if hold := policy_hold(pr):
        return hold
    number, head = pr["number"], pr["head"]["sha"]
    if not approval(github, number, head, base):
        return "awaiting current CI and security approval"
    files = list(github.pages(f"{SOURCE}/pulls/{number}/files"))
    if not files or any(
        entry["filename"] not in PILOT_FILES or entry["status"] != "modified" for entry in files
    ):
        return "human review (no verified workload rollout in pilot)"
    if pr["mergeable_state"] != "clean":
        return "awaiting GitHub merge protection"
    comparison = github.request(f"{SOURCE}/compare/{base}...{head}")
    if comparison["merge_base_commit"]["sha"] != base or comparison["behind_by"] != 0:
        return "awaiting rebase onto the verified branch"
    return "eligible"


def branch_head(github):
    revision = github.request(f"{SOURCE}/git/ref/heads/{quote(BRANCH, safe='/')}")["object"]["sha"]
    if not SHA.fullmatch(revision):
        raise APIError("GitHub returned an invalid target revision")
    return revision


def reconcile(github, audit, mode):
    base = branch_head(github)
    pull = f"{SOURCE}/pulls"
    seen = set()
    decisions = {}
    for candidate in github.pages(f"{pull}?state=open&base={quote(BRANCH, safe='')}"):
        if not trusted_origin(candidate):
            continue
        number = candidate["number"]
        pr = candidate
        outcome = policy_hold(candidate)
        if outcome is None:
            pr = github.request(f"{pull}/{number}")
            if pr["state"] != "open" or not trusted_origin(pr):
                continue
            outcome = decision(github, pr, base)
        seen.add(number)
        head = pr["head"]["sha"]
        decisions[outcome] = decisions.get(outcome, 0) + 1
        audit.record(number, head, base, outcome if outcome != "eligible" else f"eligible ({mode})")
        if outcome != "eligible" or mode != "merge":
            continue
        current = github.request(f"{pull}/{number}")
        if (
            current["state"] != "open" or not trusted_origin(current) or current["head"]["sha"] != head
            or decision(github, current, base) != "eligible" or branch_head(github) != base
        ):
            continue
        audit.record(number, head, base, "merge requested")
        merged = github.request(f"{pull}/{number}/merge", {"sha": head, "merge_method": "squash"}, "PUT")
        if not merged.get("merged"):
            raise APIError("GitHub did not accept the merge")
        audit.record(number, head, base, "merged (CI-only pilot)", merged["sha"])
        return

    for number in audit.entries.keys() - seen:
        draft = audit.entries[number]
        if re.search(r" — (?:merged|closed) \(", last_line(draft["body"])):
            continue
        pr = github.request(f"{pull}/{number}")
        if pr["state"] != "closed" or not SHA.fullmatch(pr["head"]["sha"]):
            continue
        if pr["merged"]:
            audit.record(number, pr["head"]["sha"], base, "merged (GitHub observed)", pr["merge_commit_sha"])
        else:
            audit.record(number, pr["head"]["sha"], base, "closed (GitHub observed)")

    print(json.dumps({
        "event": "renovate_scan_complete",
        "base": base,
        "mode": mode,
        "reviewed": len(seen),
        "decisions": decisions,
    }), flush=True)


def main():
    mode = os.environ.get("MAINTAINER_MODE", "audit")
    repository_token = os.environ.get("REPOSITORY_TOKEN")
    project = os.environ.get("MAINTAINER_PROJECT")
    try:
        if mode not in {"audit", "merge"} or (mode == "merge" and not repository_token):
            raise ValueError
        repository = GitHub(repository_token)
        audit = JobAudit()
        if project:
            project_number = int(project)
            project_token = os.environ.get("PROJECT_TOKEN")
            if project_number < 1 or not project_token:
                raise ValueError
            audit = AuditProject(GitHub(project_token), project_number)
        reconcile(repository, audit, mode)
    except APIError as exc:
        print(f"Cluster maintainer: {exc}", file=sys.stderr)
        return 1
    except (KeyError, ValueError, TypeError, IndexError):
        print("Cluster maintainer failed to verify or record GitHub state.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
