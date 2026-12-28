import importlib.util
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, call, patch


MODULE = (
    Path(__file__).resolve().parents[3]
    / "cluster/base/applications/cluster-maintainer/maintainer.py"
)
spec = importlib.util.spec_from_file_location("cluster_maintainer", MODULE)
worker = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(MODULE.parent), str(Path(__file__).resolve().parents[1]), *sys.path]):
    spec.loader.exec_module(worker)

HEAD = "a" * 40
BASE = "b" * 40
FAILED = "c" * 40


def renovate_pr():
    return {
        "number": 123,
        "state": "open",
        "user": {"login": "renovate[bot]", "type": "Bot"},
        "base": {"ref": worker.BRANCH},
        "head": {"sha": HEAD, "ref": "renovate/example", "repo": {"full_name": worker.REPO}},
        "labels": [{"name": "minor-update"}],
        "draft": False,
        "mergeable_state": "clean",
    }


def zot_patch():
    return {"filename": next(iter(worker.EQUIVALENT_CHARTS)), "status": "modified",
            "patch": "@@ -10,7 +10,7 @@\n-      version: 0.1.135\n+      version: 0.1.136"}


class AdaptiveRolloutTest(unittest.TestCase):
    def test_equivalent_chart_accepts_only_a_forward_same_major_version_change(self):
        tile = zot_patch()
        self.assertEqual(worker.equivalent_chart([tile]), worker.ChartUpdate("zot", "0.1.135", "0.1.136"))
        for unsafe in (tile["patch"].replace("0.1.136", "1.0.0"), tile["patch"] + "\n+  extra: true"):
            self.assertIsNone(worker.equivalent_chart([tile | {"patch": unsafe}]))

    @patch.object(worker, "workload_preflight")
    @patch.object(worker, "previous_regression", return_value=True)
    def test_recreated_renovate_branch_remains_held_after_a_regression(self, _previous, preflight):
        github = Mock()
        github.pages.return_value = [zot_patch()]
        outcome, version = worker.classify(github, renovate_pr(), BASE)
        self.assertIn("previous rollout regression", outcome)
        self.assertIsNone(version)
        preflight.assert_not_called()

    @patch.object(worker, "prepare_revert")
    @patch.object(worker, "branch_head", return_value=FAILED)
    @patch.object(worker.time, "sleep")
    @patch.object(worker.node_exporter, "upgrade_failed", side_effect=[True, False])
    def test_transient_failure_does_not_prepare_a_revert(self, _failed, _sleep, _branch_head, revert):
        github = Mock()
        chart = worker.equivalent_chart([zot_patch()])
        self.assertFalse(worker.prepare_chart_recovery(github, renovate_pr(), FAILED, chart, Mock(), BASE))
        revert.assert_not_called()
        github.request.assert_not_called()

    @patch.object(worker, "branch_head", return_value=FAILED)
    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "commit")
    def test_prepared_revert_is_a_child_of_the_failed_commit_with_the_original_tree(self, commit, _strict, _branch):
        tree = {"sha": "d" * 40}
        commit.side_effect = [{"parents": [{"sha": BASE}]}, {"tree": tree}]
        github = Mock()
        github.pages.return_value = []
        github.request.side_effect = [[], {"sha": HEAD}, {}, {"number": 124}]
        worker.prepare_revert(github, renovate_pr(), FAILED, Mock(), BASE)
        args = github.request.call_args_list[1].args
        self.assertEqual(args[0], f"{worker.SOURCE}/git/commits")
        self.assertEqual(args[1]["tree"], tree["sha"])
        self.assertEqual(args[1]["parents"], [FAILED])
        self.assertEqual(github.request.call_args.args[1]["base"], worker.BRANCH)

    @patch.object(worker, "branch_head", return_value=BASE)
    def test_base_movement_stops_revert_preparation(self, _branch):
        github = Mock()
        worker.prepare_revert(github, renovate_pr(), FAILED, Mock(), BASE)
        github.request.assert_not_called()

    @patch.object(worker, "verify_restoration")
    @patch.object(worker, "branch_head", return_value=FAILED)
    @patch.object(worker, "merge_readiness", return_value="eligible")
    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "recovery_context")
    def test_revert_waits_for_every_required_workflow_before_exact_head_merge(
        self, context, _strict, _readiness, _branch, restored,
    ):
        original = renovate_pr()
        chart = worker.equivalent_chart([zot_patch()])
        context.return_value = original, chart, FAILED, "d" * 40, [zot_patch()]
        github = Mock()
        ref = f"cluster-maintainer/revert-123-{FAILED}"
        pr = renovate_pr() | {"number": 124, "head": {"ref": ref, "sha": HEAD}}
        workflow_names = worker.required_workflows([zot_patch()["filename"]])
        runs = [{
            "id": index, "run_attempt": 1, "event": "pull_request",
            "path": ".github/workflows/" + name, "head_sha": HEAD,
            "status": "completed", "conclusion": "success",
            "head_repository": {"full_name": worker.REPO},
            "pull_requests": [{"number": 124, "base": {"ref": worker.BRANCH, "sha": FAILED}, "head": {"sha": HEAD}}],
        } for index, name in enumerate(sorted(workflow_names))]
        github.request.return_value = pr
        github.pages.return_value = runs[:-1]
        self.assertTrue(worker.reconcile_recovery(github, [pr], FAILED, Mock()))
        restored.assert_not_called()
        github.request.assert_called_once()
        github.pages.return_value = runs
        github.request.side_effect = [pr, {"merged": True, "sha": BASE}]
        self.assertTrue(worker.reconcile_recovery(github, [pr], FAILED, Mock()))
        github.request.assert_called_with(f"{worker.SOURCE}/pulls/124/merge",
                                          {"sha": HEAD, "merge_method": "squash"}, "PUT")
        restored.assert_called_once()

    @patch.object(worker, "recovery_context")
    def test_open_pr_associated_with_its_base_cannot_count_as_a_merged_revert(self, context):
        github = Mock()
        associated = {"head": {"ref": f"cluster-maintainer/revert-123-{FAILED}"},
                      "merged_at": None, "merge_commit_sha": BASE}
        github.pages.return_value = [associated]
        self.assertFalse(worker.reconcile_recovery(github, [], BASE, Mock()))
        context.assert_not_called()


class ProjectTest(unittest.TestCase):
    def test_refuses_public_project(self):
        github = Mock()
        github.graphql.return_value = {"user": {
            "login": worker.OWNER, "projectV2": {"public": True, "closed": False},
        }}
        with self.assertRaises(worker.APIError):
            worker.AuditProject(github, 1)
        github.graphql.assert_called_once()

    def test_same_state_is_recorded_once_and_changed_decision_appends(self):
        github = Mock()
        github.graphql.side_effect = [
            {"user": {"login": worker.OWNER, "projectV2": {
                "public": False, "closed": False, "id": "project",
                "items": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            }}},
            {"addProjectV2DraftIssue": {"projectItem": {"content": {"id": "draft"}}}},
            {},
        ]
        audit = worker.AuditProject(github, 1)
        audit.record(123, HEAD, BASE, "eligible (audit)")
        audit.record(123, HEAD, BASE, "eligible (audit)")
        audit.record(123, HEAD, BASE, "human review (manual-review)")
        self.assertEqual(github.graphql.call_count, 3)
        body = github.graphql.call_args.kwargs["body"]
        self.assertIn("eligible (audit)", body)
        self.assertIn("human review (manual-review)", body)


class PilotTest(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    @patch.object(worker, "build_opener")
    @patch.object(worker, "reconcile")
    def test_runs_without_project_or_credentials(self, reconcile, _build_opener):
        self.assertEqual(worker.main(), 0)
        github, audit, mode, feedback = reconcile.call_args.args
        self.assertIsNone(github.token)
        self.assertIsInstance(audit, worker.JobAudit)
        self.assertEqual(mode, "audit")
        self.assertIsNone(feedback)

    @patch.dict(os.environ, {"MAINTAINER_MODE": "merge"}, clear=True)
    @patch.object(worker, "reconcile")
    def test_merge_requires_a_repository_credential(self, reconcile):
        self.assertEqual(worker.main(), 1)
        reconcile.assert_not_called()

    @patch.dict(os.environ, {"MAINTAINER_MODE": "review"}, clear=True)
    @patch.object(worker, "reconcile")
    def test_review_requires_a_repository_credential(self, reconcile):
        self.assertEqual(worker.main(), 1)
        reconcile.assert_not_called()

    @patch.object(worker, "branch_head", return_value=BASE)
    def test_held_candidates_use_the_list_response_and_log_the_decision(self, branch_head):
        github = Mock()
        pr = renovate_pr()
        pr["labels"].append({"name": "major-update"})
        github.pages.return_value = [pr]
        with redirect_stdout(StringIO()) as output:
            worker.reconcile(github, worker.JobAudit(), "audit")
        decision, summary = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(decision["decision"], "human review (major-update)")
        self.assertEqual(summary["reviewed"], 1)
        github.request.assert_not_called()


DAGSTER_OLD = "docker.io/dagster/dagster-k8s:1.13.30@sha256:" + "a" * 64
DAGSTER_NEW = "docker.io/dagster/dagster-k8s:1.13.31@sha256:" + "b" * 64
DAGSTER_FILES = [{"filename": "cluster/base/applications/lakehouse/dagster.yaml", "status": "modified",
                  "patch": "\n".join(f"@@ -{n},1 +{n},1 @@\n-          image: {DAGSTER_OLD}\n"
                                     f"+          image: {DAGSTER_NEW}" for n in (29, 50, 100))}]


class PolicyTest(unittest.TestCase):
    DAGSTER_OLD, DAGSTER_NEW, DAGSTER_FILES = DAGSTER_OLD, DAGSTER_NEW, DAGSTER_FILES

    @patch.object(worker, "workload_preflight", return_value="dagster")
    @patch.object(worker, "approval", return_value=False)
    def test_workload_approval_follows_the_diff_not_the_pr_number(self, approval, preflight):
        pr = renovate_pr() | {"number": 4711}
        github = Mock()
        github.pages.return_value = [{"filename": "other.yaml", "status": "modified", "patch": "-a\n+b"}]
        outcome, version = worker.classify(github, pr, BASE)
        self.assertIsNone(version)
        preflight.assert_not_called()
        self.assertNotIn(call(github, 4711, HEAD, BASE, reviewed_workload=True), approval.call_args_list)
        approval.reset_mock()
        github.pages.side_effect = [self.DAGSTER_FILES, []]
        self.assertEqual(worker.classify(github, pr, BASE),
                         ("awaiting current CI and workload security attestation", None))
        approval.assert_called_once_with(github, 4711, HEAD, BASE, reviewed_workload=True)

    @patch.object(worker, "workload_preflight", return_value="dagster")
    @patch.object(worker, "approval", return_value=True)
    def test_a_branch_with_an_earlier_rollout_regression_stays_with_a_human(self, approval, preflight):
        github = Mock()
        github.pages.side_effect = [self.DAGSTER_FILES,
                                    [{"merged_at": "2026-12-01T00:00:00Z", "labels": [{"name": "rollout-regression"}]}]]
        outcome, version = worker.classify(github, renovate_pr(), BASE)
        self.assertEqual(outcome, "human review (previous rollout regression for this Renovate branch)")
        self.assertIsNone(version)
        preflight.assert_not_called()

    def test_rollout_checks_the_expected_init_image_and_all_ready_replicas(self):
        rollout = worker.approved_rollout
        image = self.DAGSTER_NEW
        deployment = {"metadata": {"generation": 2}, "spec": {"replicas": 1, "template": {"spec": {
            "containers": [{"name": "web", "image": image}, {"name": "daemon", "image": image}],
            "initContainers": [{"name": "prepare-home", "image": image}],
        }}}, "status": {"observedGeneration": 2, "replicas": 1, "updatedReplicas": 1,
                         "readyReplicas": 1, "availableReplicas": 1}}
        names = ("prepare-home", "web", "daemon")
        self.assertTrue(rollout.workload_ready(deployment, "deployments", names, image))
        deployment["spec"]["template"]["spec"]["initContainers"][0]["image"] = self.DAGSTER_OLD
        self.assertFalse(rollout.workload_ready(deployment, "deployments", names, image))

    def test_a_finished_job_counts_only_when_complete_clean_and_on_the_expected_image(self):
        rollout = worker.approved_rollout
        job = {"metadata": {"generation": 1}, "status": {"succeeded": 1},
               "spec": {"template": {"spec": {"containers": [{"name": "create-buckets", "image": "amazon/aws-cli:2.44.2"}]}}}}
        names = ("create-buckets",)
        self.assertTrue(rollout.workload_ready(job, "jobs", names, "amazon/aws-cli:2.44.2"))
        self.assertFalse(rollout.workload_ready(job, "jobs", names, "amazon/aws-cli:2.45.0"))
        for status in ({}, {"succeeded": 1, "failed": 1}, {"succeeded": 1, "active": 1}, {"active": 1}):
            self.assertFalse(rollout.workload_ready({**job, "status": status}, "jobs", names, "amazon/aws-cli:2.44.2"))

    def test_a_job_is_no_baseline_because_it_is_deleted_after_it_finishes(self):
        rollout = worker.approved_rollout
        update = worker.WorkloadUpdate("aws-cli", "amazon/aws-cli:2.42.5", "amazon/aws-cli:2.44.2")
        applied = {"status": {"lastAppliedRevision": f"ops/talos_linux@sha1:{BASE}"}}
        paths = []

        def kube_get(path):
            paths.append(path)
            if "/jobs/" in path:
                raise AssertionError("baseline must not read the Job")
            return applied

        with patch.object(rollout, "kube_get", side_effect=kube_get), patch.object(rollout, "ready", return_value=True):
            self.assertTrue(rollout.snapshot(update, BASE))
        with patch.object(rollout, "kube_get", return_value=applied), patch.object(rollout, "ready", return_value=True), \
                patch.object(rollout, "workload_ready", return_value=False) as job_ready:
            self.assertFalse(rollout.snapshot(update, BASE, candidate=True))
        job_ready.assert_called_once()

    def test_rollout_reads_jobs_from_the_batch_api(self):
        rollout = worker.approved_rollout
        update = worker.WorkloadUpdate("aws-cli", "amazon/aws-cli:2.42.5", "amazon/aws-cli:2.44.2")
        paths = []
        applied = {"status": {"lastAppliedRevision": f"ops/talos_linux@sha1:{BASE}"}}
        with patch.object(rollout, "kube_get", side_effect=lambda path: paths.append(path) or applied), \
                patch.object(rollout, "ready", return_value=True), patch.object(rollout, "workload_ready", return_value=True):
            rollout.snapshot(update, BASE, candidate=True)
        self.assertEqual(paths[-1], "/apis/batch/v1/namespaces/seaweedfs/jobs/seaweedfs-bucket-init")

    def test_rollout_expects_the_images_the_diff_decided_not_a_built_in_pair(self):
        update = worker.workload_update(self.DAGSTER_FILES)
        self.assertEqual((update.old, update.new), (self.DAGSTER_OLD, self.DAGSTER_NEW))
        seen = []
        rollout = worker.approved_rollout

        def fake_ready(item, kind, containers, image):
            seen.append(image)
            return True

        ready = {"metadata": {"name": "x"}, "status": {"lastAppliedRevision": f"ops/talos_linux@sha1:{BASE}"}}
        with patch.object(rollout, "kube_get", return_value=ready), patch.object(rollout, "ready", return_value=True), \
                patch.object(rollout, "workload_ready", side_effect=fake_ready):
            rollout.snapshot(update, BASE, candidate=True)
            rollout.snapshot(update, BASE)
        self.assertEqual(seen, [self.DAGSTER_NEW, self.DAGSTER_OLD])

    def test_isolated_preflight_requires_the_exact_run_and_successful_test_step(self):
        github = Mock()
        run = {
            "id": 21, "run_attempt": 2, "path": ".github/workflows/renovate-workload-review.yml",
            "head_sha": HEAD, "head_repository": {"full_name": worker.REPO},
            "event": "pull_request", "status": "completed", "conclusion": "success",
            "actor": {"login": "renovate[bot]"},
            "pull_requests": [{"number": 123, "base": {"ref": worker.BRANCH, "sha": BASE},
                               "head": {"sha": HEAD}}],
        }
        step = {"name": "Run the workload preflight", "conclusion": "success"}
        job = {"name": "Verify the exact workload update", "conclusion": "success", "steps": [step]}
        files = [{"filename": "cluster/base/applications/lakehouse/dagster.yaml", "status": "modified"}]
        github.pages.side_effect = [[run], [job], files]
        self.assertEqual(worker.workload_preflight(github, renovate_pr(), BASE), "dagster")
        github.pages.assert_any_call(f"{worker.SOURCE}/actions/runs/21/attempts/2/jobs", "jobs")
        github.pages.side_effect = [[run]]
        self.assertIsNone(worker.workload_preflight(github, renovate_pr(), "c" * 40))
        step["conclusion"] = "skipped"
        github.pages.side_effect = [[run], [job]]
        self.assertIsNone(worker.workload_preflight(github, renovate_pr(), BASE))

    def test_only_the_install_opa_version_can_change(self):
        diff = ("@@ -35,7 +35,7 @@\n       - name: Install OPA\n         run: |\n"
                "-          VERSION=v1.22.4\n+          VERSION=v1.23.0\n")
        entry = {"filename": worker.OPA_WORKFLOW, "status": "modified", "patch": diff}
        self.assertTrue(worker.ci_only_update([entry]))
        for unsafe in (
            diff.replace("v1.23.0", "v2.0.0"),
            diff.replace("v1.23.0", "v1.22.3"),
            diff.replace("Install OPA", "Other command"),
            diff + "+          other-command\n",
            "",
        ):
            with self.subTest(diff=unsafe):
                self.assertFalse(worker.ci_only_update([entry | {"patch": unsafe}]))
        self.assertFalse(worker.ci_only_update([entry, {"filename": "other", "status": "modified"}]))

    def test_trivy_ci_requires_the_same_version_change_in_both_installers(self):
        diff = ("@@ -88,7 +88,7 @@\n       - name: Install Trivy\n         run: |\n"
                "-          VERSION=v0.76.2\n+          VERSION=v0.77.0\n")
        files = [{"filename": name, "status": "modified", "patch": diff}
                 for name in sorted(worker.TRIVY_WORKFLOWS)]
        self.assertTrue(worker.ci_only_update(files))
        self.assertFalse(worker.ci_only_update(files[:1]))
        for unsafe in (
            diff.replace("v0.77.0", "v0.78.0"),
            diff.replace("v0.77.0", "v1.0.0"),
            diff + "+          other-command\n",
        ):
            with self.subTest(diff=unsafe):
                self.assertFalse(worker.ci_only_update([files[0], files[1] | {"patch": unsafe}]))

    @patch.object(worker, "approval", return_value=False)
    def test_cvss_label_cannot_replace_the_security_attestation(self, approval):
        github = Mock()
        pr = renovate_pr()
        pr["labels"].append({"name": "cvss-high"})
        self.assertEqual(worker.decision(github, pr, BASE), "awaiting current CI and security approval")
        approval.assert_called_once_with(github, 123, HEAD, BASE)

    def test_approval_is_tied_to_the_exact_workflow_attempt(self):
        github = Mock()
        github.pages.return_value = [{
            "context": f"renovate/verified/{BASE}",
            "creator": {"login": "github-actions[bot]"},
            "state": "success",
            "target_url": f"{worker.LINK}/actions/runs/10/attempts/2",
        }]
        run = {
            "event": "pull_request",
            "path": worker.WORKFLOW,
            "head_sha": HEAD,
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 2,
            "actor": {"login": "renovate[bot]"},
            "pull_requests": [{"number": 123, "base": {"ref": worker.BRANCH}, "head": {"sha": HEAD}}],
        }
        github.request.return_value = run
        self.assertTrue(worker.approval(github, 123, HEAD, BASE))
        self.assertFalse(worker.approval(github, 123, HEAD, "c" * 40))
        self.assertFalse(worker.approval(github, 124, HEAD, BASE))
        run["run_attempt"] = 3
        self.assertFalse(worker.approval(github, 123, HEAD, BASE))

    @patch.object(worker, "approval", return_value=True)
    def test_runtime_changes_are_held_even_if_ci_and_security_pass(self, approval):
        github = Mock()
        github.pages.return_value = [{"filename": "cluster/workload.yaml", "status": "modified"}]
        self.assertIn("no verified workload rollout", worker.decision(github, renovate_pr(), BASE))
        approval.assert_called_once()

    def test_manual_review_gets_a_concrete_review_reason(self):
        github = Mock()
        pr = renovate_pr()
        pr["labels"].append({"name": "manual-review"})
        github.pages.return_value = [{
            "filename": "cluster/base/infrastructure/02-victoriametrics-stack/helmrelease.yaml",
            "status": "modified",
        }]
        self.assertEqual(
            worker.classify(github, pr, BASE),
            ("review pending (operator, CRD and RBAC compatibility)", None),
        )

    @patch.object(worker, "approval", return_value="5.2.0")
    def test_manual_chart_passes_only_with_exact_review_and_current_base(self, approval):
        github = Mock()
        github.pages.return_value = [{"filename": worker.NODE_EXPORTER, "status": "modified"}]
        pr = renovate_pr()
        pr["labels"].append({"name": "manual-review"})
        github.request.side_effect = [pr, {"merge_base_commit": {"sha": BASE}, "behind_by": 0}]
        self.assertEqual(worker.classify(github, pr, BASE), ("eligible", "5.2.0"))
        approval.assert_called_once_with(github, 123, HEAD, BASE, reviewed_chart=True)

    @patch.object(worker, "request_rebase")
    @patch.object(worker.node_exporter, "snapshot", return_value=None)
    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "classify", return_value=("eligible", "5.2.0"))
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_chart_merge_requires_ready_baseline(self, branch_head, classify, strict_branch_checks, snapshot, _rebase):
        github, audit = Mock(), Mock()
        github.pages.return_value = [renovate_pr()]
        github.request.return_value = renovate_pr()
        audit.entries = {}
        worker.reconcile(github, audit, "merge")
        github.request.assert_called_with(f"{worker.SOURCE}/pulls/123")
        audit.record.assert_called_with(123, HEAD, BASE, "waiting for healthy node-exporter baseline")

    @patch.object(worker, "request_rebase")
    @patch.object(worker, "strict_branch_checks", return_value=False)
    @patch.object(worker, "classify", return_value=("eligible", "5.2.0"))
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_chart_merge_requires_strict_branch_checks(self, branch_head, classify, strict_branch_checks, _rebase):
        github, audit = Mock(), Mock()
        github.pages.return_value = [renovate_pr()]
        github.request.return_value = renovate_pr()
        audit.entries = {}
        worker.reconcile(github, audit, "merge")
        github.request.assert_called_with(f"{worker.SOURCE}/pulls/123")
        audit.record.assert_called_with(123, HEAD, BASE, "waiting for up-to-date branch protection")

    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "decision", return_value="eligible")
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_audit_error_blocks_merge(self, branch_head, decision, strict_branch_checks):
        github, audit = Mock(), Mock()
        github.pages.return_value = [renovate_pr()]
        github.request.return_value = renovate_pr()
        audit.record.side_effect = [None, worker.APIError("audit unavailable")]
        with self.assertRaises(worker.APIError):
            worker.reconcile(github, audit, "merge")
        self.assertFalse(any("/merge" in call.args[0] for call in github.request.call_args_list))

    @patch.object(worker, "request_rebase")
    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "decision", return_value="eligible")
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_merge_uses_exact_head_and_audits_outcome(self, branch_head, decision, strict_branch_checks, _rebase):
        github, audit = Mock(), Mock()
        github.pages.return_value = [renovate_pr()]
        github.request.side_effect = [renovate_pr(), renovate_pr(), {"merged": True, "sha": HEAD}]
        worker.reconcile(github, audit, "merge")
        github.request.assert_called_with(
            f"{worker.SOURCE}/pulls/123/merge", {"sha": HEAD, "merge_method": "squash"}, "PUT",
        )
        audit.record.assert_called_with(123, HEAD, BASE, "merged (CI-only pilot)", HEAD)


class RebaseRequestTest(unittest.TestCase):
    """Renovate rebases only on request, so the worker asks in turn."""

    OPA = [{"filename": worker.OPA_WORKFLOW, "status": "modified", "patch": (
        "@@ -35,7 +35,7 @@\n       - name: Install OPA\n         run: |\n"
        "-          VERSION=v1.22.4\n+          VERSION=v1.23.0\n")}]
    NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)

    def setUp(self):
        self.pushed, self.behind, self.running = {}, {}, set()
        self.failed = {}
        self.files = self.OPA
        self.github, self.audit = Mock(), Mock()
        self.github.request.side_effect = self.request
        self.github.pages.side_effect = self.pages
        patcher = patch.object(worker, "utcnow", return_value=self.NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def candidate(self, number, hours_ago, behind=True, **changes):
        head = f"{number:040x}"
        self.pushed[head] = self.NOW - timedelta(hours=hours_ago)
        self.behind[head] = behind
        return renovate_pr() | {"number": number,
                                "head": {"sha": head, "ref": "renovate/x", "repo": {"full_name": worker.REPO}}} | changes

    def request(self, path, payload=None, method=None):
        if "/git/commits/" in path:
            return {"committer": {"date": self.pushed[path.rsplit("/", 1)[1]].strftime("%Y-%m-%dT%H:%M:%SZ")}}
        if "/compare/" in path:
            return {"behind_by": 1 if self.behind[path.rsplit(".", 1)[1]] else 0}
        return {}

    def pages(self, path, collection=None):
        if path.endswith("/check-runs"):
            head = path.split("/")[-2]
            failed = [{"status": "completed", "conclusion": "failure", "name": name}
                      for name in self.failed.get(head, ())]
            return [{"status": "queued" if head in self.running else "completed"}] + failed
        return self.files

    def asked(self, *candidates):
        worker.request_rebase(self.github, list(candidates), BASE, self.audit)
        return [int(c.args[0].split("/")[-2]) for c in self.github.request.call_args_list
                if c.args[0].endswith("/labels")]

    def test_the_update_that_waited_longest_since_its_rebase_is_next(self):
        self.assertEqual(self.asked(self.candidate(9, 1), self.candidate(5, 30), self.candidate(7, 3)), [5])

    def test_a_pending_request_counts_as_the_one(self):
        pending = self.candidate(9, 1, labels=[{"name": "minor-update"}, {"name": worker.REBASE_LABEL}])
        self.assertEqual(self.asked(pending, self.candidate(5, 30)), [])

    def test_a_rebased_update_whose_checks_run_is_waited_for(self):
        fresh = self.candidate(9, 0.2, behind=False)
        self.running.add(fresh["head"]["sha"])
        self.assertEqual(self.asked(fresh, self.candidate(5, 30)), [])

    def test_finished_or_stuck_checks_do_not_block_the_next_one(self):
        self.assertEqual(self.asked(self.candidate(9, 0.2, behind=False), self.candidate(5, 30)), [5])
        self.github.request.reset_mock()
        stuck = self.candidate(8, 3, behind=False)
        self.running.add(stuck["head"]["sha"])
        self.assertEqual(self.asked(stuck, self.candidate(5, 30)), [5])

    def failing(self, number, hours_ago, check="verify"):
        pr = self.candidate(number, hours_ago)
        self.failed[pr["head"]["sha"]] = [check]
        return pr

    def test_a_recently_failed_update_does_not_take_a_turn(self):
        self.assertEqual(self.asked(self.failing(9, 10), self.candidate(5, 3)), [5])

    def test_a_failed_update_is_tried_again_the_next_day(self):
        self.assertEqual(self.asked(self.failing(9, 21), self.candidate(5, 3)), [9])

    def test_a_gate_that_only_reports_other_checks_holds_nothing_back(self):
        early = self.failing(9, 10, "Verify Renovate update for merge")
        self.assertEqual(self.asked(early, self.candidate(5, 3)), [9])

    def test_the_follower_checks_are_the_merge_gates_job_names(self):
        workflow = Path(__file__).resolve().parents[3] / ".github/workflows/trivy-automerge.yml"
        names = set(re.findall(r"(?m)^    name: (.+?)\s*$", workflow.read_text(encoding="utf-8")))
        self.assertLessEqual(worker.FOLLOWER_CHECKS, names)

    def test_current_draft_held_and_unmergeable_updates_are_not_rebased(self):
        self.assertEqual(self.asked(self.candidate(5, 30, behind=False)), [])
        self.assertEqual(self.asked(self.candidate(6, 30, draft=True)), [])
        self.assertEqual(self.asked(self.candidate(7, 30, labels=[{"name": "major-update"}])), [])
        self.files = [{"filename": "cluster/base/other.yaml", "status": "modified", "patch": "-a\n+b"}]
        self.assertEqual(self.asked(self.candidate(8, 30)), [])

    @patch.object(worker, "request_rebase")
    @patch.object(worker, "classify", return_value=("awaiting current CI and security approval", None))
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_a_scan_asks_once_at_its_end_and_only_in_merge_mode(self, branch_head, classify, request_rebase):
        github, audit = Mock(), Mock()
        audit.entries = {}
        github.pages.return_value = [renovate_pr(), renovate_pr() | {"number": 124}]
        github.request.return_value = renovate_pr()
        worker.reconcile(github, audit, "audit")
        request_rebase.assert_not_called()
        worker.reconcile(github, audit, "merge")
        request_rebase.assert_called_once()

    @patch.object(worker, "request_rebase")
    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "decision", return_value="eligible")
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_a_merge_asks_for_the_next_rebase_on_the_new_base(self, _head, _decision, _strict, request_rebase):
        github, audit = Mock(), Mock()
        audit.entries = {}
        other = renovate_pr() | {"number": 124}
        github.pages.return_value = [renovate_pr(), other]
        github.request.side_effect = [renovate_pr(), renovate_pr(), {"merged": True, "sha": HEAD}]
        worker.reconcile(github, audit, "merge")
        request_rebase.assert_called_once_with(github, [other], HEAD, audit)


class RenovateRebaseSettingTest(unittest.TestCase):
    def test_renovate_leaves_rebasing_to_the_worker(self):
        # With any other setting every merge rebases every open PR and their CI never drains.
        config = json.loads((Path(__file__).resolve().parents[3] / "renovate.json").read_text(encoding="utf-8"))
        self.assertEqual(config.get("rebaseWhen"), "conflicted")


class RetryTest(unittest.TestCase):
    NOW = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)
    PATH = ".github/workflows/gitops-lint.yml"
    FILES = [{"filename": ".github/workflows/rbac-guardrail.yml"}]

    def run_result(self, path=PATH, run_id=100, attempt=1, age=15, conclusion="failure"):
        return {
            "id": run_id, "path": path, "event": "pull_request",
            "head_sha": HEAD, "head_repository": {"full_name": worker.REPO},
            "actor": {"login": "renovate[bot]"},
            "pull_requests": [{"number": 123, "base": {"ref": worker.BRANCH}, "head": {"sha": HEAD}}],
            "status": "completed", "conclusion": conclusion, "run_attempt": attempt,
            "updated_at": (self.NOW - timedelta(minutes=age)).isoformat(),
        }

    def due(self, *runs):
        return list(worker.ci_retries.due_retries(
            runs, self.FILES, worker.REPO, worker.BRANCH, 123, HEAD, self.NOW,
        ))

    def test_exact_backoff_and_five_retry_cap(self):
        for attempt, delay in enumerate((15, 30, 60, 120, 240), start=1):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.due(self.run_result(attempt=attempt, age=delay - 1)), [])
                run = self.run_result(attempt=attempt, age=delay)
                self.assertEqual(self.due(run), [("gitops-lint.yml", run, attempt)])
        self.assertEqual(self.due(self.run_result(attempt=6, age=1000)), [])
        replacement = self.run_result(run_id=101, age=1000)
        self.assertEqual(self.due(self.run_result(attempt=6), replacement), [])

    def test_ignores_unrelated_runs_and_a_failed_attempt_superseded_by_an_active_one(self):
        run = self.run_result()
        for run_to_ignore in (
            run | {"head_sha": "c" * 40},
            run | {"pull_requests": [{"number": 124}]},
            run | {"head_repository": {"full_name": "other/repo"}},
            run | {"event": "workflow_dispatch"},
            run | {"path": ".github/workflows/release.yml"},
            run | {"conclusion": "cancelled"},
        ):
            self.assertEqual(self.due(run_to_ignore), [])
        active = run | {"run_attempt": 2, "status": "in_progress", "conclusion": None}
        self.assertEqual(self.due(run, active), [])

    def test_failed_attestation_retries_after_required_ci_passes(self):
        verifier = self.run_result(path=worker.WORKFLOW, run_id=110)
        skipped_label_event = self.run_result(path=worker.WORKFLOW, run_id=111, conclusion="skipped")
        passing_ci = [self.run_result(path=f".github/workflows/{name}.yml", conclusion="success")
                      for name in ("gitops-lint", "gitleaks", "kubeconform", "opa-log-mask", "rbac-guardrail")]
        self.assertEqual(self.due(verifier, *passing_ci[:-1]), [])
        self.assertEqual(self.due(verifier, skipped_label_event, *passing_ci),
                         [("trivy-automerge.yml", verifier, 1)])
        # A completed verifier can withhold an attestation; a policy hold is not a failed run.
        self.assertEqual(self.due(verifier | {"conclusion": "success"}, *passing_ci), [])

    @patch.object(worker, "branch_head", return_value=BASE)
    def test_requests_only_failed_jobs_and_keeps_review_running_if_permission_is_denied(self, branch_head):
        github = Mock()
        run = self.run_result(age=100)
        github.pages.side_effect = [[run], self.FILES]
        github.request.side_effect = [
            renovate_pr(), {"merge_base_commit": {"sha": BASE}, "behind_by": 0}, run,
            worker.APIError("GitHub HTTP 403", 403),
        ]
        retries = worker.CIRetries(github)
        with redirect_stdout(StringIO()) as output:
            retries.process(renovate_pr(), BASE)
            retries.process(renovate_pr(), BASE)
        github.request.assert_called_with(f"{worker.SOURCE}/actions/runs/100/rerun-failed-jobs", method="POST")
        self.assertEqual(github.pages.call_count, 2)
        self.assertEqual(json.loads(output.getvalue())["event"], "renovate_ci_retry_rejected")

    @patch.object(worker, "branch_head", return_value=BASE)
    def test_changed_head_or_attempt_prevents_a_retry(self, branch_head):
        run = self.run_result(age=100)
        for responses in (
            [renovate_pr() | {"head": renovate_pr()["head"] | {"sha": "c" * 40}}],
            [renovate_pr(), {"merge_base_commit": {"sha": BASE}, "behind_by": 0}, run | {"run_attempt": 2}],
        ):
            github = Mock()
            github.pages.side_effect = [[run], self.FILES]
            github.request.side_effect = responses
            worker.CIRetries(github).process(renovate_pr(), BASE)
            self.assertFalse(any(call.kwargs.get("method") == "POST" for call in github.request.call_args_list))

    @patch.object(worker, "branch_head", return_value=BASE)
    def test_accepted_retry_is_audited_with_the_exact_run(self, branch_head):
        github = Mock()
        run = self.run_result(age=100, attempt=3)
        github.pages.side_effect = [[run], self.FILES]
        github.request.side_effect = [
            renovate_pr(), {"merge_base_commit": {"sha": BASE}, "behind_by": 0}, run, None,
        ]
        with redirect_stdout(StringIO()) as output:
            worker.CIRetries(github).process(renovate_pr(), BASE)
        self.assertEqual(json.loads(output.getvalue()), {
            "event": "renovate_ci_retry_requested", "pr": 123, "head": HEAD,
            "workflow": "gitops-lint.yml", "run": 100, "retry": 3,
        })


class AppIdentityTest(unittest.TestCase):
    """With a GitHub App the worker writes as a bot, and what it wrote before stays its own."""

    BOT = "bibatwork-merger[bot]"
    WRITERS = frozenset({worker.OWNER.casefold(), BOT})

    def comment(self, login):
        github = Mock()
        github.pages.return_value = [{"body": worker.healthy_marker(HEAD), "user": {"login": login}}]
        return worker.owner_comment(github, 7, worker.healthy_marker(HEAD))

    def test_the_bots_state_counts_only_while_the_app_is_the_worker(self):
        self.assertFalse(self.comment(self.BOT))
        with patch.object(worker, "WRITERS", self.WRITERS):
            self.assertTrue(self.comment(self.BOT))
            self.assertTrue(self.comment(worker.OWNER))
            self.assertFalse(self.comment("someone[bot]"))

    def test_review_notes_from_before_the_switch_are_updated_not_repeated(self):
        ids = {f"/users/{worker.OWNER}": 29, "/users/bibatwork-merger%5Bbot%5D": 77}
        for author, posts in ((29, 0), (77, 0), (5, 1)):
            with self.subTest(author=author):
                pr, github = renovate_pr(), Mock()
                note = {"id": 1, "user": {"id": author},
                        "body": "<!-- cluster-maintainer:human-review:managed -->\nold"}
                github.pages.return_value = [note]
                github.request.side_effect = lambda path, payload=None, method=None: (
                    {"id": ids[path]} if path in ids else pr)
                worker.ReviewFeedback(github, "bibatwork-merger").sync(pr, "human review (held)")
                paths = [(item.args[0], item.args[2:]) for item in github.request.call_args_list]
                self.assertNotIn("/user", [path for path, _ in paths])
                self.assertEqual(sum(path.endswith("/issues/123/comments") for path, _ in paths), posts)

    def run_main(self, app, environment):
        seen = {}

        def reconcile(github, audit, mode, feedback):
            seen.update(token=github.token, writers=worker.WRITERS)

        environment = {"MAINTAINER_MODE": "merge", "MAINTAINER_PROJECT": ""} | environment
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(worker.github_app, "installation", return_value=app) as installation, \
                patch.object(worker, "ReviewFeedback") as feedback, \
                patch.object(worker, "reconcile", reconcile), \
                patch.object(worker, "JobAudit"), \
                patch.object(worker, "WRITERS", worker.WRITERS), \
                patch.object(worker, "SCOPE", worker.SCOPE), patch.object(worker, "SIGNALS", worker.SIGNALS):
            status = worker.main()
        return status, seen, installation, feedback

    def test_a_mounted_app_replaces_the_token(self):
        app = worker.github_app.Installation("short-lived", "bibatwork-merger")
        status, seen, installation, feedback = self.run_main(app, {"REPOSITORY_TOKEN": "owner-token"})
        self.assertEqual((status, seen["token"], seen["writers"]), (0, "short-lived", self.WRITERS))
        self.assertEqual(installation.call_args.args[0], [worker.REPO])
        self.assertEqual(feedback.call_args.args[1], "bibatwork-merger")

    def test_without_an_app_the_worker_stays_as_it_was(self):
        status, seen, _, feedback = self.run_main(None, {"REPOSITORY_TOKEN": "owner-token"})
        self.assertEqual((status, seen["token"]), (0, "owner-token"))
        self.assertEqual(seen["writers"], frozenset({worker.OWNER.casefold()}))
        self.assertIsNone(feedback.call_args.args[1])


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        self.github = Mock()
        self.pr = renovate_pr()
        self.comments = []
        self.issue = f"{worker.SOURCE}/issues/123"
        self.label = f"{worker.SOURCE}/labels/{worker.REVIEW_LABEL}"
        self.label_exists = False
        self.github.pages.side_effect = lambda path: iter(self.comments)
        self.github.request.side_effect = self.api
        self.feedback = worker.ReviewFeedback(self.github)

    def api(self, path, payload=None, method=None):
        if path == "/user":
            return {"id": 29}
        if path == f"{worker.SOURCE}/pulls/123":
            return self.pr
        if path == self.label:
            if not self.label_exists:
                raise worker.APIError("GitHub HTTP 404", 404)
            return {"name": worker.REVIEW_LABEL}
        if path == f"{worker.SOURCE}/labels":
            self.label_exists = True
        elif path == f"{self.issue}/comments":
            self.comments.append({"id": 1, "user": {"id": 29}, **payload})
        elif path == f"{worker.SOURCE}/issues/comments/1" and method == "PATCH":
            self.comments[0]["body"] = payload["body"]
        elif path == f"{self.issue}/labels":
            self.pr["labels"].append({"name": worker.REVIEW_LABEL})
        elif path == f"{self.issue}/labels/{worker.REVIEW_LABEL}" and method == "DELETE":
            self.pr["labels"].remove({"name": worker.REVIEW_LABEL})
        else:
            self.fail(f"Unexpected API path {path}")

    def test_repeat_hold_updates_one_comment_and_only_adds_label_once(self):
        reason = "review pending (DNS reconciliation and CRD validation)"
        self.feedback.sync(self.pr, reason)
        self.feedback.sync(self.pr, reason)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Review pending (DNS reconciliation and CRD validation)", self.comments[0]["body"])
        self.assertEqual(self.pr["labels"].count({"name": worker.REVIEW_LABEL}), 1)
        self.assertTrue(self.label_exists)

        self.feedback.sync(self.pr, "review pending (S3 bootstrap smoke test)")
        self.assertEqual(len(self.comments), 1)
        self.assertIn("S3 bootstrap smoke test", self.comments[0]["body"])
        self.assertNotIn("DNS reconciliation", self.comments[0]["body"])

    def test_eligible_update_clears_the_worker_label(self):
        self.feedback.sync(self.pr, "waiting for healthy node-exporter baseline")
        self.assertIn("Rollout verification is pending", self.comments[0]["body"])
        self.assertNotIn("node-exporter baseline", self.comments[0]["body"])
        self.assertEqual(self.feedback.sync(self.pr, "eligible"), "eligible")
        self.assertNotIn({"name": worker.REVIEW_LABEL}, self.pr["labels"])
        self.assertIn("verified this update", self.comments[0]["body"])

    def test_existing_operator_label_stays_and_blocks_eligible_update(self):
        self.pr["labels"].append({"name": worker.REVIEW_LABEL})
        self.assertEqual(
            self.feedback.sync(self.pr, "eligible"), "human review (operator requested review)",
        )
        self.assertIn({"name": worker.REVIEW_LABEL}, self.pr["labels"])
        self.assertIn(":operator -->", self.comments[0]["body"])

    def test_changed_head_leaves_existing_pr_feedback_untouched(self):
        stale = renovate_pr()
        stale["head"]["sha"] = "c" * 40
        self.assertIsNone(self.feedback.sync(stale, "awaiting current CI and security approval"))
        self.assertFalse(self.comments)
        self.assertFalse(self.label_exists)
