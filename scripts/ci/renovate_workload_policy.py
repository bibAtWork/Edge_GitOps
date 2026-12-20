"""Decide from a PR diff alone whether a workload image update may auto-merge.

This module is pure: it imports nothing from the repository, because the cluster
maintainer mounts this exact file next to its own code. CI attestation and the
maintainer therefore apply one rule instead of two copies that can drift.

A workload update qualifies when the diff touches exactly the files of one
profile and changes nothing but that profile's image reference, forward, within
the same major and minor version. Anything else, including a changed digest
format or an extra edited line, does not qualify and stays with a human.
"""

import re
from dataclasses import dataclass

DAGSTER = "cluster/base/applications/lakehouse/dagster.yaml"
OTEL = "cluster/base/infrastructure/03-otel-collector"
AWS_CLI_JOB = "cluster/base/infrastructure/01-seaweedfs/bucket-init-job.yaml"
LOCAL_PATH = "cluster/base/infrastructure/00-local-path-provisioner/local-path-provisioner.yaml"


@dataclass(frozen=True)
class Policy:
    profile: str
    repository: str
    # filename -> number of image lines the update must change in that file
    files: tuple
    pinned_by_digest: bool
    # "patch": same major and minor. "minor": same major only, for tools whose routine
    # releases are minors and whose isolated CI smoke test exercises the real call path.
    step: str = "patch"
    # Some projects tag releases `v1.2.3`. The prefix is part of the reference, not the version.
    tag_prefix: str = ""


@dataclass(frozen=True)
class WorkloadUpdate:
    profile: str
    old: str
    new: str


POLICIES = (
    Policy("dagster", "docker.io/dagster/dagster-k8s", ((DAGSTER, 3),), True),
    Policy("otel", "otel/opentelemetry-collector-contrib",
           ((f"{OTEL}/daemonset.yaml", 1), (f"{OTEL}/gateway-deployment.yaml", 1)), False),
    # The bucket bootstrap Job runs the S3 calls the smoke test replays in isolation,
    # and Flux re-creates it on every image change, so the rollout is itself a test.
    Policy("aws-cli", "amazon/aws-cli", ((AWS_CLI_JOB, 1),), False, step="minor"),
    # Every rollout is replayed in CI on the candidate image and again on the cluster by a
    # canary that creates and deletes a real volume. Pre-1.0 minors change behaviour, so
    # only the patch level (0.0.x) qualifies.
    Policy("local-path", "docker.io/rancher/local-path-provisioner", ((LOCAL_PATH, 1),), False,
           tag_prefix="v"),
)


def parse_image(line, policy):
    """Return (reference, (major, minor, patch)) for a changed `image:` line, else None."""
    digest = r"@sha256:[0-9a-f]{64}" if policy.pinned_by_digest else ""
    match = re.fullmatch(
        rf"\s+image: ({re.escape(policy.repository)}:{re.escape(policy.tag_prefix)}(\d+)\.(\d+)\.(\d+){digest})",
        line)
    return (match[1], tuple(int(part) for part in match.groups()[1:4])) if match else None


def changed_lines(patch):
    """Split a unified-diff patch into removed and added lines, or None if it is malformed."""
    removed, added = [], []
    for line in patch.splitlines():
        if not line or line.startswith((" ", "@@", "\\")):
            continue
        if line[0] == "-":
            removed.append(line[1:])
        elif line[0] == "+":
            added.append(line[1:])
        else:
            return None
    return removed, added


def workload_update(files):
    """Return the WorkloadUpdate a PR's file list describes, or None if it does not qualify."""
    if not files or any(item.get("status") != "modified" or not isinstance(item.get("patch"), str)
                        or not isinstance(item.get("filename"), str) for item in files):
        return None
    names = [item["filename"] for item in files]
    policy = next((p for p in POLICIES if set(names) == {name for name, _ in p.files}), None)
    if policy is None or len(set(names)) != len(names):
        return None
    expected = dict(policy.files)
    olds, news = set(), set()
    for item in files:
        lines = changed_lines(item["patch"])
        if lines is None:
            return None
        removed, added = lines
        count = expected[item["filename"]]
        if len(removed) != count or len(added) != count:
            return None
        olds.update(parse_image(line, policy) or (None, None) for line in removed)
        news.update(parse_image(line, policy) or (None, None) for line in added)
    if len(olds) != 1 or len(news) != 1:
        return None
    (old, old_version), (new, new_version) = next(iter(olds)), next(iter(news))
    if old is None or new is None:
        return None
    # A new minor line can change behaviour the smoke checks do not cover, so most
    # profiles stay on patch releases.
    depth = 2 if policy.step == "patch" else 1
    if new_version[:depth] != old_version[:depth] or new_version <= old_version:
        return None
    return WorkloadUpdate(policy.profile, old, new)
