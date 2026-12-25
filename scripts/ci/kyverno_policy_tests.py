#!/usr/bin/env python3
"""Evaluate repository CEL policies with the same Kyverno release as admission.

No cluster or secrets required. Namespace labels, operation and UserInfo are
explicit; the CLI builds admission requests (DELETE has a null object). A skipped
rule cannot pass a positive/negative case. Mutation compares the whole resulting
object, including preservation of explicitly chosen history limits.

A downloaded CLI archive must match the pinned SHA256 and carry the signature of
Kyverno's own release workflow for that tag (cosign, required in CI). Renovate moves
the pins in kyverno-cli-checksums.json together with the Kyverno release.
KYVERNO_CLI may name a locally installed matching binary.
RBAC, API defaulting and webhook registration still need live dry-run checks.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT  # noqa: E402
from kyverno_policy_cases import cases  # noqa: E402

POLICIES = ROOT / "cluster/base/infrastructure/19-kyverno/policies"
# `kyverno test` suites, for what the admission fixtures cannot express (deleting policies,
# repository-wide rules). They run with the same verified CLI, so there is one version to keep.
DECLARATIVE_TESTS = ROOT / ".github/policies/tests"
CHECKSUMS = Path(__file__).with_name("kyverno-cli-checksums.json")
RELEASE_WORKFLOW = "https://github.com/kyverno/kyverno/.github/workflows/release-publish.yaml@refs/tags/"


def check_coverage(policies, fixtures):
    """Every CEL admission policy must have fixtures; image trust has its own CI."""
    names = {p["metadata"]["name"] for p in policies
             if p.get("kind") in ("ValidatingPolicy", "MutatingPolicy")}
    covered = {c["policy"] for c in fixtures}
    errors = []
    if names != covered:
        errors.append(f"missing fixtures: {sorted(names - covered)}; unknown policies: {sorted(covered - names)}")
    for policy in policies:
        if policy.get("kind") == "ValidatingPolicy":
            expected = {c["expected"] for c in fixtures if c["policy"] == policy["metadata"]["name"]}
            if not {"pass", "fail"} <= expected:
                errors.append(f"{policy['metadata']['name']} needs both pass and fail fixtures")
    return errors


def judge_report(report, policy, expected, process="admission review"):
    results = report.get("results", [])
    if len(results) != 1 or results[0].get("policy") != policy:
        return "expected exactly one result for the tested policy"
    row = results[0]
    # The CLI report utility labels by the policy's background-enabled setting,
    # even though apply constructs admission requests for all Kubernetes CEL
    # policies. Identity policies disable background and must retain that setting.
    if row.get("properties", {}).get("process") != process:
        return f"expected report process {process}"
    if row.get("result") != expected:
        return f"expected {expected}, got {row.get('result')}: {row.get('message')}"
    return None


def judge_mutation(resource, expected):
    if resource == expected:
        return None
    if not isinstance(resource, dict):
        return f"expected one mutated resource, got {type(resource).__name__}: {resource!r}"
    actual_history = resource.get("spec", {}).get("revisionHistoryLimit")
    expected_history = expected.get("spec", {}).get("revisionHistoryLimit")
    return ("mutated resource differs from the entire expected object: "
            f"revisionHistoryLimit expected {expected_history!r}, got {actual_history!r}")


def judge_mutation_output(resources, expected, excluded=False):
    if excluded:
        return None if not resources else "excluded mutation produced an output resource"
    return judge_mutation(resources[0] if len(resources) == 1 else resources, expected)


def judge_exclusion(returncode, stdout, stderr, expected):
    # matchConstraints exclusions emit no report; matchConditions exclusions
    # emit a skip result. Empty output is allowed ONLY for an expected exclusion
    # with a clean exit. Every validation policy also has evaluated pass/fail
    # fixtures, so a broken file cannot silently pass through exclusions alone.
    return None if expected == "skip" and returncode == 0 and not stdout.strip() and not stderr.strip() else "missing policy report"


def cli_version_matches(output, version):
    expected = {f"Version: {version}", f"Version: {version.removeprefix('v')}"}
    return any(line.strip() in expected for line in output.splitlines())


def pinned_checksum(checksums, system, version):
    entry = checksums.get(f"{system}_x86_64", {})
    if entry.get("version") != version:
        raise ValueError(f"no {system} checksum for Kyverno {version}: {CHECKSUMS.name} holds "
                         f"{entry.get('version') or 'none'}; it moves in the same update as the controller")
    return entry["sha256"]


def verify_signature(archive, bundle, version, required, which=shutil.which, run=subprocess.run):
    """Require that Kyverno's release workflow signed this archive for this tag."""
    cosign = which("cosign")
    if not cosign:
        if required:
            raise ValueError("cosign is required to verify the Kyverno CLI signature")
        print("cosign is not installed: signature not verified, checksum only", file=sys.stderr)
        return False
    process = run([cosign, "verify-blob", "--bundle", str(bundle),
                   "--certificate-identity", RELEASE_WORKFLOW + version,
                   "--certificate-oidc-issuer", "https://token.actions.githubusercontent.com",
                   str(archive)], capture_output=True, text=True, timeout=120)
    if process.returncode != 0:
        raise ValueError(f"Kyverno CLI signature verification failed: {process.stderr[-500:]}")
    return True


def download(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def install_cli(directory, version):
    override = os.environ.get("KYVERNO_CLI")
    if override:
        binary = Path(override).resolve()
    else:
        system = platform.system().lower()
        if system not in ("linux", "windows") or platform.machine().lower() not in ("amd64", "x86_64"):
            raise ValueError("set KYVERNO_CLI to a matching binary on this platform")
        checksum = pinned_checksum(json.loads(CHECKSUMS.read_text()), system, version)
        archive_name = f"kyverno-cli_{version}_{system}_x86_64." + ("zip" if system == "windows" else "tar.gz")
        url = f"https://github.com/kyverno/kyverno/releases/download/{version}/{archive_name}"
        archive = download(url)
        if hashlib.sha256(archive).hexdigest() != checksum:
            raise ValueError("Kyverno CLI archive checksum mismatch")
        signed, bundle_file = directory / archive_name, directory / f"{archive_name}.sigstore.json"
        signed.write_bytes(archive)
        bundle_file.write_bytes(download(f"{url}.sigstore.json"))
        verify_signature(signed, bundle_file, version, required=bool(os.environ.get("CI")))
        binary = directory / ("kyverno.exe" if system == "windows" else "kyverno")
        # Extract only the binary, never arbitrary archive paths.
        if system == "windows":
            with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                content = bundle.read("kyverno.exe")
        else:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
                content = bundle.extractfile("kyverno").read()
        binary.write_bytes(content)
        binary.chmod(0o755)
    found = subprocess.run([str(binary), "version"], capture_output=True, text=True, check=True).stdout
    if not cli_version_matches(found, version):
        raise ValueError(f"CLI must match admission controller {version}; got {found.strip()}")
    return binary


def evaluate(binary, policy_path, policy, case, directory):
    resource = directory / "resource.yaml"
    values = directory / "values.yaml"
    user = directory / "user.yaml"
    output = directory / "mutation.yaml"
    namespace = case["resource"]["metadata"].get("namespace", "default")
    resource.write_text(yaml.safe_dump(case["resource"]), encoding="utf-8")
    values.write_text(yaml.safe_dump({"apiVersion": "cli.kyverno.io/v1alpha1", "kind": "Values",
                                    "metadata": {"name": "fixture"},
                                    "namespaceSelector": [{"name": namespace, "labels": {
                                        "kubernetes.io/metadata.name": namespace}}],
                                    "globalValues": {"request.operation": case["operation"]}}), encoding="utf-8")
    user.write_text(yaml.safe_dump({"apiVersion": "cli.kyverno.io/v1alpha1", "kind": "UserInfo",
                                  "metadata": {"name": "fixture"},
                                  "userInfo": {"username": case["username"]}}), encoding="utf-8")
    command = [str(binary), "apply", str(policy_path), "-r", str(resource), "-f", str(values),
               "-u", str(user), "--remove-color"]
    mutating = policy["kind"] == "MutatingPolicy"
    if mutating:
        output.unlink(missing_ok=True)
        command += ["--output", str(output)]
    else:
        if policy["spec"]["validationActions"] != [case["action"]]:
            return f"expected validationActions [{case['action']}]"
        command += ["--policy-report", "--output-format", "json"]
    process = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=30)
    # Denied fixtures can produce a nonzero exit. Only an actual fail report
    # counts; compilation/CLI errors never satisfy a negative fixture.
    try:
        if mutating:
            if process.returncode != 0:
                return f"mutation failed: {process.stdout} {process.stderr}"
            docs = ([d for d in yaml.safe_load_all(output.read_text(encoding="utf-8")) if d is not None]
                    if output.exists() else [])
            return judge_mutation_output(docs, case["expected"], case.get("expect_no_output", False))
        if not process.stdout.strip():
            return judge_exclusion(process.returncode, process.stdout, process.stderr, case["expected"])
        label = "background scan" if policy["spec"].get("evaluation", {}).get("background", {}).get("enabled", True) else "admission review"
        return judge_report(json.loads(process.stdout), case["policy"], case["expected"], label)
    except (ValueError, OSError) as error:
        return f"invalid CLI output: {error}: {process.stdout[:300]} {process.stderr[:300]}"


def run_declarative(binary, run=subprocess.run):
    """Error text when a suite fails or none is found, else None."""
    process = run([str(binary), "test", str(DECLARATIVE_TESTS), "--require-tests", "--remove-color"],
                  capture_output=True, text=True, encoding="utf-8", timeout=600)
    print(process.stdout)
    if process.returncode == 0:
        return None
    return f"kyverno test failed with exit code {process.returncode}: {process.stderr[-2000:]}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy-dir", type=Path, default=POLICIES, help="alternate policies for regression verification")
    args = parser.parse_args()
    files = {}
    for path in args.policy_dir.glob("*.yaml"):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if doc and doc.get("kind") in ("ValidatingPolicy", "MutatingPolicy"):
                files[doc["metadata"]["name"]] = (path, doc)
    fixtures = cases()
    errors = check_coverage([doc for _, doc in files.values()], fixtures)
    if errors:
        print("\n".join(errors))
        return 1
    release = yaml.safe_load((POLICIES.parent / "helmrelease.yaml").read_text(encoding="utf-8"))
    version = release["spec"]["values"]["admissionController"]["container"]["image"]["tag"]
    with tempfile.TemporaryDirectory(prefix="kyverno-policy-tests-") as temporary:
        directory = Path(temporary)
        binary = install_cli(directory, version)
        print(f"Evaluating {len(fixtures)} admission fixtures with Kyverno {version}")
        for case in fixtures:
            path, policy = files[case["policy"]]
            error = evaluate(binary, path, policy, case, directory)
            if error:
                errors.append(f"{case['policy']}: {case['label']}: {error}")
                print(f"FAIL {errors[-1]}")
        print(f"{len(fixtures) - len(errors)}/{len(fixtures)} fixtures passed across {len(files)} CEL policies")
        if error := run_declarative(binary):
            errors.append(error)
            print(f"FAIL {error}")
    return int(bool(errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"Policy regression check failed: {error}", file=sys.stderr)
        sys.exit(1)
