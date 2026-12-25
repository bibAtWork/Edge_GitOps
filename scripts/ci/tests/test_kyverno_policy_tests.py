from contextlib import redirect_stderr
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kyverno_policy_tests import check_coverage, cli_version_matches, judge_exclusion, judge_mutation, judge_mutation_output, judge_report  # noqa: E402
from kyverno_policy_tests import DECLARATIVE_TESTS, run_declarative  # noqa: E402
import kyverno_policy_tests as runner  # noqa: E402


class SignedDownloadTests(unittest.TestCase):
    VERSION = "v9.9.9"
    ARCHIVE = b"not really an archive"

    def checksums(self, version=None, digest=None):
        entry = {"version": version or self.VERSION, "sha256": digest or hashlib.sha256(self.ARCHIVE).hexdigest()}
        return {"linux_x86_64": entry, "windows_x86_64": entry}

    def verify(self, returncode=0, cosign="/bin/cosign", required=True):
        self.command = None

        def run(command, **kwargs):
            self.command = command
            return SimpleNamespace(returncode=returncode, stdout="", stderr="no matching signature")

        with redirect_stderr(io.StringIO()):
            return runner.verify_signature("a.tar.gz", "a.sigstore.json", self.VERSION, required,
                                           which=lambda _: cosign, run=run)

    def test_the_signature_must_be_the_release_workflow_of_that_tag(self):
        self.assertTrue(self.verify())
        self.assertEqual(self.command, [
            "/bin/cosign", "verify-blob", "--bundle", "a.sigstore.json", "--certificate-identity",
            "https://github.com/kyverno/kyverno/.github/workflows/release-publish.yaml@refs/tags/v9.9.9",
            "--certificate-oidc-issuer", "https://token.actions.githubusercontent.com", "a.tar.gz"])

    def test_a_failed_verification_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "no matching signature"):
            self.verify(returncode=1)

    def test_ci_requires_cosign_and_a_workstation_may_go_without(self):
        with self.assertRaisesRegex(ValueError, "cosign is required"):
            self.verify(cosign=None)
        self.assertFalse(self.verify(cosign=None, required=False))
        self.assertIsNone(self.command)

    def test_the_checksum_must_be_pinned_for_the_deployed_release(self):
        self.assertEqual(runner.pinned_checksum(self.checksums(), "linux", self.VERSION),
                         self.checksums()["linux_x86_64"]["sha256"])
        for checksums in (self.checksums(version="v9.9.8"), {}):
            with self.assertRaisesRegex(ValueError, "no linux checksum"):
                runner.pinned_checksum(checksums, "linux", self.VERSION)

    def install(self, directory, checksums, ci, verify):
        pinned = directory / "pins.json"
        pinned.write_text(json.dumps(checksums), encoding="utf-8")
        self.fetched = []

        def download(url):
            self.fetched.append(url.rsplit("/", 1)[-1])
            return b"{}" if url.endswith(".sigstore.json") else self.ARCHIVE

        environment = {"CI": "true"} if ci else {}
        with patch.object(runner, "CHECKSUMS", pinned), patch.object(runner, "download", download), \
                patch.object(runner, "verify_signature", verify), patch.dict(os.environ, environment, clear=True), \
                patch.object(runner.platform, "system", return_value="Linux"), \
                patch.object(runner.platform, "machine", return_value="x86_64"):
            return runner.install_cli(directory, self.VERSION)

    def test_nothing_is_unpacked_from_an_archive_that_fails_either_check(self):
        def refuse(*args, **kwargs):
            raise ValueError("signature verification failed")

        for name, checksums, verify, message in (
                ("another digest", self.checksums(digest="0" * 64), lambda *a, **k: True, "checksum mismatch"),
                ("unsigned", self.checksums(), refuse, "signature verification failed")):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, message):
                    self.install(Path(directory), checksums, True, verify)
                self.assertFalse((Path(directory) / "kyverno").exists())

    def test_the_downloaded_bytes_and_their_bundle_are_what_is_verified(self):
        seen = []

        def verify(archive, bundle, version, required):
            seen.append((archive.read_bytes(), bundle.read_bytes(), version, required))
            raise ValueError("stop before unpacking")

        for ci in (True, False):
            with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "stop"):
                self.install(Path(directory), self.checksums(), ci, verify)
        self.assertEqual(seen, [(self.ARCHIVE, b"{}", self.VERSION, True), (self.ARCHIVE, b"{}", self.VERSION, False)])
        self.assertEqual(self.fetched, ["kyverno-cli_v9.9.9_linux_x86_64.tar.gz",
                                        "kyverno-cli_v9.9.9_linux_x86_64.tar.gz.sigstore.json"])


class RenovateMovesTheCliPins(unittest.TestCase):
    def test_each_platform_pin_is_one_renovate_reads(self):
        config = json.loads((runner.ROOT / "renovate.json").read_text(encoding="utf-8"))
        manager = next(m for m in config["customManagers"] if m.get("depNameTemplate") == "kyverno/kyverno")
        self.assertEqual(manager["datasourceTemplate"], "github-release-attachments")
        self.assertTrue(re.search(manager["managerFilePatterns"][0].strip("/"),
                                  runner.CHECKSUMS.relative_to(runner.ROOT).as_posix()))
        text = runner.CHECKSUMS.read_text(encoding="utf-8")
        found = [(m["currentValue"], m["currentDigest"])
                 for m in re.finditer(manager["matchStrings"][0].replace("(?<", "(?P<"), text)]
        pins = json.loads(text)
        self.assertEqual(found, [(pin["version"], pin["sha256"]) for pin in pins.values()])
        self.assertEqual(sorted(pins), ["linux_x86_64", "windows_x86_64"])

    def test_the_cli_moves_with_the_controller(self):
        config = json.loads((runner.ROOT / "renovate.json").read_text(encoding="utf-8"))
        rule = next(r for r in config["packageRules"] if r.get("groupName") == "kyverno")
        self.assertIn("kyverno/kyverno", rule["matchPackageNames"])


def report(result="pass", process="admission review"):
    return {"results": [{"policy": "fixture", "result": result, "properties": {"process": process}}]}


class DeclarativeSuiteTests(unittest.TestCase):
    def run_with(self, returncode):
        self.command = None

        def run(command, **kwargs):
            self.command = command
            return type("Process", (), {"returncode": returncode, "stdout": "", "stderr": "boom"})()

        return run_declarative("kyverno", run)

    def test_every_suite_runs_and_an_empty_run_fails(self):
        self.assertIsNone(self.run_with(0))
        self.assertEqual(self.command[:3], ["kyverno", "test", str(DECLARATIVE_TESTS)])
        self.assertIn("--require-tests", self.command)
        self.assertTrue(list(DECLARATIVE_TESTS.rglob("kyverno-test.yaml")))

    def test_a_failed_suite_is_an_error(self):
        self.assertIn("boom", self.run_with(1))


class KyvernoPolicyTests(unittest.TestCase):
    def test_cli_version_accepts_exact_upstream_formats(self):
        self.assertTrue(cli_version_matches("Version: 1.20.0\n", "v1.20.0"))
        self.assertTrue(cli_version_matches("Version: v1.20.0\n", "v1.20.0"))
        self.assertFalse(cli_version_matches("Version: v1.20.1\n", "v1.20.0"))
        self.assertFalse(cli_version_matches("Version: v1.20.0-rc.1\n", "v1.20.0"))

    def test_expected_results(self):
        for result in ("pass", "fail", "skip"):
            self.assertIsNone(judge_report(report(result), "fixture", result))

    def test_skip_does_not_satisfy_denied_or_allowed_case(self):
        for expected in ("pass", "fail"):
            self.assertIsNotNone(judge_report(report("skip"), "fixture", expected))

    def test_compilation_error_is_not_expected_denial(self):
        self.assertIsNotNone(judge_report(report("error"), "fixture", "fail"))

    def test_empty_or_wrong_policy_result_cannot_pass(self):
        self.assertIsNotNone(judge_report({"results": []}, "fixture", "pass"))
        self.assertIsNotNone(judge_report(report(), "another", "pass"))

    def test_identity_policies_must_retain_background_disabled_setting(self):
        self.assertIsNotNone(judge_report(report(process="background scan"), "fixture", "pass"))

    def test_empty_output_requires_clean_exit_and_expected_exclusion(self):
        self.assertIsNone(judge_exclusion(0, "", "", "skip"))
        self.assertIsNotNone(judge_exclusion(0, "", "", "pass"))
        self.assertIsNotNone(judge_exclusion(0, "", "", "fail"))
        self.assertIsNotNone(judge_exclusion(1, "", "", "skip"))
        self.assertIsNotNone(judge_exclusion(0, "", "compile error", "skip"))

    def test_every_new_cel_policy_needs_cases(self):
        policies = [{"kind": "ValidatingPolicy", "metadata": {"name": "fixture"}},
                    {"kind": "MutatingPolicy", "metadata": {"name": "new"}}]
        self.assertTrue(check_coverage(policies, [{"policy": "fixture", "expected": "pass"}]))
        self.assertFalse(check_coverage(policies, [{"policy": "fixture", "expected": "pass"},
                                                 {"policy": "fixture", "expected": "fail"},
                                                 {"policy": "new", "expected": {}}]))

    def test_exclusion_only_suite_cannot_pass(self):
        policies = [{"kind": "ValidatingPolicy", "metadata": {"name": "fixture"}}]
        self.assertTrue(check_coverage(policies, [{"policy": "fixture", "expected": "skip"}]))

    def test_whole_mutated_resource_is_checked(self):
        expected = {"metadata": {"name": "fixture"}, "spec": {"revisionHistoryLimit": 3, "replicas": 1}}
        self.assertIsNone(judge_mutation(expected, deepcopy(expected)))
        changed = deepcopy(expected)
        changed["spec"]["replicas"] = 0
        self.assertIsNotNone(judge_mutation(changed, expected))

    def test_excluded_mutation_requires_no_output(self):
        expected = {"spec": {"revisionHistoryLimit": 10}}
        self.assertIsNone(judge_mutation_output([], expected, excluded=True))
        self.assertIsNotNone(judge_mutation_output([expected], expected, excluded=True))
        self.assertIsNotNone(judge_mutation_output([], expected))
