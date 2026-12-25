#!/usr/bin/env python3
"""Propose the vendored schemas rebuilt for what ops/talos_linux pins now.

Run by schema-refresh.yml after `kube_schemas sync --refresh`. It keeps at most one
pull request, on a branch only this script writes, and closes it when the base no
longer differs from the pinned versions.
"""
import json
import subprocess
import sys


BASE = "ops/talos_linux"
BRANCH = "automation/schema-refresh"
TITLE = "feat(schemas): rebuild the kubeconform schemas for the pinned versions"


def changed_files(porcelain):
    return [line[3:] for line in porcelain.splitlines() if line.strip()]


def decide(changed, open_pr):
    if changed:
        return "update" if open_pr else "create"
    return "close" if open_pr else "nothing"


def body(changed, summary):
    files = "\n".join(f"- `{name}`" for name in sorted(changed))
    return (f"Rebuilt by `schema-refresh.yml` for the Kubernetes and chart versions on `{BASE}`.\n\n"
            f"{summary.strip()}\n\n{files}\n\n"
            "A failing Kubeconform check here means a manifest uses a field the pinned "
            "version no longer has.\n")


def checked(run, *command):
    process = run(list(command), capture_output=True, encoding="utf-8")
    if process.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:3])} failed: {process.stderr.strip()[-500:]}")
    return process.stdout


def propose(summary, run=subprocess.run):
    changed = changed_files(checked(run, "git", "status", "--porcelain", "--untracked-files=all",
                                    "--", "schemas"))
    listed = json.loads(checked(run, "gh", "pr", "list", "--state", "open", "--head", BRANCH,
                                "--base", BASE, "--json", "number"))
    number = str(listed[0]["number"]) if listed else None
    action = decide(changed, number)
    if action == "close":
        checked(run, "gh", "pr", "close", number, "--delete-branch", "--comment",
                f"{BASE} already holds the schemas of its pinned versions.")
    elif changed:
        checked(run, "git", "config", "user.name", "github-actions[bot]")
        checked(run, "git", "config", "user.email", "github-actions[bot]@users.noreply.github.com")
        checked(run, "git", "checkout", "-q", "-B", BRANCH)
        checked(run, "git", "add", "--", "schemas")
        checked(run, "git", "commit", "-q", "-m", TITLE, "-m",
                "The pinned Kubernetes or chart versions define other fields than the vendored schemas.")
        checked(run, "git", "push", "-q", "--force", "origin", BRANCH)
        if action == "create":
            checked(run, "gh", "pr", "create", "--base", BASE, "--head", BRANCH,
                    "--title", TITLE, "--body", body(changed, summary))
        else:
            checked(run, "gh", "pr", "edit", number, "--body", body(changed, summary))
    return action


def main():
    summary = open(sys.argv[1], encoding="utf-8").read()
    print(f"schema refresh: {propose(summary)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
