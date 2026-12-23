"""The maintainer's rules for merging everything that is not a major version."""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[3]
MAINTAINER = ROOT / "cluster/base/applications/cluster-maintainer"
with patch.object(sys, "path", [str(MAINTAINER), *sys.path]):
    import ci_retries
    import rollout_guard as guard

REVISION = "a" * 40
NIGHT = datetime(2026, 12, 22, 1, 30, tzinfo=timezone.utc)
NOON = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
INFRA = "cluster/base/infrastructure"


def changed(filename, patch_text="-      tag: v1.2.3\n+      tag: v1.2.4"):
    return {"filename": filename, "status": "modified", "patch": patch_text}


def meta(name, namespace="demo", generation=2, annotations=None):
    return {"name": name, "namespace": namespace, "generation": generation, "annotations": annotations or {}}


def deployment(ready=1, wanted=1, observed=2, name="web"):
    return {"metadata": meta(name), "spec": {"replicas": wanted},
            "status": {"observedGeneration": observed, "replicas": wanted, "updatedReplicas": ready,
                       "readyReplicas": ready, "availableReplicas": ready}}


def flux(ready="True", revision=REVISION, observed=2, suspend=False):
    return {"metadata": meta("config", "flux-system"), "spec": {"suspend": suspend},
            "status": {"observedGeneration": observed, "lastAppliedRevision": f"ops/talos_linux@sha1:{revision}",
                       "conditions": [{"type": "Ready", "status": ready}]}}


def database(phase="Cluster in healthy state", ready=1, hibernated=False):
    annotations = {guard.HIBERNATION: "on"} if hibernated else {}
    return {"metadata": meta("pg", annotations=annotations), "spec": {"instances": 1},
            "status": {"phase": phase, "readyInstances": ready}}


def recovery_point(application, finished, phase="Succeeded", template="recovery-point"):
    return {"spec": {"workflowTemplateRef": {"name": template},
                     "arguments": {"parameters": [{"name": "application", "value": application}]}},
            "status": {"phase": phase, "finishedAt": finished.strftime("%Y-%m-%dT%H:%M:%SZ")}}


class Cluster:
    def __init__(self):
        self.items = {path: [] for _, path, _ in guard.HEALTH}
        self.items["/apis/apps/v1/deployments"] = [deployment()]
        self.flux = flux()
        self.policy = {"data": {"applications": "# application criticality profile\nimmich critical critical\n"
                                                "keycloak critical critical\n"}}
        self.workflows = [recovery_point("immich", NIGHT - timedelta(minutes=20)),
                          recovery_point("keycloak", NIGHT - timedelta(minutes=10))]

    def get(self, path):
        if path in self.items:
            return {"items": self.items[path]}
        if path.endswith("/configmaps/recovery-policy"):
            return self.policy
        if path.endswith("/workflows"):
            return {"items": self.workflows}
        if path.startswith(guard.FLUX):
            return self.flux
        raise AssertionError(path)


class DescribeTest(unittest.TestCase):
    def test_only_ci_and_workstation_files_never_reach_the_cluster(self):
        self.assertIsNone(guard.describe([changed(".github/workflows/x.yml"), changed("bootstrap/ansible/a.yml")]))
        self.assertIsNotNone(guard.describe([changed(".github/workflows/x.yml"),
                                             changed(f"{INFRA}/12-zot/operator/helmrelease.yaml")]))

    def test_an_ordinary_component_merges_any_time_and_can_be_reverted(self):
        self.assertEqual(guard.describe([changed(f"{INFRA}/06-cert-manager/helmrelease.yaml")]),
                         guard.ClusterUpdate(window=False, revertible=True))

    def test_data_and_network_components_wait_for_the_window(self):
        for path in (f"{INFRA}/05-cilium/helmrelease.yaml", f"{INFRA}/32-longhorn/helmrelease.yaml",
                     f"{INFRA}/33-cloudnative-pg/helmrelease.yaml",
                     "cluster/base/applications/lakehouse/deferred/postgres.yaml"):
            with self.subTest(path=path):
                self.assertTrue(guard.describe([changed(path)]).window)

    def test_a_database_image_is_recognised_wherever_it_is_written(self):
        drill = changed(f"{INFRA}/37-backup-system/deferred/workflow-templates/drill-pitr.yaml",
                        "-  imageName: ghcr.io/cloudnative-pg/postgresql:16.15\n"
                        "+  imageName: ghcr.io/cloudnative-pg/postgresql:16.16")
        self.assertEqual(guard.describe([drill]), guard.ClusterUpdate(window=True, revertible=False))

    def test_cilium_can_be_reverted_but_longhorn_and_migrating_applications_cannot(self):
        self.assertTrue(guard.describe([changed(f"{INFRA}/05-cilium/helmrelease.yaml")]).revertible)
        for path in (f"{INFRA}/32-longhorn/helmrelease.yaml", f"{INFRA}/16-immich/helmrelease.yaml",
                     f"{INFRA}/17-paperless-ngx/deployment.yaml", f"{INFRA}/26-keycloak/deployment.yaml"):
            with self.subTest(path=path):
                self.assertFalse(guard.describe([changed(path)]).revertible)

    def test_a_diff_github_does_not_show_gets_the_careful_treatment(self):
        entry = {"filename": f"{INFRA}/06-cert-manager/helmrelease.yaml", "status": "modified"}
        self.assertEqual(guard.describe([entry]), guard.ClusterUpdate(window=True, revertible=False))


class WindowTest(unittest.TestCase):
    def at(self, hour, minute, offset=0):
        return datetime(2026, 12, 22, hour, minute, tzinfo=timezone(timedelta(hours=offset)))

    def test_the_window_opens_with_the_recovery_points_and_closes_before_promotion(self):
        self.assertFalse(guard.in_window(self.at(0, 59)))
        self.assertTrue(guard.in_window(self.at(1, 0)))
        self.assertTrue(guard.in_window(self.at(2, 39)))
        self.assertFalse(guard.in_window(self.at(2, 40)))
        self.assertLess(guard.WINDOW[1] * 60 + guard.TIMEOUT, 3 * 3600 + 1)

    def test_the_window_is_utc_wherever_the_clock_says_it_is(self):
        self.assertTrue(guard.in_window(self.at(2, 30, offset=1)))
        self.assertFalse(guard.in_window(self.at(1, 30, offset=1)))

    def test_rebases_for_the_window_happen_only_while_they_can_still_merge(self):
        self.assertFalse(guard.may_rebase(self.at(0, 59)))  # stale before the window opens
        self.assertTrue(guard.may_rebase(self.at(1, 0)))
        self.assertTrue(guard.may_rebase(self.at(1, 39)))
        self.assertFalse(guard.may_rebase(self.at(1, 40)))
        self.assertFalse(guard.may_rebase(self.at(12, 0)))

    def test_the_last_rebase_leaves_time_for_a_retried_check(self):
        """A check that fails on a download is run again after the first backoff, at the maintainer's
        next run; the CVE gate waits for the others, so it can take that step a second time."""
        step = ci_retries.BACKOFF_MINUTES[0] + 15  # the CronJob runs every 15 minutes
        self.assertGreaterEqual(guard.WINDOW[1] - guard.REBASE_WINDOW[1], 2 * step)


class HealthTest(unittest.TestCase):
    def unhealthy(self, path, item):
        cluster = Cluster()
        cluster.items[path] = [item]
        return guard.health(cluster.get)[0]

    def test_a_healthy_cluster_reads_healthy(self):
        self.assertEqual(guard.health(Cluster().get), ([], False))

    def test_each_kind_of_breakage_is_seen(self):
        daemonset = {"metadata": meta("agent"), "spec": {},
                     "status": {"observedGeneration": 2, "desiredNumberScheduled": 2, "numberReady": 1,
                                "updatedNumberScheduled": 2}}
        statefulset = {"metadata": meta("store"), "spec": {"replicas": 1},
                       "status": {"observedGeneration": 2, "readyReplicas": 1,
                                  "currentRevision": "old", "updateRevision": "new"}}
        volume = {"metadata": meta("pvc"), "status": {"state": "attached", "robustness": "degraded"}}
        node = {"metadata": meta("node"), "status": {"conditions": [{"type": "Ready", "status": "False"}]}}
        paths = {kind: path for kind, path, _ in guard.HEALTH}
        cases = [
            ("deployment", deployment(ready=0)),
            ("deployment", deployment(observed=1)),
            ("statefulset", statefulset),
            # The current revision, but its pod is not ready.
            ("statefulset", {"metadata": meta("db"), "spec": {"replicas": 1},
                             "status": {"observedGeneration": 2, "readyReplicas": 0,
                                        "currentRevision": "new", "updateRevision": "new"}}),
            ("daemonset", daemonset),
            ("database", database(phase="Failing over", ready=0)),
            ("volume", volume),
            ("node", node),
            ("helmrelease", flux(ready="False")),
            ("helmrelease", flux(observed=1)),
            ("kustomization", flux(ready="False")),
        ]
        for kind, item in cases:
            with self.subTest(kind=kind, status=item.get("status")):
                self.assertEqual(len(self.unhealthy(paths[kind], item)), 1)

    def test_what_is_meant_to_be_off_is_not_broken(self):
        paths = {kind: path for kind, path, _ in guard.HEALTH}
        self.assertEqual(self.unhealthy(paths["deployment"], deployment(ready=0, wanted=0)), [])
        self.assertEqual(self.unhealthy(paths["volume"], {"metadata": meta("v"), "status": {"state": "detached"}}), [])
        self.assertEqual(self.unhealthy(paths["helmrelease"], flux(ready="False", suspend=True)), [])
        ondelete = {"metadata": meta("mount"), "spec": {"updateStrategy": {"type": "OnDelete"}},
                    "status": {"observedGeneration": 2, "desiredNumberScheduled": 1, "numberReady": 1}}
        self.assertEqual(self.unhealthy(paths["daemonset"], ondelete), [])

    def test_a_deliberately_stopped_workload_is_maintenance(self):
        cluster = Cluster()
        cluster.items["/apis/postgresql.cnpg.io/v1/clusters"] = [database(ready=0, hibernated=True)]
        self.assertEqual(guard.health(cluster.get), ([], True))
        cluster = Cluster()
        stopped = deployment(ready=0, wanted=0)
        stopped["metadata"]["annotations"] = {guard.MIGRATION_MARK: "replicas=1"}
        cluster.items["/apis/apps/v1/deployments"] = [stopped]
        self.assertTrue(guard.health(cluster.get)[1])


class BlockerTest(unittest.TestCase):
    ANY_TIME = guard.ClusterUpdate(window=False, revertible=True)
    NIGHT_ONLY = guard.ClusterUpdate(window=True, revertible=False)

    def test_a_healthy_cluster_lets_an_ordinary_update_through_at_noon(self):
        self.assertEqual(guard.blockers(self.ANY_TIME, Cluster().get, NOON), "")

    def test_an_unhealthy_cluster_or_a_maintenance_run_blocks_every_update(self):
        cluster = Cluster()
        cluster.items["/apis/apps/v1/deployments"] = [deployment(ready=0)]
        self.assertIn("deployment demo/web", guard.blockers(self.ANY_TIME, cluster.get, NOON))
        cluster = Cluster()
        cluster.items["/apis/postgresql.cnpg.io/v1/clusters"] = [database(hibernated=True)]
        self.assertIn("maintenance", guard.blockers(self.ANY_TIME, cluster.get, NOON))

    def test_data_updates_need_the_window_and_this_nights_points(self):
        self.assertEqual(guard.blockers(self.NIGHT_ONLY, Cluster().get, NIGHT), "")
        self.assertIn("window", guard.blockers(self.NIGHT_ONLY, Cluster().get, NOON))

    def test_data_updates_wait_until_the_volume_migration_has_finished(self):
        cluster = Cluster()
        volume = {"metadata": meta("pvc", "longhorn-system"), "spec": {"dataLocality": "strict-local"},
                  "status": {"state": "attached", "robustness": "healthy"}}
        cluster.items[guard.VOLUMES] = [volume]
        self.assertIn("migration has not finished", guard.blockers(self.NIGHT_ONLY, cluster.get, NIGHT))
        self.assertEqual(guard.blockers(self.ANY_TIME, cluster.get, NIGHT), "")
        volume["spec"]["dataLocality"] = "best-effort"
        self.assertEqual(guard.blockers(self.NIGHT_ONLY, cluster.get, NIGHT), "")

    def test_missing_stale_failed_or_foreign_points_do_not_count(self):
        fresh = recovery_point("immich", NIGHT - timedelta(minutes=20))
        for broken in (None,
                       recovery_point("keycloak", NIGHT - timedelta(hours=25)),
                       recovery_point("keycloak", NIGHT - timedelta(minutes=5), phase="Failed"),
                       recovery_point("keycloak", NIGHT - timedelta(minutes=5), template="promote"),
                       recovery_point("paperless", NIGHT - timedelta(minutes=5))):
            cluster = Cluster()
            cluster.workflows = [fresh] + ([broken] if broken else [])
            with self.subTest(broken=broken and broken["status"]):
                self.assertEqual(guard.blockers(self.NIGHT_ONLY, cluster.get, NIGHT),
                                 "no fresh recovery point for keycloak")

    def test_a_policy_without_applications_covers_nothing(self):
        cluster = Cluster()
        cluster.policy = {"data": {"applications": "# nothing\n"}}
        self.assertIn("lists no application", guard.blockers(self.NIGHT_ONLY, cluster.get, NIGHT))


class VerifyTest(unittest.TestCase):
    def run_verify(self, readings):
        """`readings` yields one mutation of the cluster per health reading."""
        cluster, clock, calls = Cluster(), {"now": 0}, {"n": 0}

        def sleep(seconds):
            clock["now"] += seconds
            calls["n"] += 1
            readings(cluster, calls["n"])
        readings(cluster, 0)
        result = guard.verify(REVISION, cluster.get, sleep=sleep, clock=lambda: clock["now"])
        return result, calls["n"]

    def test_health_has_to_last_before_a_rollout_counts(self):
        result, sleeps = self.run_verify(lambda cluster, n: None)
        self.assertEqual(result, (True, []))
        self.assertEqual(sleeps, guard.SETTLE - 1)

    def test_one_bad_reading_starts_the_count_again(self):
        def flap(cluster, n):
            cluster.items["/apis/apps/v1/deployments"] = [deployment(ready=0 if n == 3 else 1)]
        result, sleeps = self.run_verify(flap)
        self.assertEqual(result, (True, []))
        self.assertEqual(sleeps, 3 + guard.SETTLE)

    def test_a_workload_that_never_recovers_fails_and_is_named(self):
        def broken(cluster, n):
            cluster.items["/apis/apps/v1/deployments"] = [deployment(ready=0)]
        (verdict, unhealthy), sleeps = self.run_verify(broken)
        self.assertFalse(verdict)
        self.assertEqual(unhealthy, ["deployment demo/web"])
        self.assertEqual(sleeps, guard.TIMEOUT // guard.POLL)

    def test_a_revision_flux_never_applies_is_not_verified(self):
        def stale(cluster, n):
            cluster.flux = flux(revision="b" * 40)
        (verdict, unhealthy), _ = self.run_verify(stale)
        self.assertFalse(verdict)
        self.assertEqual(unhealthy, ["Flux has not applied the revision"])

    def test_a_maintenance_run_makes_the_rollout_inconclusive(self):
        def stop(cluster, n):
            if n == 2:
                cluster.items["/apis/postgresql.cnpg.io/v1/clusters"] = [database(ready=0, hibernated=True)]
        (verdict, _), sleeps = self.run_verify(stop)
        self.assertIsNone(verdict)
        self.assertEqual(sleeps, 2)

    def test_an_unreachable_api_is_waited_out_and_then_fails(self):
        def refuse(path):
            raise OSError("connection refused")
        clock = {"now": 0}
        verdict, unhealthy = guard.verify(REVISION, refuse, clock=lambda: clock["now"],
                                          sleep=lambda s: clock.update(now=clock["now"] + s))
        self.assertFalse(verdict)
        self.assertIn("API unreachable", unhealthy[0])


class PermissionTest(unittest.TestCase):
    """Every read the guard makes is granted, and nothing that could read a Secret or write."""

    @classmethod
    def setUpClass(cls):
        documents = yaml.safe_load_all((MAINTAINER / "rollout-reader.yaml").read_text(encoding="utf-8"))
        cls.roles = [d for d in documents if d and d["kind"] in ("Role", "ClusterRole")]

    def granted(self, group, resource, verb, namespace=None):
        for role in self.roles:
            if role["kind"] == "Role" and role["metadata"]["namespace"] != namespace:
                continue
            for rule in role["rules"]:
                if group in rule["apiGroups"] and resource in rule["resources"] and verb in rule["verbs"]:
                    return True
        return False

    def test_every_health_read_is_granted(self):
        for kind, path, _ in guard.HEALTH:
            parts = path.strip("/").split("/")
            group = "" if parts[0] == "api" else parts[1]
            namespace = parts[parts.index("namespaces") + 1] if "namespaces" in parts else None
            with self.subTest(kind=kind):
                self.assertTrue(self.granted(group, parts[-1], "list", namespace), path)

    def test_the_recovery_proof_and_the_flux_reads_are_granted(self):
        self.assertTrue(self.granted("argoproj.io", "workflows", "list", "backup-system"))
        self.assertTrue(self.granted("", "configmaps", "get", "backup-system"))
        self.assertTrue(self.granted("kustomize.toolkit.fluxcd.io", "kustomizations", "get", "flux-system"))

    def test_the_maintainer_only_reads_and_never_a_secret(self):
        for role in self.roles:
            for rule in role["rules"]:
                with self.subTest(role=role["metadata"]["name"], rule=rule):
                    self.assertLessEqual(set(rule["verbs"]), {"get", "list"})
                    self.assertNotIn("secrets", rule["resources"])
                    self.assertNotIn("*", rule["resources"] + rule["apiGroups"])


if __name__ == "__main__":
    unittest.main()
