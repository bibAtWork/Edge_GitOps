import importlib.util
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch


MODULE = (
    Path(__file__).resolve().parents[3]
    / "cluster/base/applications/cluster-maintainer/maintainer.py"
)
spec = importlib.util.spec_from_file_location("cluster_maintainer", MODULE)
worker = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(MODULE.parent), *sys.path]):
    spec.loader.exec_module(worker)

HEAD = "a" * 40
BASE = "b" * 40


def renovate_pr():
    return {
        "number": 123,
        "state": "open",
        "user": {"login": "renovate[bot]", "type": "Bot"},
        "base": {"ref": worker.BRANCH},
        "head": {"sha": HEAD, "repo": {"full_name": worker.REPO}},
        "labels": [{"name": "minor-update"}],
        "draft": False,
        "mergeable_state": "clean",
    }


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


class PolicyTest(unittest.TestCase):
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

    @patch.object(worker.node_exporter, "snapshot", return_value=None)
    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "classify", return_value=("eligible", "5.2.0"))
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_chart_merge_requires_ready_baseline(self, branch_head, classify, strict_branch_checks, snapshot):
        github, audit = Mock(), Mock()
        github.pages.return_value = [renovate_pr()]
        github.request.return_value = renovate_pr()
        audit.entries = {}
        worker.reconcile(github, audit, "merge")
        github.request.assert_called_with(f"{worker.SOURCE}/pulls/123")
        audit.record.assert_called_with(123, HEAD, BASE, "waiting for healthy node-exporter baseline")

    @patch.object(worker, "strict_branch_checks", return_value=False)
    @patch.object(worker, "classify", return_value=("eligible", "5.2.0"))
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_chart_merge_requires_strict_branch_checks(self, branch_head, classify, strict_branch_checks):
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

    @patch.object(worker, "strict_branch_checks", return_value=True)
    @patch.object(worker, "decision", return_value="eligible")
    @patch.object(worker, "branch_head", return_value=BASE)
    def test_merge_uses_exact_head_and_audits_outcome(self, branch_head, decision, strict_branch_checks):
        github, audit = Mock(), Mock()
        github.pages.return_value = [renovate_pr()]
        github.request.side_effect = [renovate_pr(), renovate_pr(), {"merged": True, "sha": HEAD}]
        worker.reconcile(github, audit, "merge")
        github.request.assert_called_with(
            f"{worker.SOURCE}/pulls/123/merge", {"sha": HEAD, "merge_method": "squash"}, "PUT",
        )
        audit.record.assert_called_with(123, HEAD, BASE, "merged (CI-only pilot)", HEAD)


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
