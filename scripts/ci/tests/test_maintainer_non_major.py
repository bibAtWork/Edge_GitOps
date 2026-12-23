"""The maintainer in "non-major" scope: what it merges, verifies, reverts and leaves alone."""

import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "cluster/base/applications/cluster-maintainer/maintainer.py"
spec = importlib.util.spec_from_file_location("cluster_maintainer_non_major", MODULE)
worker = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(MODULE.parent), str(Path(__file__).resolve().parents[1]), *sys.path]):
    spec.loader.exec_module(worker)

HEAD, BASE, MERGED = "a" * 40, "b" * 40, "c" * 40
GUARD = worker.rollout_guard
NOON = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 22, 1, 30, tzinfo=timezone.utc)
CERT = [{"filename": "cluster/base/infrastructure/06-cert-manager/helmrelease.yaml", "status": "modified",
         "patch": "-      version: v1.21.3\n+      version: v1.21.4"}]
LONGHORN = [{"filename": "cluster/base/infrastructure/32-longhorn/helmrelease.yaml", "status": "modified",
             "patch": "-      version: 1.13.1\n+      version: 1.13.2"}]
ORDINARY = GUARD.ClusterUpdate(window=False, revertible=True)
NO_REVERT = GUARD.ClusterUpdate(window=True, revertible=False)


def renovate_pr(*labels):
    return {"number": 7, "state": "open", "user": {"login": "renovate[bot]", "type": "Bot"},
            "base": {"ref": worker.BRANCH},
            "head": {"sha": HEAD, "ref": "renovate/x", "repo": {"full_name": worker.REPO}},
            "labels": [{"name": name} for name in (labels or ("minor-update",))],
            "draft": False, "mergeable_state": "clean"}


class NonMajor(unittest.TestCase):
    def setUp(self):
        for target, value in (("SCOPE", "non-major"),):
            patcher = patch.object(worker, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def patched(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock


class ClassifyTest(NonMajor):
    def setUp(self):
        super().setUp()
        self.approval = self.patched(worker, "approval", return_value=True)
        self.patched(worker, "previous_regression", return_value=False)
        self.patched(worker, "merge_readiness", return_value="eligible")
        self.now = self.patched(worker, "utcnow", return_value=NOON)

    def classify(self, files, pr=None):
        github = Mock()
        github.pages.return_value = files
        return worker.classify(github, pr or renovate_pr(), BASE)

    def test_an_update_without_a_profile_is_eligible(self):
        self.assertEqual(self.classify(CERT), ("eligible", ORDINARY))

    def test_a_critical_component_label_no_longer_holds_it_back(self):
        self.assertEqual(self.classify(CERT, renovate_pr("minor-update", "manual-review")), ("eligible", ORDINARY))

    def test_a_major_or_a_regressed_update_stays_with_a_person(self):
        for label in ("major-update", "rollout-regression"):
            with self.subTest(label=label):
                outcome, update = self.classify(CERT, renovate_pr("minor-update", label))
                self.assertIn("human review", outcome)
                self.assertIsNone(update)

    def test_a_branch_that_regressed_before_stays_with_a_person(self):
        with patch.object(worker, "previous_regression", return_value=True):
            self.assertIn("regression", self.classify(CERT)[0])

    def test_without_the_attestation_nothing_is_eligible(self):
        self.approval.return_value = False
        self.assertEqual(self.classify(CERT), ("awaiting current CI and security approval", None))

    def test_data_components_wait_for_the_night(self):
        self.assertTrue(self.classify(LONGHORN)[0].startswith("waiting for the maintenance window"))
        self.now.return_value = NIGHT
        self.assertEqual(self.classify(LONGHORN), ("eligible", NO_REVERT))

    def test_the_pilot_scope_still_holds_it(self):
        with patch.object(worker, "SCOPE", "pilot"):
            self.assertIn("no verified workload rollout", self.classify(CERT)[0])

    def test_a_rebase_for_a_data_component_is_only_asked_before_its_window(self):
        self.assertTrue(worker.merge_candidate_diff(CERT))
        self.assertFalse(worker.merge_candidate_diff(LONGHORN))
        self.now.return_value = NIGHT
        self.assertTrue(worker.merge_candidate_diff(LONGHORN))


class NightSlotTest(NonMajor):
    """Who is rebased while the night window is open. #7 is Longhorn (night only), #9 is not."""

    def setUp(self):
        super().setUp()
        self.now = self.patched(worker, "utcnow", return_value=NIGHT)
        self.patched(worker, "policy_hold", return_value=None)
        self.pushed, self.behind = {}, {}
        self.github = Mock()
        self.github.request.side_effect = self.request
        self.github.pages.side_effect = lambda path, collection=None: (
            [] if path.endswith("/check-runs") else {7: LONGHORN, 9: CERT}[int(path.split("/")[-2])])

    def candidate(self, number, hours_ago, behind=True):
        head = f"{number:040x}"
        self.pushed[head] = self.now.return_value - timedelta(hours=hours_ago)
        self.behind[head] = behind
        pr = renovate_pr()
        return pr | {"number": number, "head": pr["head"] | {"sha": head}}

    def request(self, path, payload=None, method=None):
        if "/git/commits/" in path:
            when = self.pushed[path.rsplit("/", 1)[1]]
            return {"committer": {"date": when.strftime("%Y-%m-%dT%H:%M:%SZ")}}
        if "/compare/" in path:
            return {"behind_by": 1 if self.behind[path.rsplit(".", 1)[1]] else 0}
        return {}

    def asked(self, *candidates):
        self.github.request.reset_mock()
        worker.request_rebase(self.github, list(candidates), BASE, Mock())
        return [int(c.args[0].split("/")[-2]) for c in self.github.request.call_args_list
                if c.args[0].endswith("/labels")]

    def test_a_night_update_goes_first_although_another_waited_longer(self):
        self.assertEqual(self.asked(self.candidate(9, 30), self.candidate(7, 3)), [7])

    def test_tonights_rebase_keeps_the_branch_until_the_window_closes(self):
        # Its checks are done; rebasing #9 would let it merge and move the base under #7.
        self.assertEqual(self.asked(self.candidate(9, 30), self.candidate(7, 0.5, behind=False)), [])
        self.now.return_value = NIGHT.replace(hour=2, minute=30)
        self.assertEqual(self.asked(self.candidate(9, 30), self.candidate(7, 1.5, behind=False)), [])

    def test_an_older_rebase_does_not_hold_the_others(self):
        self.assertEqual(self.asked(self.candidate(9, 30), self.candidate(7, 24, behind=False)), [9])

    def test_after_the_last_rebase_time_only_others_are_rebased(self):
        self.now.return_value = NIGHT.replace(hour=2, minute=0)
        self.assertEqual(self.asked(self.candidate(9, 3), self.candidate(7, 30)), [9])

    def test_by_day_nothing_is_held_and_no_night_update_is_rebased(self):
        self.now.return_value = NOON
        self.assertEqual(self.asked(self.candidate(9, 3), self.candidate(7, 0.5, behind=False)), [9])
        self.assertEqual(self.asked(self.candidate(7, 30)), [])


class MergeTest(NonMajor):
    def setUp(self):
        super().setUp()
        self.classify = self.patched(worker, "classify", return_value=("eligible", ORDINARY))
        self.patched(worker, "branch_head", return_value=BASE)
        self.patched(worker, "strict_branch_checks", return_value=True)
        self.blockers = self.patched(GUARD, "blockers", return_value="")
        self.verify = self.patched(GUARD, "verify", return_value=(True, []))
        self.comment = self.patched(worker, "owner_comment", return_value=False)
        self.revert = self.patched(worker, "hold_and_revert")
        self.rebase = self.patched(worker, "request_rebase")
        self.github, self.audit = Mock(), Mock()
        self.audit.entries = {}
        self.github.pages.return_value = [renovate_pr()]
        self.merge_result = {"merged": True, "sha": MERGED}

        def request(path, payload=None, method=None):
            if path.endswith("/merge"):
                if isinstance(self.merge_result, Exception):
                    raise self.merge_result
                return self.merge_result
            return renovate_pr()
        self.github.request.side_effect = request

    def decisions(self):
        return [call.args[3] for call in self.audit.record.call_args_list]

    def merges(self):
        return [c for c in self.github.request.call_args_list if c.args[0].endswith("/merge")]

    def test_it_merges_marks_the_rollout_verifies_and_records_it(self):
        worker.reconcile(self.github, self.audit, "merge")
        self.assertEqual(len(self.merges()), 1)
        markers = [c.args[2] for c in self.comment.call_args_list]
        self.assertEqual(markers, [worker.rollout_marker(HEAD, BASE), worker.healthy_marker(MERGED)])
        self.verify.assert_called_once_with(MERGED, worker.node_exporter.kube_get, extra=None)
        self.assertEqual(self.decisions()[-1], "rollout verified")
        self.revert.assert_not_called()

    def test_a_blocked_cluster_is_not_merged_into(self):
        self.blockers.return_value = "the cluster is not healthy: deployment demo/web"
        worker.reconcile(self.github, self.audit, "merge")
        self.assertEqual(self.merges(), [])
        self.assertIn("waiting: the cluster is not healthy: deployment demo/web", self.decisions())

    def test_a_regression_is_reverted(self):
        self.verify.return_value = (False, ["deployment demo/web"])
        with self.assertRaises(worker.APIError):
            worker.reconcile(self.github, self.audit, "merge")
        self.revert.assert_called_once()
        self.assertEqual(self.revert.call_args.args[2], MERGED)
        self.assertNotIn(worker.healthy_marker(MERGED), [c.args[2] for c in self.comment.call_args_list])

    def test_a_component_that_cannot_go_back_is_held_not_reverted(self):
        self.classify.return_value = ("eligible", NO_REVERT)
        self.verify.return_value = (False, ["volume longhorn-system/x"])
        with self.assertRaises(worker.APIError):
            worker.reconcile(self.github, self.audit, "merge")
        self.revert.assert_not_called()
        labels = [c for c in self.github.request.call_args_list if c.args[0].endswith("/issues/7/labels")]
        self.assertIn("rollout-regression", labels[0].args[1]["labels"])

    def test_a_maintenance_run_neither_verifies_nor_reverts(self):
        self.verify.return_value = (None, [])
        worker.reconcile(self.github, self.audit, "merge")
        self.revert.assert_not_called()
        self.assertEqual(self.decisions()[-1], "rollout verification interrupted by maintenance")

    def test_a_refused_merge_does_not_stop_the_scan(self):
        self.merge_result = worker.APIError("GitHub HTTP 403", 403)
        worker.reconcile(self.github, self.audit, "merge")
        self.assertIn("GitHub refused the merge (HTTP 403)", self.decisions())
        self.verify.assert_not_called()

    def test_review_mode_merges_nothing(self):
        worker.reconcile(self.github, self.audit, "review")
        self.assertEqual(self.merges(), [])


class ResumeTest(NonMajor):
    """A run killed between its merge and the verdict is finished by the next one."""

    def setUp(self):
        super().setUp()
        self.markers = {worker.rollout_marker(HEAD, BASE)}
        self.patched(worker, "owner_comment",
                     side_effect=lambda github, number, marker, create=False: marker in self.markers)
        self.patched(worker, "commit", return_value={"parents": [{"sha": BASE}]})
        self.settle = self.patched(worker, "settle", return_value=True)
        self.github = Mock()
        self.github.request.return_value = renovate_pr()

    def resume(self, files=CERT):
        return worker.resume_verification(self.github, renovate_pr(), files, MERGED, Mock())

    def test_an_unjudged_merge_is_judged_before_anything_else(self):
        self.assertFalse(self.resume())
        self.settle.assert_called_once()
        self.settle.return_value = False
        self.assertTrue(self.resume())

    def test_a_judged_or_foreign_merge_is_left_alone(self):
        self.markers.add(worker.healthy_marker(MERGED))
        self.assertFalse(self.resume())
        self.markers = set()
        self.assertFalse(self.resume())
        self.settle.assert_not_called()

    def test_a_held_regression_is_not_judged_again(self):
        self.markers = {worker.rollout_marker(HEAD, BASE)}
        self.github.request.return_value = renovate_pr("minor-update", "rollout-regression")
        self.assertFalse(self.resume(LONGHORN))
        self.settle.assert_not_called()


class RecoveryTest(NonMajor):
    def test_only_a_revertible_update_may_be_taken_back(self):
        self.assertEqual(worker.recoverable(CERT), ORDINARY)
        self.assertIsNone(worker.recoverable(LONGHORN))
        with patch.object(worker, "SCOPE", "pilot"):
            self.assertIsNone(worker.recoverable(CERT))

    def test_a_reverted_update_is_restored_when_the_cluster_is_healthy_again(self):
        for verdict, restored in ((True, True), (False, False), (None, False)):
            with self.subTest(verdict=verdict), patch.object(GUARD, "verify", return_value=(verdict, [])):
                self.assertIs(worker.restored(ORDINARY, MERGED), restored)


class FeedbackTest(NonMajor):
    def sync(self, outcome, labels=("minor-update",)):
        github = Mock()
        github.request.return_value = renovate_pr(*labels)
        github.pages.return_value = []
        feedback = worker.ReviewFeedback.__new__(worker.ReviewFeedback)
        feedback.github, feedback.author, feedback.label_ready = github, 1, True
        feedback.sync(renovate_pr(*labels), outcome)
        return [c for c in github.request.call_args_list if "/labels" in c.args[0]]

    def test_waiting_does_not_ask_for_a_person(self):
        for outcome in ("waiting: outside the maintenance window", "awaiting current CI and security approval"):
            with self.subTest(outcome=outcome):
                self.assertEqual(self.sync(outcome), [])

    def test_a_hold_does(self):
        self.assertEqual(len(self.sync("human review (major-update)")), 1)


class StateCommentTest(unittest.TestCase):
    """The markers are the worker's memory across runs; the note below them is for readers."""

    MARKERS = (worker.rollout_marker(HEAD, BASE), worker.healthy_marker(MERGED),
               f"<!-- cluster-maintainer:restored:{MERGED} -->")

    def github(self, *bodies, login=worker.OWNER):
        github = Mock()
        github.pages.return_value = [{"body": body, "user": {"login": login}} for body in bodies]
        return github

    def test_a_new_state_comment_is_visible(self):
        for marker in self.MARKERS:
            github = self.github()
            self.assertFalse(worker.owner_comment(github, 7, marker, create=True))
            body = github.request.call_args.args[1]["body"]
            self.assertEqual(body.split("\n")[0], marker)
            visible = body.split("\n", 1)[1].strip()
            self.assertTrue(visible.startswith("Cluster maintainer: "), visible)

    def test_recorded_state_is_found_and_not_posted_again(self):
        marker = self.MARKERS[0]
        # Written now, saved through the web editor, and written before the note existed.
        for body in (f"{marker}\nnote", f"{marker}\r\nnote", marker):
            github = self.github(body)
            self.assertTrue(worker.owner_comment(github, 7, marker, create=True), body)
            github.request.assert_not_called()

    def test_only_the_owners_first_line_counts(self):
        marker = self.MARKERS[1]
        self.assertFalse(worker.owner_comment(self.github(f"{marker}\nnote", login="someone"), 7, marker))
        self.assertFalse(worker.owner_comment(self.github(f"> quoted\n{marker}"), 7, marker))
        self.assertFalse(worker.owner_comment(self.github(f"{marker} and more"), 7, marker))


if __name__ == "__main__":
    unittest.main()
