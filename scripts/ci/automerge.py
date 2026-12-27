#!/usr/bin/env python3
"""The steps of .github/workflows/trivy-automerge.yml.

Which checkout a step runs from is part of its safety. This file always comes
from the base branch: the gate job checks it out into .gate/ beside the pull
request's head, and the jobs with write access check out only the scanned base.
The image gate itself runs from the pull request's head, in the gate job.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]  # the checkout this file belongs to
REPORT = "/tmp/image-gate.md"
LOCKFILE = ".github/renovate-coverage/package-lock.json"


def run(command, check=True, capture=False, cwd=None):
    return subprocess.run(command, check=check, text=True, cwd=cwd,
                          stdout=subprocess.PIPE if capture else None)


def write_output(env, name, value):
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
        handle.write(f"{name}={value}\n")


def gate_command(env, base):
    command = ["python3", "scripts/pr-image-gate.py", "--base", base, "--head", "HEAD",
               "--scan", "--helm", "helm", "--trivy", "trivy", "--crane", "crane"]
    for label in json.loads(env["LABELS"]):
        command += ["--label", label]
    return command + ["--json", "/tmp/image-gate.json", "--report", REPORT,
                      "--github-output", env["GITHUB_OUTPUT"], "--quiet"]


def gate(env, run=run):
    """Resolve every changed image and decide. Runs in the pull request's checkout."""
    base = run(["git", "rev-parse", "--verify", f"refs/remotes/origin/{env['BASE_REF']}"],
               capture=True).stdout.strip()
    write_output(env, "scanned_base", base)
    run(gate_command(env, base))
    print("── verdict ──", flush=True)
    run(["cat", REPORT])


def chart_review(env, run=run):
    """Exit status 2 is the review's ordinary "keep holding", not an error."""
    result = run(["python3", str(HERE / "renovate_chart_review.py"),
                  "--base", env["BASE_SHA"], "--head", env["HEAD_SHA"]], check=False, capture=True)
    if result.returncode == 0:
        write_output(env, "version", result.stdout.strip())
        return
    print(result.stdout, end="")
    if result.returncode != 2:
        sys.exit(result.returncode)


def result_section(should_merge, policy, readiness):
    """What the gate job as a whole decided. The image check is only the first of
    its checks, so its own verdict must not read as the decision."""
    reasons = []
    if should_merge != "true":
        reasons.append("the image check does not approve it")
    if policy == "failure":
        reasons.append("the upgrade version policy refuses it (see the job log)")
    if readiness == "failure":
        reasons.append("the new Talos or Kubernetes minor is not ready yet; it is evaluated again daily")
    if not reasons:
        if policy == "success" and readiness == "success":
            return "### ✅ Passed the gate"
        reasons.append("a check of the gate did not finish (see the job log)")
    return "\n".join(["### ⏸️ Held by the gate", *(f"- {reason}" for reason in reasons)])


def comment(env, run=run, report=REPORT):
    if "SHOULD_MERGE" in env:
        with open(report, "a", encoding="utf-8") as handle:
            handle.write("\n\n" + result_section(env["SHOULD_MERGE"], env.get("POLICY_OUTCOME"),
                                                  env.get("READINESS_OUTCOME")) + "\n")
    run(["python3", "-I", str(HERE / "pr_comment.py"), "--repo", env["GITHUB_REPOSITORY"],
         "--pr", env["PR"], "--body-file", report])


def label_high(env, run=run):
    run(["gh", "label", "create", "cvss-high", "--color", "B60205",
         "--description", "Proposed image still has HIGH or CRITICAL findings", "--force"])
    run(["gh", "pr", "edit", env["PR"], "--add-label", "cvss-high"])


def ci_command(env, extra=(), retry=True):
    """Wait for the required CI of the exact head and base. Interrupted runs are
    retried here only while the cluster's worker does not own merging."""
    command = ["python3", "-m", "scripts.ci.renovate_ci", "--pr", env["PR"], "--head", env["HEAD_SHA"],
               "--base", env["BASE_SHA"], "--wait", "600", *extra]
    if retry and env.get("MERGE_OWNER") != "cluster":
        command.append("--retry-interrupted")
    return command


def wait_ci(env, run=run):
    run(ci_command(env), cwd=REPO_ROOT)


def merge(env, run=run):
    run(["gh", "pr", "merge", env["PR"], "--repo", env["GITHUB_REPOSITORY"], "--squash",
         "--match-head-commit", env["HEAD_SHA"],
         "--subject", "chore(deps): auto-merge CI-gated update", "--delete-branch"])


def post_status(env, run, context, description):
    target = (f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/"
              f"{env['GITHUB_RUN_ID']}/attempts/{env['GITHUB_RUN_ATTEMPT']}")
    run(["gh", "api", f"repos/{env['GITHUB_REPOSITORY']}/statuses/{env['HEAD_SHA']}",
         "-f", "state=success", "-f", f"context={context}/{env['BASE_SHA']}",
         "-f", f"description={description}", "-f", f"target_url={target}"])


def audit_lockfile(env, run):
    """A changed Renovate coverage lockfile is audited before anything is attested."""
    run(["git", "fetch", "origin", env["HEAD_SHA"]])
    changed = run(["git", "diff", "--quiet", env["BASE_SHA"], env["HEAD_SHA"], "--", LOCKFILE], check=False)
    if changed.returncode == 0:
        return
    with tempfile.TemporaryDirectory() as directory:
        for name in ("package.json", "package-lock.json"):
            content = run(["git", "show", f"{env['HEAD_SHA']}:.github/renovate-coverage/{name}"],
                          capture=True).stdout
            (Path(directory) / name).write_text(content, encoding="utf-8")
        run(["npm", "audit", "--prefix", directory, "--omit=dev", "--audit-level=moderate",
             "--ignore-scripts"])


def attest_update(env, run=run):
    audit_lockfile(env, run)
    post_status(env, run, "renovate/verified", "Exact-head CI and image gate passed")


def attest_chart(env, run=run):
    run(ci_command(env, extra=["--reviewed-chart"]), cwd=REPO_ROOT)
    post_status(env, run, "renovate/reviewed-node-exporter", f"Equivalent node-exporter chart {env['VERSION']}")


def attest_workload(env, run=run):
    run(ci_command(env, extra=["--reviewed-workload"], retry=False), cwd=REPO_ROOT)
    post_status(env, run, "renovate/approved-workload", "Exact-head CI and workload image scan passed")


STEPS = {"gate": gate, "chart-review": chart_review, "comment": comment, "label-high": label_high,
         "wait-ci": wait_ci, "merge": merge, "attest-update": attest_update,
         "attest-chart": attest_chart, "attest-workload": attest_workload}


def main(argv):
    if len(argv) != 2 or argv[1] not in STEPS:
        print(f"usage: automerge.py {'|'.join(STEPS)}", file=sys.stderr)
        return 2
    try:
        STEPS[argv[1]](os.environ)
    except subprocess.CalledProcessError as error:
        print(f"::error::{' '.join(map(str, error.cmd))[:200]} exited {error.returncode}")
        return error.returncode or 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
