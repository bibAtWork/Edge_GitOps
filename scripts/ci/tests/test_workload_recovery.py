"""A workload update that fails its rollout check is held and reverted through a revert PR."""

import unittest
from unittest.mock import Mock, patch

from scripts.ci.tests.test_cluster_maintainer import BASE, FAILED, HEAD, renovate_pr, worker


TREE = "d" * 40
MERGED = FAILED
UPDATE = worker.WorkloadUpdate("aws-cli", "amazon/aws-cli:2.44.2", "amazon/aws-cli:2.44.3")
FILES = [{"filename": "cluster/base/infrastructure/01-seaweedfs/bucket-init-job.yaml", "status": "modified", "patch": (
    "@@ -58,3 +58,3 @@\n-          image: amazon/aws-cli:2.44.2\n+          image: amazon/aws-cli:2.44.3")}]
REVERT_REF = f"cluster-maintainer/revert-123-{FAILED}"


class FailedRolloutTest(unittest.TestCase):
    def reconcile(self, verified):
        github, audit = Mock(), Mock()
        audit.entries = {}

        def request(path, *args):
            return {"merged": True, "sha": MERGED} if path.endswith("/merge") else renovate_pr()

        github.request.side_effect = request
        github.pages.side_effect = lambda path, *args: [renovate_pr()]
        with patch.object(worker, "classify", return_value=("eligible", UPDATE)), \
                patch.object(worker, "branch_head", return_value=BASE), \
                patch.object(worker, "strict_branch_checks", return_value=True), \
                patch.object(worker.approved_rollout, "snapshot", return_value=True), \
                patch.object(worker.approved_rollout, "verify_rollout", return_value=verified), \
                patch.object(worker, "prepare_revert") as revert:
            try:
                worker.reconcile(github, audit, "merge")
                error = None
            except worker.APIError as caught:
                error = caught
        return github, audit, revert, error

    def test_a_failed_check_holds_the_update_and_opens_the_revert_for_the_merged_commit(self):
        github, audit, revert, error = self.reconcile(False)
        self.assertIsInstance(error, worker.APIError)
        labels = [call.args[1] for call in github.request.call_args_list if call.args[0].endswith("/labels")]
        self.assertEqual(labels, [{"labels": ["rollout-regression", worker.REVIEW_LABEL]}])
        revert.assert_called_once()
        self.assertEqual(revert.call_args.args[2:], (MERGED, audit, BASE))
        audit.record.assert_any_call(123, HEAD, BASE, "rollout verification failed", MERGED)

    def test_a_verified_rollout_neither_holds_nor_reverts(self):
        github, audit, revert, error = self.reconcile(True)
        self.assertIsNone(error)
        revert.assert_not_called()
        self.assertFalse(any(call.args[0].endswith("/labels") for call in github.request.call_args_list))
        audit.record.assert_any_call(123, HEAD, BASE, "rollout verified", MERGED)


class RevertContextTest(unittest.TestCase):
    def revert_pr(self, **changes):
        return {"number": 124, "user": {"login": worker.OWNER}, "state": "open", "draft": False,
                "head": {"ref": REVERT_REF, "sha": HEAD, "repo": {"full_name": worker.REPO}}} | changes

    def context(self, labels=("rollout-regression",), tree=TREE, files=FILES, pr=None):
        original = renovate_pr() | {"merged": True, "merge_commit_sha": FAILED,
                                    "labels": [{"name": name} for name in labels]}
        github = Mock()
        github.request.return_value = original
        github.pages.return_value = files
        with patch.object(worker, "revert_tree", return_value=TREE), \
                patch.object(worker, "commit", return_value={"tree": {"sha": tree}, "parents": [{"sha": FAILED}]}):
            return worker.recovery_context(github, pr or self.revert_pr())

    def test_a_revert_of_a_merged_workload_update_is_recognised(self):
        original, update, failed, tree, files = self.context()
        self.assertEqual((update, failed, tree), (UPDATE, FAILED, TREE))

    def test_anything_that_is_not_the_exact_inverse_of_a_held_workload_update_is_not(self):
        cases = {
            "no hold on the original": dict(labels=()),
            "a tree that is not the parent's": dict(tree="e" * 40),
            "a diff that is no update": dict(files=[FILES[0] | {"patch": FILES[0]["patch"] + "\n+  extra: true"}]),
            "a PR from another author": dict(pr=self.revert_pr(user={"login": "someone-else"})),
        }
        for name, arguments in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.context(**arguments))


class RevertHandlingTest(unittest.TestCase):
    def pending(self, update, flag):
        github, audit = Mock(), Mock()
        pr = renovate_pr() | {"number": 124, "head": {"ref": REVERT_REF, "sha": HEAD}}
        with patch.object(worker, "recovery_context", return_value=(renovate_pr(), update, FAILED, TREE, FILES)), \
                patch.object(worker, "WORKLOAD_REVERT_MERGE", flag):
            result = worker.reconcile_recovery(github, [pr], BASE, audit)
        return result, github, audit

    def test_an_open_workload_revert_pauses_merges_and_waits_for_an_operator(self):
        result, github, audit = self.pending(UPDATE, flag=False)
        self.assertTrue(result)
        github.request.assert_not_called()
        audit.record.assert_called_once_with(123, HEAD, BASE, "revert open for operator decision")

    def test_a_workload_revert_is_handled_by_the_worker_unless_the_switch_is_turned_off(self):
        # No patched flag: this is what the deployed worker does.
        github, audit = Mock(), Mock()
        pr = renovate_pr() | {"number": 124, "head": {"ref": REVERT_REF, "sha": HEAD}}
        with patch.object(worker, "recovery_context", return_value=(renovate_pr(), UPDATE, FAILED, TREE, FILES)):
            self.assertTrue(worker.WORKLOAD_REVERT_MERGE)
            worker.reconcile_recovery(github, [pr], BASE, audit)
        self.assertTrue(github.request.called)
        self.assertNotIn("revert open for operator decision", [call.args[3] for call in audit.record.call_args_list])

    def test_the_switch_hands_workload_reverts_to_the_worker_like_chart_reverts(self):
        _, github, _ = self.pending(UPDATE, flag=True)
        self.assertTrue(github.request.called)

    def test_chart_reverts_do_not_wait_for_the_switch(self):
        chart = worker.ChartUpdate("zot", "0.1.135", "0.1.136")
        _, github, audit = self.pending(chart, flag=False)
        self.assertTrue(github.request.called)
        self.assertNotIn("revert open for operator decision", [call.args[3] for call in audit.record.call_args_list])

    def test_the_restoration_check_expects_what_the_update_replaced(self):
        with patch.object(worker.approved_rollout, "verify_rollout", return_value=True) as rollout:
            self.assertTrue(worker.restored(UPDATE, FAILED))
        reverted = rollout.call_args.args[0]
        self.assertEqual((reverted.profile, reverted.new, reverted.old), ("aws-cli", UPDATE.old, UPDATE.new))
        chart = worker.ChartUpdate("zot", "0.1.135", "0.1.136")
        with patch.object(worker.node_exporter, "verify_rollout", return_value=True) as exporter:
            self.assertTrue(worker.restored(chart, FAILED))
        self.assertEqual(exporter.call_args.args[:2], (FAILED, "0.1.135"))

    def test_a_merged_workload_revert_counts_only_when_the_old_image_runs_again(self):
        for restored, expected in ((True, True), (False, False)):
            with self.subTest(restored=restored):
                audit = Mock()
                with patch.object(worker, "commit", return_value={"tree": {"sha": TREE}}), \
                        patch.object(worker, "restored", return_value=restored), \
                        patch.object(worker, "owner_comment", side_effect=[None, None]):
                    result = worker.verify_restoration(Mock(), {"number": 124}, renovate_pr(), UPDATE, MERGED, TREE, audit)
                self.assertEqual(result, expected)
                self.assertEqual(audit.record.call_args.args[3],
                                 "rollout restored" if restored else "revert restoration unverified")


if __name__ == "__main__":
    unittest.main()
