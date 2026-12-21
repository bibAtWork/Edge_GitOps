import unittest

from scripts.ci.renovate_rollout import observe, review_reason


REVISION = "a" * 40
TARGET = {"namespace": "demo", "deployment": "web", "container": "web", "image": "demo/web:1.0.2"}


def inventories(revision=REVISION):
    return [{"metadata": {"name": name},
             "status": {"lastAppliedRevision": f"ops/talos_linux@sha1:{revision}",
                        "conditions": [{"type": "Ready", "status": "True"}]}}
            for name in ("flux-system", "operators-ready", "config")]


def deployment(ready=1, image=TARGET["image"], observed=2):
    return {"metadata": {"namespace": "demo", "name": "web", "generation": 2},
            "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "web", "image": image}]}}},
            "status": {"observedGeneration": observed, "replicas": 1, "updatedReplicas": 1,
                       "readyReplicas": ready, "availableReplicas": ready}}


class RenovateRolloutTests(unittest.TestCase):
    def test_author_and_human_review_labels_are_enforced(self):
        renovate = {"author": {"is_bot": True, "login": "app/renovate"}, "isCrossRepository": False,
                    "baseRefName": "ops/talos_linux", "labels": [{"name": "minor-update"}]}
        self.assertIsNone(review_reason(renovate))
        # A critical component is no longer held for its label alone.
        self.assertIsNone(review_reason(renovate | {"labels": [{"name": "minor-update"}, {"name": "manual-review"}]}))
        for label in ("major-update", "rollout-regression"):
            with self.subTest(label=label):
                self.assertEqual(review_reason(renovate | {"labels": [{"name": "minor-update"}, {"name": label}]}),
                                 "held for human review")
        self.assertEqual(review_reason(renovate | {"author": {"is_bot": False, "login": "app/renovate"}}),
                         "not a Renovate PR")
        self.assertIsNotNone(review_reason(renovate | {"baseRefName": "main"}))
        self.assertIsNotNone(review_reason(renovate | {"isCrossRepository": True}))

    def test_newer_or_missing_flux_revision_cannot_verify_rollout(self):
        for flux in (inventories("b" * 40), inventories()[:-1]):
            with self.subTest(flux=flux):
                self.assertEqual(observe(REVISION, flux, [deployment()], [TARGET])[0], "unverified")

    def test_previous_or_unready_replicas_do_not_pass(self):
        for workload in (deployment(observed=1), deployment(ready=0), deployment(image="demo/web:1.0.1")):
            with self.subTest(workload=workload):
                self.assertEqual(observe(REVISION, inventories(), [workload], [TARGET])[0], "rollout_not_ready")
        self.assertEqual(observe(REVISION, inventories(), [deployment()], [TARGET]), ("rollout_ready", []))
