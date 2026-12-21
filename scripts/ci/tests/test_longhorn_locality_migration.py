"""The strict-local to best-effort migration: every guard, and that it always starts what it stopped."""
import copy
import importlib.util
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "cluster/base/infrastructure/32-longhorn/locality-migration/migrate.py"
SPEC = importlib.util.spec_from_file_location("longhorn_locality_migration", MODULE)
M = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = M
SPEC.loader.exec_module(M)

OLD = "docker.io/longhornio/longhorn-engine:v1.13.0"
NEW = "docker.io/longhornio/longhorn-engine:v1.13.1"
NIGHT = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)


def merge(target, patch):
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            merge(target.setdefault(key, {}), value)
        else:
            target[key] = value


class World:
    """Just enough of the cluster: Longhorn volumes, the workloads on them, the recovery Workflows."""

    def __init__(self, now=NIGHT):
        self.now = now
        self.patches = []
        self.stuck = False              # volumes never detach
        self.engine_upgrade_works = True
        self.start_fails = set()        # workload names that never become healthy again
        self.unhealthy_after_start = set()   # the workload reports unhealthy although its volumes are back
        self.volumes_degraded = set()        # the volumes come back degraded although the workload reports healthy
        self.crash_on_step = None       # raise this from the next step (a signal, an API error)
        self.node_ready = True
        self.volumes, self.clusters, self.deployments, self.workflows = {}, {}, {}, []
        for unit in M.UNITS:
            if unit.kind == "cnpg":
                self.clusters[(unit.namespace, unit.name)] = {
                    "metadata": {"name": unit.name}, "spec": {"instances": 1},
                    "status": {"phase": "Cluster in healthy state", "readyInstances": 1}}
            else:
                self.deployments[(unit.namespace, unit.name)] = {
                    "metadata": {"name": unit.name}, "spec": {"replicas": 2},
                    "status": {"availableReplicas": 2}}
            for claim in unit.claims:
                self.volumes[f"pvc-{claim}"] = {
                    "metadata": {"name": f"pvc-{claim}"},
                    "spec": {"dataLocality": "strict-local", "image": OLD},
                    "status": {"state": "attached", "robustness": "healthy", "currentImage": OLD,
                               "kubernetesStatus": {"namespace": unit.namespace, "pvcName": claim}}}
            self.add_proof(unit.application)

    # recovery system
    def add_proof(self, application, point_age=timedelta(minutes=45), promotion_age=timedelta(hours=23)):
        def workflow(template, **status):
            return {"spec": {"workflowTemplateRef": {"name": template},
                             "arguments": {"parameters": [{"name": "application", "value": application}]}},
                    "status": {"phase": "Succeeded", **status}}
        stamp = lambda moment: moment.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.workflows += [
            workflow("recovery-point", finishedAt=stamp(self.now - point_age)),
            workflow("recovery-point", finishedAt=stamp(self.now - promotion_age - timedelta(hours=1))),
            workflow("promote", startedAt=stamp(self.now - promotion_age)),
        ]

    def drop_proof(self, application, template=None):
        def keep(workflow):
            params = {p["name"]: p["value"] for p in workflow["spec"]["arguments"]["parameters"]}
            same = params["application"] == application and (template is None
                                                             or workflow["spec"]["workflowTemplateRef"]["name"] == template)
            return not same
        self.workflows = [w for w in self.workflows if keep(w)]

    # the world moves on while the run waits
    def step(self):
        if self.crash_on_step:
            error, self.crash_on_step = self.crash_on_step, None
            raise error
        for unit in M.UNITS:
            vols = [v for v in self.volumes.values()
                    if v["status"]["kubernetesStatus"]["pvcName"] in unit.claims
                    and v["status"]["kubernetesStatus"]["namespace"] == unit.namespace]
            if unit.kind == "cnpg":
                cluster = self.clusters[(unit.namespace, unit.name)]
                stopped = cluster["metadata"].get("annotations", {}).get(M.HIBERNATION) == "on"
                self._settle(vols, stopped, unit.name, cluster)
            else:
                deployment = self.deployments[(unit.namespace, unit.name)]
                stopped = deployment["spec"]["replicas"] == 0
                self._settle(vols, stopped, unit.name, deployment)
        for volume in self.volumes.values():
            if (volume["status"]["state"] == "detached" and volume["spec"]["image"] != NEW
                    and self.engine_upgrade_works):
                volume["spec"]["image"] = volume["status"]["currentImage"] = NEW

    def _settle(self, vols, stopped, name, workload):
        if stopped:
            if not self.stuck:
                for v in vols:
                    v["status"]["state"] = "detached"
            if "readyInstances" in workload["status"]:
                workload["status"].update(phase="Cluster is hibernated", readyInstances=0)
            else:
                workload["status"]["availableReplicas"] = 0
        elif name not in self.start_fails:
            for v in vols:
                v["status"].update(state="attached",
                                   robustness="degraded" if name in self.volumes_degraded else "healthy")
            if name in self.unhealthy_after_start:
                return
            if "readyInstances" in workload["status"]:
                workload["status"].update(phase="Cluster in healthy state", readyInstances=1)
            else:
                workload["status"]["availableReplicas"] = workload["spec"]["replicas"]

    # the API
    def get(self, path):
        prefix = "/apis/longhorn.io/v1beta2/namespaces/longhorn-system/"
        if path == prefix + "volumes":
            return {"items": copy.deepcopy(list(self.volumes.values()))}
        if path.startswith(prefix + "volumes/"):
            return copy.deepcopy(self.volumes[path.rsplit("/", 1)[1]])
        if path == prefix + "settings/default-engine-image":
            return {"value": NEW}
        if path == prefix + "nodes":
            return {"items": [{"metadata": {"name": "node-1"}, "status": {"conditions": [
                {"type": "Ready", "status": "True" if self.node_ready else "False"},
                {"type": "Schedulable", "status": "True"}]}}]}
        if path == "/apis/argoproj.io/v1alpha1/namespaces/backup-system/workflows":
            return {"items": copy.deepcopy(self.workflows)}
        return copy.deepcopy(self._resource(path))

    def _resource(self, path):
        parts = path.strip("/").split("/")
        if "clusters" in parts:
            return self.clusters[(parts[parts.index("namespaces") + 1], parts[-1])]
        return self.deployments[(parts[parts.index("namespaces") + 1], parts[parts.index("deployments") + 1])]

    def patch(self, path, body):
        self.patches.append((path, copy.deepcopy(body)))
        if "/volumes/" in path:
            volume = self.volumes[path.rsplit("/", 1)[1]]
            if "dataLocality" in body.get("spec", {}) and volume["status"]["state"] != "detached":
                raise M.Refused("PATCH volume: 422 data locality cannot be converted when the volume is not detached")
            merge(volume, body)
            return {}
        if path.endswith("/scale"):
            self._resource(path[:-len("/scale")])["spec"]["replicas"] = body["spec"]["replicas"]
            return {}
        merge(self._resource(path), body)
        return {}

    # inspection
    def locality(self):
        return {v["status"]["kubernetesStatus"]["pvcName"]: v["spec"]["dataLocality"] for v in self.volumes.values()}

    def annotations(self, unit):
        resource = self._resource(M.workload_path(unit))
        return resource["metadata"].get("annotations", {})


class Clock:
    def __init__(self, world):
        self.world = world

    def now(self):
        return self.world.now

    def sleep(self, seconds):
        self.world.now += timedelta(seconds=seconds)
        self.world.step()


class Base(unittest.TestCase):
    def run_migration(self, world, dry_run=False):
        clock, lines = Clock(world), []
        run = M.Run(world, clock=clock.now, sleep=clock.sleep, out=lines.append)
        try:
            code = run.run(dry_run=dry_run)
        except M.Refused as error:
            run.log(f"REFUSED: {error}")
            code = 1
        return code, "\n".join(lines)

    def assert_nothing_stopped(self, world):
        for unit in M.UNITS:
            self.assertNotIn(M.MARK, world.annotations(unit), unit)
        self.assertEqual([p for p in world.patches if not p[0].endswith("/scale")
                          and "annotations" in json.dumps(p[1])], [])
        self.assertEqual({v["status"]["state"] for v in world.volumes.values()}, {"attached"})


class MigrationHappyPath(Base):
    def test_every_workload_is_converted_in_order_and_ends_started_and_healthy(self):
        world = World()
        code, log = self.run_migration(world)
        self.assertEqual(code, 0, log)
        self.assertEqual(set(world.locality().values()), {"best-effort"})
        self.assertEqual({v["spec"]["image"] for v in world.volumes.values()}, {NEW})
        self.assertEqual({v["status"]["currentImage"] for v in world.volumes.values()}, {NEW})
        self.assertEqual({v["status"]["state"] for v in world.volumes.values()}, {"attached"})
        for unit in M.UNITS:
            self.assertNotIn(M.MARK, world.annotations(unit))
            self.assertNotIn(M.HIBERNATION, world.annotations(unit))
        self.assertEqual(world.deployments[("paperless", "paperless-ngx")]["spec"]["replicas"], 2)
        order = [u for u in M.UNITS if f"{u}: DONE" in log]
        self.assertEqual(order, list(M.UNITS))

    def test_a_workload_is_stopped_before_its_volume_is_touched_and_started_after(self):
        world = World()
        self.run_migration(world)
        for unit in M.UNITS:
            events = []
            for path, body in world.patches:
                if path == M.workload_path(unit) and M.HIBERNATION in json.dumps(body):
                    events.append("stop" if body["metadata"]["annotations"].get(M.HIBERNATION) == "on" else "start")
                elif path.endswith("/scale") and f"/{unit.name}/" in path:
                    events.append("stop" if body["spec"]["replicas"] == 0 else "start")
                elif path.endswith(tuple(f"volumes/pvc-{c}" for c in unit.claims)):
                    events.append("convert")
            self.assertEqual(events, ["stop"] + ["convert"] * len(unit.claims) + ["start"], unit)

    def test_nothing_is_done_when_no_volume_is_strict_local(self):
        world = World()
        for volume in world.volumes.values():
            volume["spec"]["dataLocality"] = "best-effort"
        code, log = self.run_migration(world)
        self.assertEqual(code, 0)
        self.assertIn("nothing to migrate", log)
        self.assertEqual(world.patches, [])

    def test_a_second_run_after_success_changes_nothing(self):
        world = World()
        self.run_migration(world)
        world.patches.clear()
        code, log = self.run_migration(world)
        self.assertEqual((code, world.patches), (0, []))

    def test_only_the_workloads_that_still_have_strict_local_volumes_are_touched(self):
        world = World()
        for claim in ("screener-pg-1", "lakehouse-pg-1", "paperless-data-lh"):
            world.volumes[f"pvc-{claim}"]["spec"]["dataLocality"] = "best-effort"
        self.run_migration(world)
        touched = {p[0] for p in world.patches if "annotations" in json.dumps(p[1])}
        self.assertEqual(touched, {M.workload_path(u) for u in M.UNITS if u.namespace in ("immich", "keycloak")})

    def test_an_engine_that_does_not_upgrade_in_time_does_not_fail_the_migration(self):
        world = World()
        world.engine_upgrade_works = False
        code, log = self.run_migration(world)
        self.assertEqual(code, 0, log)
        self.assertIn("WARN", log)
        self.assertEqual(set(world.locality().values()), {"best-effort"})
        self.assertEqual({v["status"]["state"] for v in world.volumes.values()}, {"attached"})


class DryRun(Base):
    def test_a_dry_run_evaluates_the_guards_and_changes_nothing(self):
        world = World()
        code, log = self.run_migration(world, dry_run=True)
        self.assertEqual((code, world.patches), (0, []), log)
        self.assertEqual(set(world.locality().values()), {"strict-local"})
        for unit in M.UNITS:
            self.assertIn(f"{unit}: would stop", log)

    def test_a_dry_run_outside_the_window_still_shows_the_plan(self):
        world = World(now=NIGHT.replace(hour=12))
        code, log = self.run_migration(world, dry_run=True)
        self.assertEqual((code, world.patches), (0, []))
        self.assertIn("would stop", log)

    def test_a_dry_run_still_fails_when_a_guard_fails(self):
        world = World()
        world.drop_proof("keycloak")
        code, log = self.run_migration(world, dry_run=True)
        self.assertEqual(code, 1)
        self.assertIn("keycloak has no validated recovery point", log)


class Window(Base):
    def test_outside_the_window_nothing_is_stopped(self):
        for hour, minute in ((0, 59), (3, 0), (12, 0), (23, 30)):
            with self.subTest(hour=hour, minute=minute):
                world = World(now=NIGHT.replace(hour=hour, minute=minute))
                code, log = self.run_migration(world)
                self.assertEqual((code, world.patches), (0, []))
                self.assertIn("outside the 01:00-03:00 UTC window", log)

    def test_the_window_is_in_utc_whatever_zone_the_clock_reports(self):
        berlin = timezone(timedelta(hours=1))
        self.assertTrue(M.in_window(datetime(2026, 12, 22, 3, 0, tzinfo=berlin)))      # 02:00 UTC
        self.assertFalse(M.in_window(datetime(2026, 12, 22, 1, 59, tzinfo=berlin)))    # 00:59 UTC
        self.assertTrue(M.in_window(datetime(2026, 12, 22, 2, 0, tzinfo=berlin)))      # 01:00 UTC is the start
        self.assertFalse(M.in_window(datetime(2026, 12, 22, 4, 0, tzinfo=berlin)))     # 03:00 UTC is the end

    def test_boundaries(self):
        at = lambda h, m: NIGHT.replace(hour=h, minute=m)
        self.assertFalse(M.in_window(at(0, 59)))
        self.assertTrue(M.in_window(at(1, 0)))
        self.assertTrue(M.in_window(at(2, 59)))
        self.assertFalse(M.in_window(at(3, 0)))
        self.assertTrue(M.may_start(at(2, 35)))
        self.assertFalse(M.may_start(at(2, 36)))
        self.assertFalse(M.may_start(at(3, 0)))

    def test_a_workload_is_not_begun_when_the_window_is_closing(self):
        # The first workload may begin at 02:35:50 (the last minute that leaves time to finish it);
        # it takes about half a minute, so the second one is refused.
        world = World(now=NIGHT.replace(hour=2, minute=35, second=50))
        clock = Clock(world)
        lines = []
        run = M.Run(world, clock=clock.now, sleep=clock.sleep, out=lines.append)
        code = run.run()
        log = "\n".join(lines)
        self.assertEqual(code, 0, log)
        self.assertIn("too late in the window", log)
        done = [u for u in M.UNITS if f"{u}: DONE" in log]
        self.assertEqual(done, [M.UNITS[0]])
        self.assertEqual(world.locality()["lakehouse-pg-1"], "strict-local")
        self.assertNotIn(M.MARK, world.annotations(M.UNITS[1]))


class RecoveryProof(Base):
    def test_a_workload_with_no_validated_point_is_refused_and_nothing_is_stopped(self):
        world = World()
        world.drop_proof("lakehouse")
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("lakehouse has no validated recovery point", log)
        self.assertEqual(world.locality()["lakehouse-pg-1"], "strict-local")
        self.assertNotIn(M.MARK, world.annotations(M.UNITS[1]))

    def test_a_stale_validated_point_is_refused(self):
        world = World()
        world.drop_proof("immich")
        world.add_proof("immich", point_age=timedelta(hours=5))
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("older than 4h", log)

    def test_a_point_without_a_verified_copy_in_aws_is_refused(self):
        world = World()
        world.drop_proof("keycloak", "promote")
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("verified copy in AWS", log)

    def test_a_copy_in_aws_that_is_too_old_is_refused(self):
        world = World()
        world.drop_proof("keycloak")
        world.add_proof("keycloak", promotion_age=timedelta(hours=30))
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("under 26h", log)

    def test_a_promotion_that_predates_the_point_does_not_count_for_it(self):
        now = NIGHT
        point = {"spec": {"workflowTemplateRef": {"name": "recovery-point"},
                          "arguments": {"parameters": [{"name": "application", "value": "a"}]}},
                 "status": {"phase": "Succeeded", "finishedAt": "2026-12-22T01:30:00Z"}}
        early = {"spec": {"workflowTemplateRef": {"name": "promote"},
                          "arguments": {"parameters": [{"name": "application", "value": "a"}]}},
                 "status": {"phase": "Succeeded", "startedAt": "2026-12-22T01:00:00Z"}}
        self.assertFalse(M.recovery_proof("a", [point, early], now)[0])
        early["status"]["startedAt"] = "2026-12-22T01:45:00Z"
        self.assertTrue(M.recovery_proof("a", [point, early], now)[0])

    def test_failed_and_other_applications_workflows_do_not_count(self):
        world = World()
        for workflow in world.workflows:
            workflow["status"]["phase"] = "Failed"
        self.assertFalse(M.recovery_proof("immich", world.workflows, world.now)[0])
        world = World()
        self.assertFalse(M.recovery_proof("not-an-application", world.workflows, world.now)[0])

    def test_the_proof_of_one_workload_does_not_cover_another(self):
        world = World()
        world.drop_proof("paperless")
        world.add_proof("immich")
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("paperless has no validated recovery point", log)
        # The two workloads before it were already done, the ones after are untouched.
        self.assertEqual(world.locality()["paperless-data-lh"], "strict-local")
        self.assertEqual(world.locality()["immich-pg-1"], "strict-local")


class Preconditions(Base):
    def test_a_degraded_database_stops_the_whole_run_before_anything_is_stopped(self):
        world = World()
        world.clusters[("immich", "immich-pg")]["status"]["phase"] = "Cluster in unhealthy state"
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("immich/immich-pg is not healthy", log)
        self.assertEqual(world.patches, [])

    def test_a_cluster_with_a_missing_replica_is_not_healthy(self):
        world = World()
        world.clusters[("keycloak", "keycloak-pg")]["status"]["readyInstances"] = 0
        self.assertEqual(self.run_migration(world)[0], 1)
        self.assertEqual(world.patches, [])

    def test_a_longhorn_node_that_is_not_ready_stops_the_run(self):
        world = World()
        world.node_ready = False
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("not ready", log)
        self.assertEqual(world.patches, [])

    def test_a_workload_whose_volume_cannot_be_found_is_refused_rather_than_skipped(self):
        world = World()
        del world.volumes["pvc-immich-pg-1-wal"]
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("immich-pg-1-wal", log)
        self.assertEqual(world.patches, [])

    def test_a_database_hibernated_by_someone_else_is_left_alone(self):
        world = World()
        world.clusters[("screener" if False else "real-estate-screener", "screener-pg")]["metadata"]["annotations"] = {M.HIBERNATION: "on"}
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("hibernated by someone else", log)
        self.assertEqual(world.annotations(M.UNITS[0]), {M.HIBERNATION: "on"})
        self.assertEqual(world.patches, [])

    def test_a_deployment_that_is_already_scaled_to_zero_is_left_alone(self):
        world = World()
        world.deployments[("paperless", "paperless-ngx")]["spec"]["replicas"] = 0
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("already scaled to zero", log)
        self.assertEqual(world.deployments[("paperless", "paperless-ngx")]["spec"]["replicas"], 0)


class AlwaysStartedAgain(Base):
    def test_volumes_that_never_detach_leave_the_workload_started_and_the_volume_unchanged(self):
        world = World()
        world.stuck = True
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("timed out", log)
        first = M.UNITS[0]
        self.assertNotIn(M.MARK, world.annotations(first))
        self.assertNotIn(M.HIBERNATION, world.annotations(first))
        self.assertEqual(world.locality()["screener-pg-1"], "strict-local")
        # The run stops at the first failure: nothing after it was touched.
        self.assertFalse([p for p in world.patches if "lakehouse" in p[0] or "paperless" in p[0]])

    def test_a_workload_that_does_not_come_back_is_reported_and_later_ones_are_not_touched(self):
        world = World()
        world.start_fails = {"screener-pg"}
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("timed out", log)
        self.assertNotIn(M.MARK, world.annotations(M.UNITS[0]))
        self.assertEqual(world.locality()["lakehouse-pg-1"], "strict-local")

    def test_a_database_that_reports_unhealthy_after_start_fails_the_run_even_with_its_volumes_back(self):
        world = World()
        world.unhealthy_after_start = {"screener-pg"}
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("screener-pg to be healthy", log)
        self.assertEqual(world.locality()["lakehouse-pg-1"], "strict-local")

    def test_volumes_that_come_back_degraded_fail_the_run_even_when_the_database_reports_healthy(self):
        world = World()
        world.volumes_degraded = {"screener-pg"}
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("volumes to be attached and healthy", log)
        self.assertEqual(world.locality()["lakehouse-pg-1"], "strict-local")

    def test_a_workload_still_marked_by_an_earlier_run_is_not_taken_over(self):
        world = World()
        unit = M.UNITS[0]
        world.clusters[(unit.namespace, unit.name)]["metadata"]["annotations"] = {M.MARK: "2026-12-21T02:00:00Z"}
        clock = Clock(world)
        run = M.Run(world, clock=clock.now, sleep=clock.sleep, out=lambda line: None)
        with self.assertRaises(M.Refused):
            run.stop(unit)
        self.assertEqual(world.patches, [])

    def test_a_conversion_that_did_not_take_effect_fails_the_run(self):
        world = World()
        original = world.patch

        def ignore_volume_patches(path, body):
            return {} if "/volumes/" in path else original(path, body)
        world.patch = ignore_volume_patches
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertIn("volumes to be attached and healthy", log)
        self.assertNotIn(M.MARK, world.annotations(M.UNITS[0]))

    def test_a_rejected_conversion_still_starts_the_workload_again(self):
        world = World()
        original = world.patch

        def reject(path, body):
            if "/volumes/" in path:
                raise M.Refused("PATCH volume: 500 webhook unavailable")
            return original(path, body)
        world.patch = reject
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertNotIn(M.MARK, world.annotations(M.UNITS[0]))
        self.assertNotIn(M.HIBERNATION, world.annotations(M.UNITS[0]))

    def test_a_signal_while_waiting_starts_the_workload_again(self):
        world = World()
        world.stuck = True
        world.crash_on_step = SystemExit("terminated by signal 15")
        with self.assertRaises(SystemExit):
            self.run_migration(world)
        self.assertNotIn(M.MARK, world.annotations(M.UNITS[0]))
        self.assertNotIn(M.HIBERNATION, world.annotations(M.UNITS[0]))

    def test_a_deployment_gets_its_replicas_back_after_a_failure(self):
        world = World()
        for unit in M.UNITS:
            if unit.kind == "cnpg":
                for claim in unit.claims:
                    world.volumes[f"pvc-{claim}"]["spec"]["dataLocality"] = "best-effort"
        world.stuck = True
        code, log = self.run_migration(world)
        self.assertEqual(code, 1)
        self.assertEqual(world.deployments[("paperless", "paperless-ngx")]["spec"]["replicas"], 2)
        self.assertNotIn(M.MARK, world.annotations(M.UNITS[2]))

    def test_a_run_that_was_killed_hard_is_repaired_by_the_next_one_before_anything_else(self):
        world = World()
        unit = M.UNITS[3]    # immich
        world.clusters[(unit.namespace, unit.name)]["metadata"]["annotations"] = {
            M.MARK: "2026-12-21T02:00:00Z", M.HIBERNATION: "on"}
        for claim in unit.claims:
            world.volumes[f"pvc-{claim}"]["status"]["state"] = "detached"
        paperless = M.UNITS[2]
        world.deployments[("paperless", "paperless-ngx")]["spec"]["replicas"] = 0
        world.deployments[("paperless", "paperless-ngx")]["metadata"]["annotations"] = {M.MARK: "replicas=3"}
        world.now = NIGHT.replace(hour=12)    # outside the window: it repairs but does not migrate
        code, log = self.run_migration(world)
        self.assertEqual(code, 0, log)
        self.assertIn("was left stopped by an interrupted run", log)
        self.assertNotIn(M.HIBERNATION, world.annotations(unit))
        self.assertEqual(world.deployments[("paperless", "paperless-ngx")]["spec"]["replicas"], 3)
        self.assertNotIn(M.MARK, world.annotations(paperless))

    def test_a_dry_run_does_not_repair_anything(self):
        world = World()
        unit = M.UNITS[0]
        world.clusters[(unit.namespace, unit.name)]["metadata"]["annotations"] = {M.MARK: "x", M.HIBERNATION: "on"}
        self.run_migration(world, dry_run=True)
        self.assertIn(M.MARK, world.annotations(unit))


class WebhookRule(unittest.TestCase):
    def test_the_simulation_refuses_a_conversion_while_attached_as_longhorn_does(self):
        world = World()
        with self.assertRaises(M.Refused):
            world.patch(M.longhorn("volumes/pvc-screener-pg-1"), {"spec": {"dataLocality": "best-effort"}})


class Decisions(unittest.TestCase):
    def test_cluster_health(self):
        healthy = {"spec": {"instances": 1}, "status": {"phase": "Cluster in healthy state", "readyInstances": 1}}
        self.assertTrue(M.cluster_healthy(healthy))
        for change in ({"phase": "Cluster in unhealthy state"}, {"readyInstances": 0}, {"phase": "Setting up primary"}):
            with self.subTest(change=change):
                self.assertFalse(M.cluster_healthy({**healthy, "status": {**healthy["status"], **change}}))
        self.assertFalse(M.cluster_healthy({}))

    def test_image_names_compare_without_the_registry_prefix(self):
        self.assertEqual(M.image_name("docker.io/longhornio/longhorn-engine:v1.13.1"),
                         M.image_name("longhornio/longhorn-engine:v1.13.1"))

    def test_volumes_are_matched_by_namespace_and_claim(self):
        world = World()
        other = copy.deepcopy(world.volumes["pvc-screener-pg-1"])
        other["status"]["kubernetesStatus"]["namespace"] = "elsewhere"
        found, missing = M.volumes_of(M.UNITS[0], [other])
        self.assertEqual((found, missing), ([], ["screener-pg-1"]))


class TheTableMatchesTheRepository(unittest.TestCase):
    """The units name real objects; a rename in the manifests must not silently orphan one."""

    def names(self, path, kind):
        import yaml
        docs = list(yaml.safe_load_all((ROOT / path).read_text(encoding="utf-8")))
        return {d["metadata"]["name"] for d in docs if d and d.get("kind") == kind}

    def test_database_clusters_and_the_deployment_exist_in_the_manifests(self):
        expected = {
            "screener-pg": "cluster/base/applications/real-estate-screener/deferred/postgres.yaml",
            "lakehouse-pg": "cluster/base/applications/lakehouse/deferred/postgres.yaml",
            "immich-pg": "cluster/base/infrastructure/16-immich/deferred/postgres-cluster.yaml",
            "keycloak-pg": "cluster/base/infrastructure/26-keycloak/deferred/postgres-cluster.yaml",
        }
        for unit in M.UNITS:
            if unit.kind == "cnpg":
                self.assertIn(unit.name, self.names(expected[unit.name], "Cluster"), unit)
        self.assertIn("paperless-data-lh", self.names("cluster/base/infrastructure/17-paperless-ngx/pvc.yaml",
                                                      "PersistentVolumeClaim"))

    def test_every_unit_names_an_application_the_recovery_policy_declares(self):
        policy = (ROOT / "cluster/base/infrastructure/37-backup-system")
        text = "\n".join(p.read_text(encoding="utf-8") for p in policy.rglob("*.yaml"))
        for unit in M.UNITS:
            self.assertIn(unit.application, text, unit)


if __name__ == "__main__":
    unittest.main()
