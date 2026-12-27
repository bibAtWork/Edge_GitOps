"""Tests for the steps of the merge gate workflow (scripts/ci/automerge.py)."""
import importlib.util
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import automerge  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = (ROOT / ".github/workflows/trivy-automerge.yml").read_text(encoding="utf-8")


class Runner:
    """Records commands; answers git and fails where told to."""

    def __init__(self, fail=(), codes=None, output=""):
        self.commands, self.fail, self.codes, self.output = [], fail, codes or {}, output

    def __call__(self, command, check=True, capture=False, cwd=None):
        self.commands.append(command)
        key = next((k for k in (*self.fail, *self.codes) if k in " ".join(command)), None)
        code = 1 if key in self.fail else self.codes.get(key, 0)
        if check and code:
            raise subprocess.CalledProcessError(code, command)
        return subprocess.CompletedProcess(command, code, stdout=self.output)

    def ran(self, fragment):
        return [c for c in self.commands if fragment in " ".join(c)]


class Base(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.out = Path(self.directory.name) / "out"
        self.out.write_text("", encoding="utf-8")
        self.env = {"PR": "7", "HEAD_SHA": "h" * 40, "BASE_SHA": "b" * 40, "VERSION": "4.9.1",
                    "GITHUB_REPOSITORY": "o/r", "GITHUB_SERVER_URL": "https://github.example",
                    "GITHUB_RUN_ID": "11", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_OUTPUT": str(self.out),
                    "MERGE_OWNER": "cluster", "BASE_REF": "ops/talos_linux",
                    "LABELS": '["renovate","minor-update"]'}


class Gate(Base):
    def test_every_label_and_the_resolved_base_reach_the_image_gate(self):
        runner = Runner(output="abc123\n")
        automerge.gate(self.env, run=runner)
        command = runner.ran("pr-image-gate.py")[0]
        self.assertEqual(command[command.index("--base") + 1], "abc123")
        self.assertEqual([command[i + 1] for i, a in enumerate(command) if a == "--label"],
                         ["renovate", "minor-update"])
        self.assertIn("--scan", command)
        self.assertEqual(self.out.read_text(encoding="utf-8"), "scanned_base=abc123\n")

    def test_a_failing_image_gate_fails_the_step(self):
        with self.assertRaises(subprocess.CalledProcessError):
            automerge.gate(self.env, run=Runner(fail=("pr-image-gate.py",)))


class ChartReview(Base):
    def test_only_a_passing_review_sets_the_version(self):
        automerge.chart_review(self.env, run=Runner(output="4.9.1\n"))
        self.assertEqual(self.out.read_text(encoding="utf-8"), "version=4.9.1\n")

    def test_a_hold_is_not_an_error_and_attests_nothing(self):
        automerge.chart_review(self.env, run=Runner(codes={"renovate_chart_review": 2}, output="held"))
        self.assertEqual(self.out.read_text(encoding="utf-8"), "")

    def test_any_other_exit_status_fails(self):
        with self.assertRaises(SystemExit) as failure:
            automerge.chart_review(self.env, run=Runner(codes={"renovate_chart_review": 1}))
        self.assertEqual(failure.exception.code, 1)


class WaitAndAttest(Base):
    def test_interrupted_runs_are_retried_only_while_the_cluster_does_not_merge(self):
        self.assertNotIn("--retry-interrupted", automerge.ci_command(self.env))
        self.assertIn("--retry-interrupted", automerge.ci_command(self.env | {"MERGE_OWNER": ""}))
        self.assertNotIn("--retry-interrupted",
                         automerge.ci_command(self.env | {"MERGE_OWNER": ""}, retry=False))

    def test_each_attestation_has_its_own_context_on_the_scanned_base(self):
        for step, context in ((automerge.attest_update, "renovate/verified"),
                              (automerge.attest_chart, "renovate/reviewed-node-exporter"),
                              (automerge.attest_workload, "renovate/approved-workload")):
            runner = Runner()
            step(self.env, run=runner)
            status = runner.ran("statuses")[0]
            self.assertIn(f"context={context}/{'b' * 40}", status)
            self.assertIn(f"repos/o/r/statuses/{'h' * 40}", status)
            self.assertIn("target_url=https://github.example/o/r/actions/runs/11/attempts/2", status)

    def test_no_attestation_without_green_ci(self):
        for step in (automerge.attest_chart, automerge.attest_workload):
            runner = Runner(fail=("renovate_ci",))
            with self.assertRaises(subprocess.CalledProcessError):
                step(self.env, run=runner)
            self.assertEqual(runner.ran("statuses"), [])

    def test_an_unchanged_lockfile_is_not_audited(self):
        runner = Runner()
        automerge.attest_update(self.env, run=runner)
        self.assertEqual(runner.ran("npm audit"), [])

    def test_a_vulnerable_lockfile_blocks_the_attestation(self):
        runner = Runner(codes={"git diff": 1}, fail=("npm audit",))
        with self.assertRaises(subprocess.CalledProcessError):
            automerge.attest_update(self.env, run=runner)
        self.assertEqual(runner.ran("statuses"), [])

    def test_the_merge_is_pinned_to_the_checked_head(self):
        runner = Runner()
        automerge.merge(self.env, run=runner)
        self.assertEqual(runner.commands[0][runner.commands[0].index("--match-head-commit") + 1], "h" * 40)


class Result(unittest.TestCase):
    def test_passed_only_when_every_check_passed(self):
        self.assertIn("Passed", automerge.result_section("true", "success", "success"))

    def test_each_holding_check_is_named(self):
        for arguments, word in ((("false", "skipped", "success"), "image check"),
                                (("true", "failure", "success"), "version policy"),
                                (("true", "success", "failure"), "not ready yet")):
            section = automerge.result_section(*arguments)
            self.assertIn("Held", section, arguments)
            self.assertIn(word, section, arguments)
            self.assertNotIn("Passed", section, arguments)

    def test_a_check_that_never_ran_is_not_a_pass(self):
        for arguments in (("true", "success", "skipped"), ("true", "skipped", "success"), ("true", None, None)):
            self.assertIn("Held", automerge.result_section(*arguments), arguments)

    def test_the_result_ends_the_posted_report(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.md"
            report.write_text("## heading\n", encoding="utf-8")
            runner = Runner()
            env = {"GITHUB_REPOSITORY": "o/r", "PR": "5", "SHOULD_MERGE": "true",
                   "POLICY_OUTCOME": "success", "READINESS_OUTCOME": "failure"}
            automerge.comment(env, run=runner, report=str(report))
            self.assertIn("Held by the gate", report.read_text(encoding="utf-8"))
            self.assertEqual(runner.commands[0][-1], str(report))


class Workflow(unittest.TestCase):
    def test_the_report_is_posted_after_every_check_and_when_one_holds(self):
        gate_job = WORKFLOW.split("\n  trivy-gate:", 1)[1].split("\n  merge:", 1)[0]
        post = gate_job.index("- name: Post image gate report")
        for step in ("id: decision", "id: policy", "id: readiness"):
            self.assertLess(gate_job.index(step), post, step)
        self.assertIn("!cancelled()", gate_job[post:])
        for name in ("steps.policy.outcome", "steps.readiness.outcome", "steps.decision.outputs.should_merge"):
            self.assertIn(name, gate_job[post:])
        # The scores are appended to the file the report is posted from.
        self.assertIn(f"UPGRADE_REPORT: {automerge.REPORT}", gate_job)

    def test_every_renovate_update_is_scanned_majors_included(self):
        condition = WORKFLOW.split("\n  trivy-gate:", 1)[1].split("runs-on:", 1)[0]
        # A filter on the PR's labels left major updates without any CVE report.
        self.assertNotIn("github.event.pull_request.labels", condition)
        lists = re.findall(r"fromJSON\('(\[[^\]]*\])'\)", WORKFLOW)
        self.assertEqual(len(lists), 2)
        for names in lists:
            self.assertIn('"major-update"', names)

    def test_a_scanned_major_is_still_never_approved(self):
        spec = importlib.util.spec_from_file_location("pr_image_gate", ROOT / "scripts/pr-image-gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        for labels in (["major-update"], []):
            verdict = gate.evaluate({"pairs": []}, "trivy", "crane", labels)
            self.assertFalse(verdict["merge"], labels)
            self.assertFalse(verdict["security_clear"], labels)

    def test_no_logic_is_left_in_the_workflow(self):
        # Only the pinned tool downloads keep a block: Renovate reads their versions in place.
        for name, body in re.findall(r"- name: ([^\n]+)\n((?:(?!\n\s*- name:).)*)", WORKFLOW, re.S):
            if re.search(r"^\s*run: [|>]", body, re.M):
                self.assertTrue(name.startswith("Install "), f"step '{name}' has an inline script")

    def test_every_called_step_exists(self):
        called = re.findall(r"automerge\.py ([a-z-]+)", WORKFLOW)
        self.assertEqual(sorted(set(called)), sorted(automerge.STEPS))

    def test_the_gate_job_takes_its_helpers_from_the_base_branch(self):
        gate_job = WORKFLOW.split("\n  trivy-gate:", 1)[1].split("\n  merge:", 1)[0]
        self.assertRegex(gate_job, r"ref: \$\{\{ github\.base_ref \}\}\n\s+path: \.gate\n\s+persist-credentials: false")
        calls = re.findall(r"run: (.*automerge\.py.*)", gate_job)
        self.assertTrue(calls)
        for call in calls:
            self.assertTrue(call.startswith("python3 -I .gate/scripts/ci/automerge.py "), call)


if __name__ == "__main__":
    unittest.main()
