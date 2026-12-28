#!/usr/bin/env python3
"""Reconcile Renovate PRs into a private, personal GitHub Project."""

import functools
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

import approved_rollout
import ci_retries
import github_app
import node_exporter
import rollout_guard
from renovate_workflows import WORKLOAD_REVIEW, latest_runs, matching_runs, required_workflows, workload_profile
from renovate_workload_policy import WorkloadUpdate, workload_update


OWNER = "bibAtWork"
# The logins the worker writes as, casefolded. With a GitHub App it is the app's bot as well;
# the state comments and revert PRs from before the switch stay the owner's.
WRITERS = frozenset({OWNER.casefold()})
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
OPA_WORKFLOW = ".github/workflows/rbac-guardrail.yml"
TRIVY_WORKFLOWS = {
    ".github/workflows/trivy-auto-patch.yml",
    ".github/workflows/trivy-automerge.yml",
}
CI_INSTALLERS = {
    frozenset({OPA_WORKFLOW}): "OPA",
    frozenset(TRIVY_WORKFLOWS): "Trivy",
}
INSTALLER_VERSION_LINE = re.compile(r"[+-] {10}VERSION=v(\d+)\.(\d+)\.(\d+)")
HOLDS = {"major-update", "rollout-regression"}
# The worker merges the revert PR of a failed workload rollout itself, the way it does for a chart.
# The revert restores the exact parent tree, needs all applicable CI on its head and is followed by
# a check that the previous image runs again. Set this to False to leave the merge to an operator.
WORKLOAD_REVERT_MERGE = True
# What the worker merges. "pilot": only the diffs it has a specific check for. "non-major": every
# update that is not a major version, judged by the cluster's health where no specific check
# exists (rollout_guard). The CronJob sets MAINTAINER_SCOPE; setting it back to "pilot" there is
# the one-line way out.
SCOPE = "pilot"
# The broken-workload series around a merge. "report": log what it would have blocked and change
# nothing. "enforce": nothing merges while something is broken, and a rollout that breaks something
# new fails. "off": not read. Set by MAINTAINER_SIGNALS.
SIGNALS = "off"
REVIEW_LABEL = "human-review"
REVIEW_MARKER = re.compile(r"^<!-- cluster-maintainer:human-review:(managed|operator) -->\n")
# What a reader sees under each state marker, keyed by the marker's kind.
STATE_NOTES = {
    "rollout": "Cluster maintainer: merge requested, a cluster check follows it.",
    "healthy": "Cluster maintainer: the cluster was healthy after the merge.",
    "restored": "Cluster maintainer: the previous version is running again.",
}
NODE_EXPORTER = "cluster/base/infrastructure/35-node-exporter/helmrelease.yaml"
EQUIVALENT_CHARTS = {"cluster/base/infrastructure/12-zot/operator/helmrelease.yaml": "zot"}
CHART_VERSION_LINE = re.compile(r"[+-] {6}version: ((\d+)\.(\d+)\.(\d+))")
REVERT_REF = re.compile(r"cluster-maintainer/revert-(\d+)-([a-f0-9]{40})")
REVIEW_PROFILES = {
    "cluster/base/infrastructure/01-seaweedfs/bucket-init-job.yaml": "S3 bootstrap smoke test",
    "cluster/base/infrastructure/01-seaweedfs/helmrelease.yaml": "storage rollout and recovery test",
    "cluster/base/infrastructure/02-victoriametrics-stack/helmrelease.yaml": "operator, CRD and RBAC compatibility",
    "cluster/base/infrastructure/03-otel-collector/daemonset.yaml": "collector configuration and telemetry smoke test",
    "cluster/base/infrastructure/03-otel-collector/gateway-deployment.yaml": "collector configuration and telemetry smoke test",
    "cluster/base/infrastructure/08-external-dns/helmrelease.yaml": "DNS reconciliation and CRD validation",
    "cluster/base/infrastructure/26-keycloak/config-cli-job.yaml": "test realm import and repeat-run verification",
}


class APIError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class ChartUpdate(NamedTuple):
    profile: str
    before: str
    after: str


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
            raise APIError(f"GitHub HTTP {exc.code}", exc.code) from None
        except (URLError, TimeoutError):
            raise APIError("GitHub connection failed") from None
        return json.loads(body) if body else None

    def pages(self, path, collection=None):
        separator = "&" if "?" in path else "?"
        page = 1
        while True:
            response = self.request(f"{path}{separator}per_page=100&page={page}")
            items = response[collection] if collection else response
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


def approval(github, number, head, base, reviewed_chart=False, reviewed_workload=False):
    statuses = github.pages(f"{SOURCE}/commits/{head}/statuses")
    context = "reviewed-node-exporter" if reviewed_chart else "verified"
    if reviewed_workload:
        context = "approved-workload"
    for status in statuses:
        if status["context"] != f"renovate/{context}/{base}" or (
            (status.get("creator") or {}).get("login") != "github-actions[bot]"
        ):
            continue
        target = status.get("target_url") or ""
        match = re.fullmatch(re.escape(LINK) + r"/actions/runs/(\d+)/attempts/(\d+)", target)
        if status["state"] != "success" or not match:
            return False
        run = github.request(f"{SOURCE}/actions/runs/{match[1]}")
        valid = (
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
        if not valid or not reviewed_chart:
            return valid
        description = re.fullmatch(r"Equivalent node-exporter chart (\d+\.\d+\.\d+)", status["description"])
        return description[1] if description else False
    return False


def policy_hold(pr):
    labels = {label["name"] for label in pr["labels"]}
    if holds := sorted(labels & HOLDS):
        return "human review (" + ", ".join(holds) + ")"
    if pr["draft"] or not labels & {"minor-update", "security"}:
        return "outside update policy"
    if pr.get("auto_merge"):
        return "human review (another merge owner)"


def installer_version_change(file, installer):
    lines = (file.get("patch") or "").splitlines()
    changes = [line for line in lines if line.startswith(("+", "-"))]
    if len(changes) != 2 or changes[0][0] != "-" or changes[1][0] != "+":
        return None
    first_change = lines.index(changes[0])
    if lines[first_change - 2:first_change] != [f"       - name: Install {installer}", "         run: |"]:
        return None
    old, new = map(INSTALLER_VERSION_LINE.fullmatch, changes)
    if not old or not new:
        return None
    old_version, new_version = (tuple(map(int, match.groups())) for match in (old, new))
    if old_version[0] == new_version[0] and new_version > old_version:
        return old_version, new_version


def ci_only_update(files):
    if not files or any(entry["status"] != "modified" for entry in files):
        return False
    paths = frozenset(entry["filename"] for entry in files)
    if len(paths) != len(files):
        return False
    if paths <= PILOT_FILES:
        return True
    installer = CI_INSTALLERS.get(paths)
    if not installer:
        return False
    versions = {installer_version_change(file, installer) for file in files}
    return len(versions) == 1 and None not in versions


def decision(github, pr, base, files=None):
    if hold := policy_hold(pr):
        return hold
    number, head = pr["number"], pr["head"]["sha"]
    if not approval(github, number, head, base):
        return "awaiting current CI and security approval"
    if files is None:
        files = list(github.pages(f"{SOURCE}/pulls/{number}/files"))
    if not ci_only_update(files):
        return "human review (no verified workload rollout in pilot)"
    return merge_readiness(github, pr, base)


def utcnow():
    return datetime.now(timezone.utc)


def cluster_update(github, pr, base, files):
    """An update without a check of its own: merged when attested, judged by the cluster's health."""
    if previous_regression(github, pr):
        return "human review (previous rollout regression for this Renovate branch)", None
    if not files or any(entry["status"] != "modified" for entry in files):
        return "human review (adds, removes or renames files)", None
    if not approval(github, pr["number"], pr["head"]["sha"], base):
        return "awaiting current CI and security approval", None
    update = rollout_guard.describe(files)
    outcome = merge_readiness(github, pr, base)
    if outcome == "eligible" and update and update.window and not rollout_guard.in_window(utcnow()):
        return "waiting for the maintenance window (01:00-02:40 UTC)", None
    return outcome, update


def merge_readiness(github, pr, base):
    if pr["mergeable_state"] != "clean":
        return "awaiting GitHub merge protection"
    head = pr["head"]["sha"]
    comparison = github.request(f"{SOURCE}/compare/{base}...{head}")
    if comparison["merge_base_commit"]["sha"] != base or comparison["behind_by"] != 0:
        return "awaiting rebase onto the verified branch"
    return "eligible"


def equivalent_chart(files):
    if len(files) != 1 or files[0].get("status") != "modified":
        return None
    file = files[0]
    profile = EQUIVALENT_CHARTS.get(file["filename"])
    changes = [line for line in (file.get("patch") or "").splitlines() if line.startswith(("+", "-"))]
    if not profile or len(changes) != 2 or not (changes[0].startswith("-") and changes[1].startswith("+")):
        return None
    old, new = map(CHART_VERSION_LINE.fullmatch, changes)
    if not old or not new:
        return None
    before, after = (tuple(map(int, match.groups()[1:])) for match in (old, new))
    if before[0] == after[0] and after > before:
        return ChartUpdate(profile, old[1], new[1])


def previous_regression(github, pr):
    ref = quote(OWNER + ":" + pr["head"]["ref"], safe="")
    return any(prior.get("merged_at") and any(label["name"] == "rollout-regression" for label in prior["labels"])
               for prior in github.pages(f"{SOURCE}/pulls?state=closed&head={ref}"))


def classify(github, pr, base):
    if hold := policy_hold(pr):
        return hold, None
    number, head = pr["number"], pr["head"]["sha"]
    files = list(github.pages(f"{SOURCE}/pulls/{number}/files"))
    if update := workload_update(files):
        if previous_regression(github, pr):
            return "human review (previous rollout regression for this Renovate branch)", None
        if workload_preflight(github, pr, base) != update.profile:
            return "awaiting current workload preflight", None
        if not approval(github, number, head, base, reviewed_workload=True):
            return "awaiting current CI and workload security attestation", None
        current = github.request(f"{SOURCE}/pulls/{number}")
        if not trusted_origin(current) or current["state"] != "open" or current["head"]["sha"] != head:
            return "review pending (PR changed)", None
        return merge_readiness(github, current, base), update
    if chart := equivalent_chart(files):
        if previous_regression(github, pr):
            return "human review (previous rollout regression for this Renovate branch)", None
        if workload_preflight(github, pr, base) == chart.profile:
            if not approval(github, pr["number"], pr["head"]["sha"], base):
                return "awaiting current CI and security approval", None
            return merge_readiness(github, pr, base), chart
        if SCOPE != "non-major":
            return "review pending (equivalent chart render and current CI)", None
        return cluster_update(github, pr, base, files)
    if SCOPE == "non-major":
        # The attested render comparison is the stronger check where it applies.
        reviewed = ({file["filename"] for file in files} == {NODE_EXPORTER}
                    and any(label["name"] == "manual-review" for label in pr["labels"]))
        if not (reviewed and approval(github, number, head, base, reviewed_chart=True)):
            return cluster_update(github, pr, base, files)
    if not any(label["name"] == "manual-review" for label in pr["labels"]):
        return decision(github, pr, base, files), None
    paths = {file["filename"] for file in files if file["status"] == "modified"}
    if len(paths) != len(files):
        return "review pending (unsupported file changes)", None
    if paths == {NODE_EXPORTER}:
        version = approval(github, pr["number"], pr["head"]["sha"], base, reviewed_chart=True)
        if not version:
            return "review pending (equivalent chart render and current CI)", None
        current = github.request(f"{SOURCE}/pulls/{pr['number']}")
        if not trusted_origin(current) or current["state"] != "open" or current["head"]["sha"] != pr["head"]["sha"]:
            return "review pending (PR changed)", None
        return merge_readiness(github, current, base), version
    requirements = {REVIEW_PROFILES.get(path) for path in paths}
    if None not in requirements and len(requirements) == 1:
        return f"review pending ({next(iter(requirements))})", None
    return "review pending (missing rollout verification profile)", None


REBASE_LABEL = "rebase"  # Renovate's own rebase request: it rebases and removes the label


def window_bound(files):
    """True for a diff this maintainer merges only in the night window."""
    if SCOPE != "non-major" or not files or any(entry["status"] != "modified" for entry in files):
        return False
    update = rollout_guard.describe(files)
    return bool(update and update.window)


def merge_candidate_diff(files):
    """True when the diff is one this maintainer could ever merge, so a fresh CI run is worth its cost."""
    if SCOPE == "non-major":
        if not files or any(entry["status"] != "modified" for entry in files):
            return False
        return not window_bound(files) or rollout_guard.may_rebase(utcnow())
    return bool(files) and bool(
        workload_update(files) or ci_only_update(files) or equivalent_chart(files)
        or {entry["filename"] for entry in files} == {NODE_EXPORTER}
    )


# A rebased update whose checks are still running is about to merge. Rebasing another one now would
# only make that second one stale again. Checks older than this are stuck, not running.
IN_FLIGHT = timedelta(hours=2)


def head_time(github, pr):
    return datetime.strptime(commit(github, pr["head"]["sha"])["committer"]["date"],
                             "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def behind_base(github, pr, base):
    return github.request(f"{SOURCE}/compare/{base}...{pr['head']['sha']}")["behind_by"] > 0


def checks_running(github, head):
    runs = github.pages(f"{SOURCE}/commits/{head}/check-runs", "check_runs")
    return any(run["status"] != "completed" for run in runs)


# A head with a failed check cannot be merged, and only a rebase can change that: the cause may be
# fixed on the base by then. Once a day is enough to find out; every turn costs a full CI run.
FAILED_RETRY = timedelta(hours=20)
# These report what the other checks did. One that ran before they finished says nothing lasting.
FOLLOWER_CHECKS = {
    "Verify Renovate update for merge",
    "Verify reviewed node-exporter chart and required CI",
    "Verify the approved workload security scan and CI",
}


def checks_failed(github, head):
    runs = github.pages(f"{SOURCE}/commits/{head}/check-runs", "check_runs")
    return any(run.get("conclusion") in {"failure", "timed_out"} and run.get("name") not in FOLLOWER_CHECKS
               for run in runs)


def request_rebase(github, candidates, base, audit):
    """Ask Renovate to rebase one stale update: the one that has waited longest since its last rebase.

    Renovate only rebases on conflicts or on this label. Going by the age of the head commit takes
    every update in turn, so one that can never merge cannot keep the others from being rebased.
    One with a failed check gets its turn at most once per FAILED_RETRY.

    In the night window a window-bound update goes first, and once rebased it keeps the branch
    to itself until it merges or the window closes: any other merge would move the base under it.
    It keeps it only as long as that rebase is tonight's, so one that fails cannot do so for good.
    """
    if any(REBASE_LABEL in {label["name"] for label in pr["labels"]} for pr in candidates):
        return
    waiting = sorted(((head_time(github, pr), pr["number"], pr) for pr in candidates
                      if trusted_origin(pr) and not pr["draft"] and not policy_hold(pr)),
                     key=lambda item: item[:2])
    for pushed, _, pr in reversed(waiting):
        if behind_base(github, pr, base):
            break
        if utcnow() - pushed < IN_FLIGHT and checks_running(github, pr["head"]["sha"]):
            return
    changed = functools.cache(lambda number: list(github.pages(f"{SOURCE}/pulls/{number}/files")))
    if rollout_guard.in_window(utcnow()):
        bound = [item for item in waiting if window_bound(changed(item[1]))]
        if any(utcnow() - pushed < IN_FLIGHT and not behind_base(github, pr, base) for pushed, _, pr in bound):
            return
        waiting = bound + [item for item in waiting if item not in bound]
    for pushed, number, pr in waiting:
        files = changed(number)
        if merge_candidate_diff(files) and behind_base(github, pr, base):
            if utcnow() - pushed < FAILED_RETRY and checks_failed(github, pr["head"]["sha"]):
                continue
            github.request(f"{SOURCE}/issues/{number}/labels", {"labels": [REBASE_LABEL]})
            audit.record(number, pr["head"]["sha"], base, "rebase requested")
            return


def branch_head(github):
    revision = github.request(f"{SOURCE}/git/ref/heads/{quote(BRANCH, safe='/')}")["object"]["sha"]
    if not SHA.fullmatch(revision):
        raise APIError("GitHub returned an invalid target revision")
    return revision


def strict_branch_checks(github):
    rules = github.request(f"{SOURCE}/rules/branches/{quote(BRANCH, safe='')}")
    return any(rule.get("type") == "required_status_checks" and
               (rule.get("parameters") or {}).get("strict_required_status_checks_policy") is True
               for rule in rules)


def commit(github, revision):
    if not SHA.fullmatch(revision):
        raise APIError("Invalid recovery revision")
    return github.request(f"{SOURCE}/git/commits/{revision}")


def owner_comment(github, number, marker, create=False):
    """Whether the worker or the owner recorded this state on the PR; with `create`, record it."""
    endpoint = f"{SOURCE}/issues/{number}/comments"
    # The marker is the whole first line. Comments written before the visible note are the marker alone.
    if any(item["user"]["login"].casefold() in WRITERS
           and (item["body"] == marker or item["body"].startswith((marker + "\n", marker + "\r\n")))
           for item in github.pages(endpoint)):
        return True
    if create:
        # A marker is an HTML comment: on its own it renders as an empty comment.
        kind = marker.split(":")[1]
        github.request(endpoint, {"body": f"{marker}\n{STATE_NOTES[kind]}"})
    return False


def rollout_marker(head, base):
    return f"<!-- cluster-maintainer:rollout:{head}:{base} -->"


def healthy_marker(revision):
    return f"<!-- cluster-maintainer:healthy:{revision} -->"


def recoverable(files):
    """The update whose merge the worker may take back, or None."""
    if known := equivalent_chart(files) or workload_update(files):
        return known
    update = rollout_guard.describe(files) if SCOPE == "non-major" else None
    return update if update and update.revertible else None


def new_breakage(before):
    """What is broken now and was not before the merge; "sensors" when that cannot be known."""
    now = rollout_guard.broken()
    if now is None or before is None:
        return ["sensors unreadable"]
    return sorted(now - before)


def settle(github, pr, update, merged, baseline, audit, before=None):
    """Judge a merge by the cluster's health: True verified, None inconclusive, False regressed."""
    number, head = pr["number"], pr["head"]["sha"]
    extra = (lambda: new_breakage(before)) if SIGNALS == "enforce" and before is not None else None
    verdict, unhealthy = rollout_guard.verify(merged, node_exporter.kube_get, extra=extra)
    if SIGNALS != "off":
        found = new_breakage(before)
        audit.record(number, head, merged,
                     f"signals ({SIGNALS}): " + (f"new after merge: {', '.join(found[:5])}" if found
                                                 else "nothing new after merge"), merged)
    if verdict:
        owner_comment(github, number, healthy_marker(merged), create=True)
        audit.record(number, head, merged, "rollout verified", merged)
    elif verdict is None:
        audit.record(number, head, merged, "rollout verification interrupted by maintenance", merged)
    else:
        audit.record(number, head, merged, f"rollout verification failed: {', '.join(unhealthy[:5])}", merged)
        if update.revertible:
            hold_and_revert(github, pr, merged, audit, baseline)
        else:
            # The unhealthy cluster itself stops further merges until someone has looked.
            github.request(f"{SOURCE}/issues/{number}/labels", {"labels": ["rollout-regression", REVIEW_LABEL]})
            audit.record(number, head, merged, "held for an operator: this component is not reverted", merged)
    return verdict


def resume_verification(github, pr, files, base, audit):
    """Finish a run that ended between its merge and the verdict. True: merge nothing else now."""
    number, head = pr["number"], pr["head"]["sha"]
    update = rollout_guard.describe(files)
    if not update:
        return False
    parents = commit(github, base)["parents"]
    if (len(parents) != 1 or not owner_comment(github, number, rollout_marker(head, parents[0]["sha"]))
            or owner_comment(github, number, healthy_marker(base))):
        return False
    original = github.request(f"{SOURCE}/pulls/{number}")
    if "rollout-regression" in {label["name"] for label in original["labels"]}:
        return False
    return settle(github, original, update, base, parents[0]["sha"], audit) is not True


def revert_tree(github, failed, baseline=None):
    parents = commit(github, failed)["parents"]
    if len(parents) != 1 or (baseline and parents[0]["sha"] != baseline):
        raise APIError("Recovery requires a squash commit on the verified baseline")
    return commit(github, parents[0]["sha"])["tree"]["sha"]


def prepare_revert(github, pr, failed, audit, baseline=None):
    number = pr["number"]
    if branch_head(github) != failed or not strict_branch_checks(github):
        return
    tree = revert_tree(github, failed, baseline)
    ref = f"cluster-maintainer/revert-{number}-{failed}"
    head = quote(OWNER + ":" + ref, safe="")
    if list(github.pages(f"{SOURCE}/pulls?state=all&head={head}")):
        return
    refs = github.request(f"{SOURCE}/git/matching-refs/heads/{ref}")
    existing = next((item["object"]["sha"] for item in refs
                     if item["ref"] == f"refs/heads/{ref}"), None)
    if existing:
        old = commit(github, existing)
        if old["tree"]["sha"] != tree or [item["sha"] for item in old["parents"]] != [failed]:
            raise APIError("Existing recovery branch differs from the exact inverse")
    else:
        revert = github.request(f"{SOURCE}/git/commits", {
            "message": f"Revert failed Renovate rollout #{number}",
            "tree": tree, "parents": [failed],
        })
        github.request(f"{SOURCE}/git/refs", {"ref": f"refs/heads/{ref}", "sha": revert["sha"]})
    if branch_head(github) != failed:
        return
    recovery = github.request(f"{SOURCE}/pulls", {
        "title": f"Revert failed Renovate rollout #{number}", "head": ref, "base": BRANCH,
        "body": (f"Restores the Git tree before #{number} after a confirmed rollout regression. "
                 "Required CI and current-branch merge protection still apply."),
    })
    audit.record(number, pr["head"]["sha"], failed, f"revert PR #{recovery['number']} opened")


def recovery_context(github, pr):
    match = REVERT_REF.fullmatch(pr["head"].get("ref", ""))
    if not match or pr["user"]["login"].casefold() not in WRITERS or (
        (pr["head"]["repo"] or {}).get("full_name", "").casefold() != REPO.casefold()
    ):
        return None
    number, failed = int(match[1]), match[2]
    original = github.request(f"{SOURCE}/pulls/{number}")
    if (not trusted_origin(original) or not original.get("merged") or original["merge_commit_sha"] != failed
            or "rollout-regression" not in {label["name"] for label in original["labels"]}):
        return None
    files = list(github.pages(f"{SOURCE}/pulls/{number}/files"))
    chart = recoverable(files)
    if not chart:
        return None
    expected_tree = revert_tree(github, failed)
    head = commit(github, pr["head"]["sha"])
    if head["tree"]["sha"] != expected_tree or [item["sha"] for item in head["parents"]] != [failed]:
        return None
    return original, chart, failed, expected_tree, files


def restored(update, revision):
    """Whether the cluster runs again what the reverted update had replaced."""
    if isinstance(update, rollout_guard.ClusterUpdate):
        return rollout_guard.verify(revision, node_exporter.kube_get)[0] is True
    if isinstance(update, WorkloadUpdate):
        return approved_rollout.verify_rollout(WorkloadUpdate(update.profile, update.new, update.old), revision)
    return node_exporter.verify_rollout(revision, update.before, None, profile=update.profile)


def verify_restoration(github, revert, original, chart, revision, expected_tree, audit):
    number = original["number"]
    marker = f"<!-- cluster-maintainer:restored:{revision} -->"
    if owner_comment(github, revert["number"], marker):
        return True
    if commit(github, revision)["tree"]["sha"] != expected_tree or not restored(chart, revision):
        audit.record(number, original["head"]["sha"], revision, "revert restoration unverified")
        return False
    owner_comment(github, revert["number"], marker, create=True)
    audit.record(number, original["head"]["sha"], revision, "rollout restored", revision)
    return True


def reconcile_recovery(github, candidates, base, audit):
    pending = [pr for pr in candidates if REVERT_REF.fullmatch(pr["head"].get("ref", ""))]
    if pending:
        if len(pending) != 1 or not (context := recovery_context(github, pending[0])):
            raise APIError("Recovery PR needs operator review")
        original, chart, failed, tree, files = context
        if isinstance(chart, (WorkloadUpdate, rollout_guard.ClusterUpdate)) and not WORKLOAD_REVERT_MERGE:
            # Merges stay paused while the revert is open; an operator decides what happens to it.
            audit.record(original["number"], original["head"]["sha"], base, "revert open for operator decision")
            return True
        pr = github.request(f"{SOURCE}/pulls/{pending[0]['number']}")
        if base != failed or pr["draft"] or pr["state"] != "open" or pr["head"]["sha"] != pending[0]["head"]["sha"]:
            audit.record(original["number"], original["head"]["sha"], base, "revert needs operator review")
            return True
        head = pr["head"]["sha"]
        workflows = required_workflows({entry["filename"] for entry in files})
        runs = github.pages(f"{SOURCE}/actions/runs?event=pull_request&head_sha={head}", "workflow_runs")
        latest = latest_runs(
            (name, run) for name, run in matching_runs(runs, workflows, REPO, BRANCH, pr["number"], head)
            if any(item["number"] == pr["number"] and item["base"].get("sha") == base
                   for item in run["pull_requests"])
        )
        if (set(latest) != workflows or any(run.get("status") != "completed" or run.get("conclusion") != "success"
                                           for run in latest.values())
                or not strict_branch_checks(github) or merge_readiness(github, pr, base) != "eligible"
                or branch_head(github) != failed):
            return True
        result = github.request(f"{SOURCE}/pulls/{pr['number']}/merge", {"sha": head, "merge_method": "squash"}, "PUT")
        if not result.get("merged"):
            raise APIError("GitHub did not accept the recovery merge")
        verify_restoration(github, pr, original, chart, result["sha"], tree, audit)
        return True

    for associated in github.pages(f"{SOURCE}/commits/{base}/pulls"):
        if not associated.get("merged_at") or associated.get("merge_commit_sha") != base:
            continue
        if REVERT_REF.fullmatch(associated["head"].get("ref", "")):
            if not (context := recovery_context(github, associated)):
                raise APIError("Merged recovery PR needs operator review")
            original, chart, _, tree, _ = context
            return not verify_restoration(github, associated, original, chart, base, tree, audit)
        if not trusted_origin(associated):
            continue
        number, head = associated["number"], associated["head"]["sha"]
        files = list(github.pages(f"{SOURCE}/pulls/{number}/files"))
        if not (chart := equivalent_chart(files)):
            if SCOPE == "non-major" and resume_verification(github, associated, files, base, audit):
                return True
            continue
        parents = commit(github, base)["parents"]
        if len(parents) != 1 or not owner_comment(github, number, rollout_marker(head, parents[0]["sha"])):
            continue
        if node_exporter.snapshot(base, chart.after, chart.profile):
            return False
        original = github.request(f"{SOURCE}/pulls/{number}")
        if prepare_chart_recovery(github, original, base, chart, audit, parents[0]["sha"]):
            return True
        audit.record(number, head, base, "waiting for chart rollout or operator review")
        return True
    return False


def prepare_chart_recovery(github, pr, failed, chart, audit, baseline=None):
    if not node_exporter.upgrade_failed(failed, chart.after, chart.profile):
        return False
    time.sleep(20)
    if not node_exporter.upgrade_failed(failed, chart.after, chart.profile) or branch_head(github) != failed:
        return False
    github.request(f"{SOURCE}/issues/{pr['number']}/labels", {"labels": ["rollout-regression", REVIEW_LABEL]})
    prepare_revert(github, pr, failed, audit, baseline)
    return True


def hold_and_revert(github, pr, failed, audit, baseline):
    """Hold the Renovate update and open the exact inverse of its merge as a revert PR."""
    github.request(f"{SOURCE}/issues/{pr['number']}/labels", {"labels": ["rollout-regression", REVIEW_LABEL]})
    prepare_revert(github, pr, failed, audit, baseline)


def workload_preflight(github, pr, base):
    """Return the reviewed workload when its test step actually ran and passed."""
    head, number = pr["head"]["sha"], pr["number"]
    path = f"{SOURCE}/actions/workflows/{WORKLOAD_REVIEW}/runs?event=pull_request&head_sha={head}"
    runs = github.pages(path, "workflow_runs")
    latest = latest_runs(matching_runs(runs, {WORKLOAD_REVIEW}, REPO, BRANCH, number, head))
    run = latest.get(WORKLOAD_REVIEW)
    if not run or run["status"] != "completed" or run["conclusion"] != "success":
        return None
    if (run.get("actor") or {}).get("login") != "renovate[bot]" or not any(
        item["number"] == number and item["head"]["sha"] == head and item["base"].get("sha") == base
        for item in run["pull_requests"]
    ):
        return None
    jobs = github.pages(f"{SOURCE}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")
    if not any(job["name"] == "Verify the exact workload update" and job["conclusion"] == "success"
               and any(step["name"] == "Run the workload preflight" and step["conclusion"] == "success"
                       for step in (job.get("steps") or [])) for job in jobs):
        return None
    files = list(github.pages(f"{SOURCE}/pulls/{number}/files"))
    if files and all(entry["status"] == "modified" for entry in files):
        return workload_profile({entry["filename"] for entry in files})


class ReviewFeedback:
    def __init__(self, github, app_slug=None):
        self.github = github
        if app_slug:
            # An app token cannot ask who it is. The owner's notes from before the switch are
            # still this worker's: not finding them would post a second one on every open PR.
            self.authors = tuple(github.request(f"/users/{quote(login)}")["id"]
                                 for login in (f"{app_slug}[bot]", OWNER))
        else:
            self.authors = (github.request("/user")["id"],)
        self.label_ready = False

    def ensure_label(self):
        if self.label_ready:
            return
        path = f"{SOURCE}/labels/{REVIEW_LABEL}"
        try:
            self.github.request(path)
        except APIError as exc:
            if exc.status != 404:
                raise
            try:
                self.github.request(f"{SOURCE}/labels", {
                    "name": REVIEW_LABEL,
                    "color": "FBCA04",
                    "description": "A Renovate update needs review before merging.",
                })
            except APIError as race:
                if race.status != 422:
                    raise
                self.github.request(path)
        self.label_ready = True

    def sync(self, pr, outcome):
        number = pr["number"]
        current = self.github.request(f"{SOURCE}/pulls/{number}")
        if current["state"] != "open" or not trusted_origin(current) or current["head"]["sha"] != pr["head"]["sha"]:
            return None
        previous_labels = {label["name"] for label in pr["labels"]}
        labels = {label["name"] for label in current["labels"]}
        if labels - {REVIEW_LABEL} != previous_labels - {REVIEW_LABEL} or current["draft"] != pr["draft"]:
            return None
        labeled = REVIEW_LABEL in labels

        issue = f"{SOURCE}/issues/{number}"
        note, ownership = None, "operator" if labeled else "managed"
        for comment in self.github.pages(f"{issue}/comments"):
            marker = REVIEW_MARKER.match(comment.get("body") or "")
            if marker and (comment.get("user") or {}).get("id") in self.authors:
                note, ownership = comment, marker[1]
                break

        if outcome == "eligible" and not labeled and note is None:
            return outcome
        if outcome == "eligible" and labeled and ownership == "operator":
            outcome = "human review (operator requested review)"
        reason = "rollout verification is pending" if outcome == "waiting for healthy node-exporter baseline" else outcome
        if outcome == "eligible":
            message = "The cluster maintainer verified this update against its current review checks."
        else:
            message = f"**Cluster maintainer review**\n\n{reason[0].upper()}{reason[1:]}."
        body = f"<!-- cluster-maintainer:human-review:{ownership} -->\n{message}"
        if note is None:
            self.github.request(f"{issue}/comments", {"body": body})
        elif note["body"] != body:
            self.github.request(f"{SOURCE}/issues/comments/{note['id']}", {"body": body}, "PATCH")

        # In non-major scope a PR that only waits (for CI, the window, a healthy cluster) needs nobody.
        waiting = SCOPE == "non-major" and outcome.startswith(("waiting", "awaiting"))
        if labeled and (outcome == "eligible" or (waiting and ownership == "managed")):
            self.github.request(f"{issue}/labels/{REVIEW_LABEL}", method="DELETE")
        elif outcome != "eligible" and not waiting and not labeled:
            self.ensure_label()
            self.github.request(f"{issue}/labels", {"labels": [REVIEW_LABEL]})
        return outcome


class CIRetries:
    def __init__(self, github):
        self.github = github
        self.enabled = True

    def process(self, pr, base):
        if not self.enabled or policy_hold(pr):
            return
        github = self.github
        number, head = pr["number"], pr["head"]["sha"]
        endpoint = f"{SOURCE}/actions/runs"
        runs = list(github.pages(f"{endpoint}?event=pull_request&head_sha={head}", "workflow_runs"))
        if not any(run.get("status") == "completed" and run.get("conclusion") in ci_retries.RETRYABLE
                   for run in runs):
            return
        files = list(github.pages(f"{SOURCE}/pulls/{number}/files"))
        due = list(ci_retries.due_retries(runs, files, REPO, BRANCH, number, head, datetime.now(timezone.utc)))
        if not due:
            return
        current = github.request(f"{SOURCE}/pulls/{number}")
        if (current["state"] != "open" or not trusted_origin(current) or current["head"]["sha"] != head
                or policy_hold(current) or branch_head(github) != base):
            return
        comparison = github.request(f"{SOURCE}/compare/{base}...{head}")
        if comparison["merge_base_commit"]["sha"] != base or comparison["behind_by"] != 0:
            return
        for name, run, attempt in due:
            path = f"{endpoint}/{run['id']}"
            fresh = github.request(path)
            if (fresh["status"] != "completed" or fresh["run_attempt"] != run["run_attempt"]
                    or fresh["conclusion"] != run["conclusion"] or fresh["updated_at"] != run["updated_at"]):
                continue
            try:
                github.request(f"{path}/rerun-failed-jobs", method="POST")
            except APIError as exc:
                # GitHub can reject a concurrent rerun or rate-limit the worker.
                # A scope problem must not stop review of the remaining PRs.
                if exc.status not in {403, 404, 409, 422, 429}:
                    raise
                print(json.dumps({"event": "renovate_ci_retry_rejected", "pr": number,
                                  "workflow": name, "run": run["id"], "status": exc.status}), flush=True)
                if exc.status in {403, 404, 429}:
                    self.enabled = False
                    return
                continue
            print(json.dumps({"event": "renovate_ci_retry_requested", "pr": number,
                              "head": head, "workflow": name, "run": run["id"],
                              "retry": attempt}), flush=True)


def reconcile(github, audit, mode, feedback=None):
    base = branch_head(github)
    pull = f"{SOURCE}/pulls"
    seen = set()
    decisions = {}
    retries = CIRetries(github) if mode == "merge" else None
    candidates = list(github.pages(f"{pull}?state=open&base={quote(BRANCH, safe='')}"))
    if mode == "merge" and feedback and reconcile_recovery(github, candidates, base, audit):
        return
    cluster_reading = functools.lru_cache(maxsize=None)(lambda path: node_exporter.kube_get(path))
    for candidate in candidates:
        if not trusted_origin(candidate):
            continue
        number = candidate["number"]
        pr = candidate
        if not policy_hold(candidate) and (SCOPE == "non-major" or not any(
                label["name"] == "manual-review" for label in candidate["labels"])):
            pr = github.request(f"{pull}/{number}")
            if pr["state"] != "open" or not trusted_origin(pr):
                continue
        outcome, version = classify(github, pr, base)
        seen.add(number)
        head = pr["head"]["sha"]
        if retries and outcome != "eligible":
            retries.process(pr, base)
        if feedback and (outcome != "eligible" or mode == "review"):
            if outcome != "eligible":
                try:
                    profile = workload_preflight(github, pr, base)
                except APIError as exc:
                    if exc.status != 404:
                        print(json.dumps({"event": "renovate_preflight_lookup_failed", "pr": number,
                                          "status": exc.status}), flush=True)
                    profile = None
                if profile:
                    print(json.dumps({"event": "renovate_preflight_verified", "pr": number,
                                      "head": head, "base": base, "profile": profile}), flush=True)
                    outcome = f"{outcome}. Isolated {profile} preflight passed"
            outcome = feedback.sync(pr, outcome)
        if outcome:
            decisions[outcome] = decisions.get(outcome, 0) + 1
            audit.record(number, head, base, outcome if outcome != "eligible" else f"eligible ({mode})")
        if outcome != "eligible" or mode != "merge":
            continue
        current = github.request(f"{pull}/{number}")
        if (
            current["state"] != "open" or not trusted_origin(current) or current["head"]["sha"] != head
            or classify(github, current, base) != ("eligible", version) or branch_head(github) != base
        ):
            continue
        if not strict_branch_checks(github):
            hold = "waiting for up-to-date branch protection"
            audit.record(number, head, base, hold)
            if feedback:
                feedback.sync(current, hold)
            continue
        chart = version if isinstance(version, ChartUpdate) else None
        workload = isinstance(version, WorkloadUpdate)
        cluster = version if isinstance(version, rollout_guard.ClusterUpdate) else None
        images, hold = None, ""
        before = None
        if cluster:
            if blocker := rollout_guard.blockers(cluster, cluster_reading, utcnow()):
                hold = f"waiting: {blocker}"
            elif SIGNALS != "off":
                before = rollout_guard.broken()
                found = ["sensors unreadable"] if before is None else sorted(before)
                if found and SIGNALS == "enforce":
                    hold = f"waiting: broken workloads: {', '.join(found[:5])}"
                elif found:
                    audit.record(number, head, base, f"signals (report): would have blocked: {', '.join(found[:5])}")
        else:
            images = (approved_rollout.snapshot(version, base) if workload
                      else node_exporter.snapshot(base, chart.before, chart.profile) if chart
                      else node_exporter.snapshot(base) if version else None)
            if version and not images:
                target = chart.profile if chart else version.profile if workload else "node-exporter"
                hold = f"waiting for healthy {target} baseline"
        if hold:
            audit.record(number, head, base, hold)
            if feedback:
                feedback.sync(current, hold)
            continue
        if version and branch_head(github) != base:
            audit.record(number, head, base, "base changed during rollout preflight")
            continue
        if feedback:
            outcome = feedback.sync(current, "eligible")
            if outcome != "eligible":
                if outcome:
                    audit.record(number, head, base, outcome)
                continue
            if branch_head(github) != base:
                continue
        if chart or cluster:
            owner_comment(github, number, rollout_marker(head, base), create=True)
            if branch_head(github) != base:
                continue
        audit.record(number, head, base, "merge requested")
        try:
            merged = github.request(f"{pull}/{number}/merge", {"sha": head, "merge_method": "squash"}, "PUT")
        except APIError as exc:
            # A refusal of this one PR (a missing permission, a rule) must not stop the others.
            if exc.status not in {403, 405, 409, 422}:
                raise
            audit.record(number, head, base, f"GitHub refused the merge (HTTP {exc.status})")
            continue
        if not merged.get("merged"):
            raise APIError("GitHub did not accept the merge")
        others = [item for item in candidates if item["number"] != number]
        if cluster:
            audit.record(number, head, base, "merged (rollout pending)", merged["sha"])
            verdict = settle(github, current, cluster, merged["sha"], base, audit, before)
            if verdict is False:
                raise APIError("The cluster did not stay healthy after the merge")
            if verdict:
                request_rebase(github, others, merged["sha"], audit)
            return
        if version:
            audit.record(number, head, base, "merged (rollout pending)", merged["sha"])
            verified = (approved_rollout.verify_rollout(version, merged["sha"]) if workload
                        else node_exporter.verify_rollout(merged["sha"], chart.after, images,
                                                          profile=chart.profile) if chart
                        else node_exporter.verify_rollout(merged["sha"], version, images))
            if not verified:
                audit.record(number, head, base, "rollout verification failed", merged["sha"])
                if chart and not prepare_chart_recovery(github, current, merged["sha"], chart, audit, base):
                    github.request(f"{SOURCE}/issues/{number}/labels", {
                        "labels": ["rollout-regression", REVIEW_LABEL],
                    })
                elif workload:
                    hold_and_revert(github, current, merged["sha"], audit, base)
                raise APIError("Workload rollout did not verify")
            audit.record(number, head, base, "rollout verified", merged["sha"])
        else:
            audit.record(number, head, base, "merged (CI-only pilot)", merged["sha"])
        request_rebase(github, others, merged["sha"], audit)
        return

    if mode == "merge":
        request_rebase(github, candidates, base, audit)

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
    global SCOPE, SIGNALS, WRITERS
    try:
        SCOPE = os.environ.get("MAINTAINER_SCOPE", "pilot")
        if SCOPE not in {"pilot", "non-major"}:
            raise ValueError
        SIGNALS = os.environ.get("MAINTAINER_SIGNALS", "off")
        if SIGNALS not in {"off", "report", "enforce"}:
            raise ValueError
        # A mounted GitHub App replaces the token. Its token outlasts a run (activeDeadlineSeconds).
        app = None if mode == "audit" else github_app.installation(
            [REPO], os.environ.get("GITHUB_APP_DIR", github_app.DIRECTORY))
        WRITERS = frozenset({OWNER.casefold()} | ({f"{app.slug}[bot]".casefold()} if app else set()))
        if app:
            repository_token = app.token
        if mode not in {"audit", "review", "merge"} or (mode != "audit" and not repository_token):
            raise ValueError
        repository = GitHub(repository_token)
        audit = JobAudit()
        if project:
            project_number = int(project)
            project_token = os.environ.get("PROJECT_TOKEN")
            if project_number < 1 or not project_token:
                raise ValueError
            audit = AuditProject(GitHub(project_token), project_number)
        feedback = None if mode == "audit" else ReviewFeedback(repository, app and app.slug)
        reconcile(repository, audit, mode, feedback)
    except (APIError, github_app.AppError) as exc:
        print(f"Cluster maintainer: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        # The type and reason are what tell a network blip from a missing permission.
        print(f"Cluster maintainer could not reach GitHub or the cluster: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1
    except (KeyError, ValueError, TypeError, IndexError):
        print("Cluster maintainer failed to verify or record GitHub state.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
