"""The local-path provisioner profile: which diffs qualify, the CI replay and the cluster canary."""

import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts.ci import renovate_smoke as smoke
from scripts.ci import renovate_workload_policy as policy
from scripts.ci import renovate_workload_review as review
from scripts.ci.tests.test_cluster_maintainer import BASE, worker


REPOSITORY = "docker.io/rancher/local-path-provisioner"
PROVISIONER = policy.LOCAL_PATH
ROOT = Path(__file__).resolve().parents[3]


def diff(old, new, filename=PROVISIONER, prefix="v"):
    patch_text = (f"@@ -60,3 +60,3 @@\n-          image: {REPOSITORY}:{prefix}{old}\n"
                  f"+          image: {REPOSITORY}:{prefix}{new}")
    return [{"filename": filename, "status": "modified", "patch": patch_text}]


class QualifyingDiffTest(unittest.TestCase):
    def test_a_patch_release_qualifies_with_the_exact_references(self):
        self.assertEqual(policy.workload_update(diff("0.0.39", "0.0.40")),
                         policy.WorkloadUpdate("local-path", f"{REPOSITORY}:v0.0.39", f"{REPOSITORY}:v0.0.40"))

    def test_a_minor_release_qualifies_because_the_canary_judges_it_the_same_way(self):
        self.assertEqual(policy.workload_update(diff("0.0.39", "0.1.0")),
                         policy.WorkloadUpdate("local-path", f"{REPOSITORY}:v0.0.39", f"{REPOSITORY}:v0.1.0"))

    def test_everything_else_stays_with_a_human(self):
        extra = diff("0.0.39", "0.0.40")
        extra[0]["patch"] += f"\n-          image: {REPOSITORY}:v0.0.39\n+          image: {REPOSITORY}:v0.0.40"
        helper = diff("0.0.39", "0.0.40") + [{
            "filename": "cluster/base/infrastructure/00-local-path-provisioner/config/helperPod.yaml",
            "status": "modified", "patch": "@@ -1 +1 @@\n-    image: busybox:1.37\n+    image: busybox:1.38"}]
        cases = {
            "major": diff("0.0.39", "1.0.0"),
            "downgrade": diff("0.0.39", "0.0.38"),
            "same version": diff("0.0.39", "0.0.39"),
            "tag without the v prefix": diff("0.0.39", "0.0.40", prefix=""),
            "another repository": [{**diff("0.0.39", "0.0.40")[0], "patch": diff("0.0.39", "0.0.40")[0]["patch"]
                                    .replace(REPOSITORY, "docker.io/library/busybox")}],
            "an extra edited line": extra,
            "the helper image changed in the same PR": helper,
            "another file": diff("0.0.39", "0.0.40", filename="cluster/base/infrastructure/other.yaml"),
        }
        for name, files in cases.items():
            with self.subTest(name):
                self.assertIsNone(policy.workload_update(files))

    def test_the_review_selects_the_candidate_within_its_major(self):
        old = f"{REPOSITORY}:v0.0.39"
        for new in (f"{REPOSITORY}:v0.0.40", f"{REPOSITORY}:v0.1.0"):
            self.assertEqual(review.selected_image("local-path", (old, new), REPOSITORY), new)
        for bad in (f"{REPOSITORY}:v1.0.0", f"{REPOSITORY}:0.0.40", f"{REPOSITORY}:v0.0.38"):
            with self.subTest(bad), self.assertRaises(ValueError):
                review.selected_image("local-path", (old, bad), REPOSITORY)

    def test_the_review_refuses_a_pr_that_changes_more_than_the_image(self):
        base_docs = list(yaml.safe_load_all((ROOT / PROVISIONER).read_text(encoding="utf-8")))
        head_docs = copy.deepcopy(base_docs)
        deployment = next(doc for doc in head_docs if doc and doc["kind"] == "Deployment")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        container["image"] = f"{REPOSITORY}:v0.0.40"
        read = lambda revision, _: copy.deepcopy(head_docs if revision == "head" else base_docs)
        self.assertEqual(review.images_for_update("local-path", read, "base", "head"), f"{REPOSITORY}:v0.0.40")
        container["args"] = ["--extra"]
        with self.assertRaises(ValueError):
            review.images_for_update("local-path", read, "base", "head")


class ProfileRegistryTest(unittest.TestCase):
    def test_the_profile_is_known_to_ci_the_policy_and_the_rollout_check(self):
        from scripts.ci import renovate_workflows as workflows

        self.assertEqual(workflows.workload_profile({PROVISIONER}), "local-path")
        self.assertIn(PROVISIONER, workflows.required_workflows.__globals__["PATH_SCOPED"][workflows.WORKLOAD_REVIEW])
        self.assertIn("local-path", worker.approved_rollout.TARGETS)
        self.assertIn("local-path", worker.approved_rollout.CANARIES)

    def test_the_workflow_runs_on_the_provisioner_file_and_gets_a_cluster_for_it(self):
        text = (ROOT / ".github/workflows/renovate-workload-review.yml").read_text(encoding="utf-8")
        self.assertIn(PROVISIONER, text)
        self.assertIn("steps.profile.outputs.name == 'local-path'", text)


SINCE = datetime(2026, 12, 20, 8, 0, 0, tzinfo=timezone.utc)
NAMESPACE, CANARY = "local-path-storage", "local-path-canary"


def stamp(seconds):
    return (SINCE + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(name, seconds, failed=None, succeeded=None):
    return {"metadata": {"name": name, "creationTimestamp": stamp(seconds)},
            "status": {key: value for key, value in (("failed", failed), ("succeeded", succeeded)) if value}}


def volume(name, seconds, claim=f"{CANARY}-29962600-abcde-data", namespace=NAMESPACE):
    return {"metadata": {"name": name, "creationTimestamp": stamp(seconds)},
            "spec": {"claimRef": {"namespace": namespace, "name": claim}}}


def verdict(jobs=(), volumes=(), success=None, seen=None):
    rollout = worker.approved_rollout
    when = SINCE + timedelta(seconds=success) if success is not None else None
    return rollout.canary_verdict(SINCE, NAMESPACE, CANARY, list(jobs), when, list(volumes), seen or {})


class CanaryVerdictTest(unittest.TestCase):
    def test_nothing_is_proven_before_a_canary_ran_on_the_new_pod(self):
        self.assertEqual(verdict()[0], None)

    def test_a_volume_still_present_proves_only_the_create_path(self):
        result, seen = verdict(volumes=[volume("pv-1", 20)], success=30)
        self.assertIsNone(result)
        self.assertEqual(set(seen), {"pv-1"})

    def test_a_volume_created_after_the_rollout_and_since_deleted_proves_both_paths(self):
        _, seen = verdict(volumes=[volume("pv-1", 20)], success=30)
        self.assertTrue(verdict(volumes=[], success=30, seen=seen)[0])

    def test_the_deletion_alone_does_not_count_without_a_success_after_the_volume_was_created(self):
        _, seen = verdict(volumes=[volume("pv-1", 20)])
        self.assertIsNone(verdict(volumes=[], success=10, seen=seen)[0])
        self.assertIsNone(verdict(volumes=[], success=None, seen=seen)[0])

    def test_a_volume_that_existed_before_the_rollout_proves_nothing_when_it_goes(self):
        _, seen = verdict(volumes=[volume("pv-old", -300)], success=30)
        self.assertEqual(seen, {})
        self.assertIsNone(verdict(volumes=[], success=30, seen=seen)[0])

    def test_only_the_canary_volumes_count(self):
        elsewhere = volume("pv-2", 20, claim="filer-meta-pg-1-data", namespace="seaweedfs")
        same_namespace = volume("pv-3", 20, claim="something-else-data")
        _, seen = verdict(volumes=[elsewhere, same_namespace], success=30)
        self.assertEqual(seen, {})

    def test_a_failed_canary_after_the_rollout_fails_the_check(self):
        self.assertFalse(verdict(jobs=[job(f"{CANARY}-1", 15, failed=1)])[0])

    def test_failures_from_before_the_rollout_and_from_other_jobs_are_ignored(self):
        self.assertIsNone(verdict(jobs=[job(f"{CANARY}-1", -10, failed=1), job("manual-1", 15, failed=1)])[0])


class CanaryReadingTest(unittest.TestCase):
    def test_the_rollout_time_comes_from_the_completed_progress_condition(self):
        rollout = worker.approved_rollout
        done = {"status": {"conditions": [
            {"type": "Available", "reason": "MinimumReplicasAvailable", "lastUpdateTime": stamp(1)},
            {"type": "Progressing", "reason": "NewReplicaSetAvailable", "lastUpdateTime": stamp(7)}]}}
        self.assertEqual(rollout.rolled_out_at(done), SINCE + timedelta(seconds=7))
        rolling = {"status": {"conditions": [
            {"type": "Progressing", "reason": "ReplicaSetUpdated", "lastUpdateTime": stamp(7)}]}}
        self.assertIsNone(rollout.rolled_out_at(rolling))
        self.assertIsNone(rollout.rolled_out_at({}))

    def test_before_a_merge_the_latest_scheduled_canary_must_have_succeeded_recently(self):
        healthy = worker.approved_rollout.canary_healthy
        now = SINCE + timedelta(minutes=4)
        status = lambda success, scheduled: {"lastSuccessfulTime": stamp(success), "lastScheduleTime": stamp(scheduled)}
        self.assertTrue(healthy(status(180 + 9, 180), now))
        self.assertFalse(healthy(status(9, 180 + 180), now), "the latest scheduled run did not succeed")
        self.assertFalse(healthy(status(-1000, -1000), now), "the last success is too old")
        self.assertFalse(healthy({}, now))
        self.assertFalse(healthy({"lastScheduleTime": stamp(0)}, now))


class CanaryTimingTest(unittest.TestCase):
    """The canary's own timing decides whether a healthy update is verified in time.

    A check that runs out of time is read as a regression and opens a revert, so a canary that is
    too slow for the wait blames a good update. Ten minutes between runs does not fit.
    """

    FLUX_APPLY = 120  # source poll of a minute plus the apply, with margin
    RUN_AND_DELETE = 30  # the pod, then the provisioner's helper pod for the deletion
    POLL = 10

    def setUp(self):
        manifest = yaml.safe_load((ROOT / "cluster/base/infrastructure/00-local-path-provisioner/canary.yaml")
                                  .read_text(encoding="utf-8"))
        minute = manifest["spec"]["schedule"].split()[0]
        self.assertRegex(minute, r"^\*/\d+$", "the timing below assumes a fixed step in minutes")
        self.interval = int(minute[2:]) * 60
        self.job = manifest["spec"]["jobTemplate"]["spec"]
        self.rollout = worker.approved_rollout

    def test_a_canary_after_the_rollout_fits_inside_the_wait(self):
        worst = self.FLUX_APPLY + self.interval + self.RUN_AND_DELETE + self.job["ttlSecondsAfterFinished"] + self.POLL
        self.assertLessEqual(worst, self.rollout.TIMEOUTS["local-path"])

    def test_the_wait_ends_before_the_maintainers_own_deadline(self):
        # The wait starts after the merge, which comes after the scan.
        self.assertLessEqual(self.rollout.TIMEOUTS["local-path"] + 60, 780)

    def test_the_volume_stays_visible_for_several_readings(self):
        self.assertGreaterEqual(self.job["ttlSecondsAfterFinished"], 3 * self.POLL)

    def test_one_missed_run_does_not_make_the_canary_unhealthy(self):
        self.assertGreaterEqual(self.rollout.CANARY_MAX_AGE.total_seconds(), 2 * self.interval)

    def test_a_stuck_run_ends_before_the_next_one_is_due(self):
        # concurrencyPolicy Forbid skips a run while one is active.
        self.assertLess(self.job["activeDeadlineSeconds"], self.interval)


class CanaryRolloutTest(unittest.TestCase):
    UPDATE = worker.WorkloadUpdate("local-path", f"{REPOSITORY}:v0.0.39", f"{REPOSITORY}:v0.0.40")

    def run_check(self, readings, snapshots=None):
        rollout = worker.approved_rollout
        clock = iter(range(0, 10_000, 10))
        with patch.object(rollout.time, "sleep"), patch.object(rollout.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(rollout, "snapshot", side_effect=snapshots or (lambda *a, **k: True)), \
                patch.object(rollout, "canary", side_effect=readings) as canary:
            return rollout.verify_rollout(self.UPDATE, BASE), canary

    def test_the_rollout_is_verified_only_once_the_canary_proves_it(self):
        result, canary = self.run_check([(None, {}), (None, {}), (True, {})])
        self.assertTrue(result)
        self.assertEqual(canary.call_count, 3)

    def test_a_failing_canary_fails_the_rollout_at_once(self):
        result, canary = self.run_check([(None, {}), (False, {})])
        self.assertFalse(result)
        self.assertEqual(canary.call_count, 2)

    def test_a_canary_that_never_proves_it_times_out_inside_the_maintainers_deadline(self):
        timeout = worker.approved_rollout.TIMEOUTS["local-path"]
        self.assertLess(timeout, 780 - 60, "the CronJob's activeDeadlineSeconds minus a scan")
        result, _ = self.run_check([(None, {})] * 1000)
        self.assertFalse(result)

    def test_the_canary_is_not_asked_before_the_pods_are_up(self):
        result, canary = self.run_check([(True, {})], snapshots=[False, True])
        self.assertTrue(result)
        self.assertEqual(canary.call_count, 1)

    def test_a_profile_without_a_canary_is_verified_by_its_workloads_alone(self):
        rollout = worker.approved_rollout
        update = worker.WorkloadUpdate("aws-cli", "amazon/aws-cli:2.42.5", "amazon/aws-cli:2.44.2")
        with patch.object(rollout, "snapshot", return_value=True), patch.object(rollout, "canary") as canary:
            self.assertTrue(rollout.verify_rollout(update, BASE))
        canary.assert_not_called()

    def test_the_baseline_needs_a_healthy_canary_and_the_candidate_check_does_not_read_it(self):
        rollout = worker.approved_rollout
        applied = {"status": {"lastAppliedRevision": f"ops/talos_linux@sha1:{BASE}"}}
        paths = []

        def get(path):
            paths.append(path)
            return {"status": {}} if "cronjobs" in path else applied

        with patch.object(rollout, "kube_get", side_effect=get), patch.object(rollout, "ready", return_value=True), \
                patch.object(rollout, "workload_ready", return_value=True):
            with patch.object(rollout, "canary_healthy", return_value=False):
                self.assertFalse(rollout.snapshot(self.UPDATE, BASE))
            with patch.object(rollout, "canary_healthy", return_value=True):
                self.assertTrue(rollout.snapshot(self.UPDATE, BASE))
            paths.clear()
            self.assertTrue(rollout.snapshot(self.UPDATE, BASE, candidate=True))
        self.assertFalse([path for path in paths if "cronjobs" in path])


class ReplayInCiTest(unittest.TestCase):
    IMAGE = f"{REPOSITORY}:v0.0.40"

    def replay(self, outputs=None, context=smoke.ISOLATED_CONTEXT, failing=None):
        calls = []
        outputs = {"get pods": self.IMAGE, "get pvc": "ci-canary-x7k2p-data pvc-123\n"} | (outputs or {})

        def kubectl(ctx, *args):
            calls.append(args)
            key = " ".join(args[:2])
            if failing and key == failing:
                raise RuntimeError(f"kubectl {args[0]} failed")
            return outputs.get(key, "")

        files = {f"{smoke.LOCAL_PATH_DIRECTORY}/kustomization.yaml": "resources: []\n"}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(smoke, "kubectl", side_effect=kubectl), patch.object(smoke, "repository_files", return_value=files):
            try:
                smoke.local_path(context, self.IMAGE, "h" * 40, directory)
                error = None
            except (RuntimeError, ValueError) as caught:
                error = caught
        return [" ".join(args[:2]) for args in calls], calls, error

    def test_the_provisioner_is_replaced_then_a_volume_is_created_and_deleted(self):
        steps, calls, error = self.replay()
        self.assertIsNone(error)
        order = ["delete deployment", "apply -f", "rollout status", "get pods", "create job", "wait --for=condition=complete",
                 "get pvc", "delete job", "wait --for=delete"]
        positions = [steps.index(step) for step in order]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(calls[-1], ("wait", "--for=delete", "pv/pvc-123", "--timeout=180s"))

    def test_it_only_runs_in_the_isolated_cluster(self):
        steps, _, error = self.replay(context="live-cluster")
        self.assertIsInstance(error, ValueError)
        self.assertEqual(steps, [])

    def test_a_provisioner_that_is_not_the_candidate_is_held_before_any_volume_is_made(self):
        steps, _, error = self.replay({"get pods": f"{REPOSITORY}:v0.0.39"})
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("create job", steps)

    def test_one_claim_is_required_so_the_deletion_that_is_awaited_is_the_canarys(self):
        for output in ("", "ci-canary-a-data pvc-1\nci-canary-b-data pvc-2\n", "other-data pvc-9\n"):
            with self.subTest(output):
                steps, _, error = self.replay({"get pvc": output})
                self.assertIsInstance(error, RuntimeError)
                self.assertNotIn("wait --for=delete", steps)

    def test_a_canary_that_does_not_complete_never_reaches_the_deletion(self):
        steps, _, error = self.replay(failing="wait --for=condition=complete")
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIn("delete job", steps)

    def test_a_volume_that_is_never_deleted_fails_the_replay(self):
        _, _, error = self.replay(failing="wait --for=delete")
        self.assertIsInstance(error, RuntimeError)


if __name__ == "__main__":
    unittest.main()
