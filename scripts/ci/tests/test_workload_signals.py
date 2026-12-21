"""One definition of "broken", read by the alert and the merge worker, and one catalog of components."""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import yaml


ROOT = Path(__file__).resolve().parents[3]
MAINTAINER = ROOT / "cluster/base/applications/cluster-maintainer"
GRAFANA = ROOT / "cluster/base/infrastructure/04-grafana"
with patch.object(sys, "path", [str(MAINTAINER), str(Path(__file__).resolve().parents[1]), *sys.path]):
    import importlib.util
    import rollout_guard as guard
    spec = importlib.util.spec_from_file_location("cluster_maintainer_signals", MAINTAINER / "maintainer.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

MERGED = "c" * 40


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class DefinitionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = load(GRAFANA / "config/homelab-broken.yaml")["spec"]["groups"][0]["rules"]
        alerting = load(GRAFANA / "alerting/rules-workload-health.yaml")["alerting"]
        cls.alerts = {r["title"]: r for r in alerting["rules-workload-health.yaml"]["groups"][0]["rules"]}

    def test_every_sensor_records_the_same_series_with_a_signal_and_a_target(self):
        sensors = [r for r in self.rules if r["record"] != "homelab:sensors_up"]
        self.assertGreaterEqual(len(sensors), 6)
        for rule in sensors:
            with self.subTest(signal=rule.get("labels")):
                self.assertEqual(rule["record"], "homelab:broken")
                self.assertTrue(rule["labels"]["signal"])
                self.assertIn('group by (namespace, target)', rule["expr"])
        signals = [r["labels"]["signal"] for r in sensors]
        self.assertEqual(len(signals), len(set(signals)))

    def test_no_sensor_names_an_application(self):
        applications = {p.name.split("-", 1)[-1] for p in (ROOT / "cluster/base/infrastructure").iterdir()}
        for rule in self.rules:
            for name in ("keycloak", "immich", "paperless-ngx", "longhorn"):
                self.assertIn(name, applications)
                self.assertNotIn(name, rule["expr"])

    def test_a_condition_must_have_held_a_window_ago(self):
        # A series born a minute ago satisfies min_over_time(...[10m]) at once; without the
        # offset every rollout would be reported as broken.
        for rule in self.rules:
            signal = rule.get("labels", {}).get("signal")
            if signal in {"waiting", "not-ready", "pending", "function"}:
                with self.subTest(signal=signal):
                    self.assertRegex(rule["expr"], r"offset (5|10|15)m")

    def test_silence_is_not_health(self):
        self.assertIn("homelab:sensors_up", [r["record"] for r in self.rules])
        self.assertIn("absent(homelab:sensors_up)",
                      self.alerts["WorkloadSensorsSilent"]["data"][0]["model"]["expr"])

    def test_one_alert_reads_the_series_and_is_marked_for_investigation(self):
        alert = self.alerts["WorkloadBroken"]
        self.assertTrue(alert["data"][0]["model"]["expr"].startswith("homelab:broken"))
        self.assertEqual(alert["labels"]["investigate"], "true")

    def test_grafana_and_flux_actually_load_the_rules(self):
        self.assertIn("alerting/rules-workload-health.yaml", (GRAFANA / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertIn("valuesKey: rules-workload-health.yaml", (GRAFANA / "helmrelease.yaml").read_text(encoding="utf-8"))
        self.assertIn("homelab-broken.yaml", load(GRAFANA / "config/kustomization.yaml")["resources"])


class CatalogTest(unittest.TestCase):
    def test_every_component_is_declared(self):
        present = {p.name for base in ("infrastructure", "applications")
                   for p in (ROOT / "cluster/base" / base).iterdir() if p.is_dir()}
        self.assertEqual(sorted(present - set(guard.CATALOG["components"])), [])
        self.assertEqual(sorted(set(guard.CATALOG["components"]) - present), [])

    def test_entries_use_known_fields_and_values(self):
        allowed = {"window": {"any", "night"}, "revert": {"auto", "hold"}, "critical": {True, False}}
        rules = list(guard.CATALOG["components"].values()) + [guard.CATALOG["defaults"]] + [
            {k: v for k, v in rule.items() if k != "contains"} for rule in guard.CATALOG["files"]]
        for rule in rules:
            for key, value in rule.items():
                with self.subTest(rule=rule):
                    self.assertIn(value, allowed[key])

    def test_the_strictest_matching_entry_wins(self):
        self.assertEqual(guard.settings("cluster/base/infrastructure/16-immich/deferred/postgres-cluster.yaml"),
                         {"window": True, "hold": True})
        self.assertEqual(guard.settings("cluster/base/infrastructure/16-immich/helmrelease.yaml"),
                         {"window": False, "hold": True})
        self.assertEqual(guard.settings("cluster/base/infrastructure/06-cert-manager/helmrelease.yaml"),
                         {"window": False, "hold": False})

    def test_documentation_never_reaches_the_cluster(self):
        self.assertIsNone(guard.describe([{"filename": "docs/runbooks/x.md", "status": "modified", "patch": "-a\n+b"}]))


class BrokenReadingTest(unittest.TestCase):
    def query(self, up=True, broken=()):
        def answer(expression):
            if expression == "homelab:sensors_up":
                return [{"metric": {}}] if up else []
            return [{"metric": {"namespace": n, "target": t, "signal": s}} for n, t, s in broken]
        return answer

    def test_reading_names_namespace_target_and_signal(self):
        self.assertEqual(guard.broken(self.query(broken=[("demo", "web-1", "waiting")])), {"demo/web-1 waiting"})
        self.assertEqual(guard.broken(self.query()), set())

    def test_silent_or_unreachable_sensors_are_unknown_not_healthy(self):
        self.assertIsNone(guard.broken(self.query(up=False)))

        def refuse(expression):
            raise OSError("refused")
        self.assertIsNone(guard.broken(refuse))


class ReportModeTest(unittest.TestCase):
    def setUp(self):
        self.audit, self.github = Mock(), Mock()
        for target, name, value in ((worker, "owner_comment", Mock(return_value=False)),
                                    (worker, "hold_and_revert", Mock())):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def settle(self, mode, before, now):
        captured = {}

        def verify(revision, get, extra=None):
            captured["extra"] = extra
            return True, []
        pr = {"number": 7, "head": {"sha": "a" * 40}}
        with patch.object(worker, "SIGNALS", mode), patch.object(worker.rollout_guard, "verify", verify), \
                patch.object(worker.rollout_guard, "broken", return_value=now):
            verdict = worker.settle(self.github, pr, worker.rollout_guard.ClusterUpdate(False, True),
                                    MERGED, "b" * 40, self.audit, before)
        return verdict, captured["extra"], [call.args[3] for call in self.audit.record.call_args_list]

    def test_report_mode_records_new_breakage_and_changes_no_verdict(self):
        verdict, extra, decisions = self.settle("report", {"a/x waiting"}, {"a/x waiting", "b/y not-ready"})
        self.assertTrue(verdict)
        self.assertIsNone(extra)
        self.assertIn("signals (report): new after merge: b/y not-ready", decisions)

    def test_report_mode_says_so_when_nothing_is_new(self):
        _, _, decisions = self.settle("report", {"a/x waiting"}, {"a/x waiting"})
        self.assertIn("signals (report): nothing new after merge", decisions)

    def test_unreadable_sensors_are_reported_not_assumed_fine(self):
        _, _, decisions = self.settle("report", set(), None)
        self.assertIn("signals (report): new after merge: sensors unreadable", decisions)

    def test_enforce_mode_hands_new_breakage_to_the_verification(self):
        with patch.object(worker, "SIGNALS", "enforce"), \
                patch.object(worker.rollout_guard, "broken", return_value={"b/y not-ready"}):
            _, extra, _ = self.settle("enforce", set(), {"b/y not-ready"})
            with patch.object(worker.rollout_guard, "broken", return_value={"b/y not-ready"}):
                self.assertEqual(extra(), ["b/y not-ready"])

    def test_off_reads_nothing(self):
        _, extra, decisions = self.settle("off", None, None)
        self.assertIsNone(extra)
        self.assertEqual([d for d in decisions if d.startswith("signals")], [])


class VerificationTest(unittest.TestCase):
    def test_extra_findings_keep_a_rollout_from_verifying(self):
        clock = {"now": 0}
        with patch.object(guard, "health", return_value=([], False)), patch.object(guard, "applied", return_value=True):
            verdict, unhealthy = guard.verify(MERGED, Mock(), extra=lambda: ["demo/web waiting"],
                                              clock=lambda: clock["now"],
                                              sleep=lambda s: clock.update(now=clock["now"] + s))
        self.assertFalse(verdict)
        self.assertEqual(unhealthy, ["demo/web waiting"])


class MergeGateTest(unittest.TestCase):
    """Broken workloads before a merge: reported in report mode, blocking in enforce mode."""

    def reconcile(self, mode):
        pr = {"number": 7, "state": "open", "user": {"login": "renovate[bot]", "type": "Bot"},
              "base": {"ref": worker.BRANCH}, "labels": [{"name": "minor-update"}], "draft": False,
              "head": {"sha": "a" * 40, "ref": "renovate/x", "repo": {"full_name": worker.REPO}},
              "mergeable_state": "clean"}
        github, audit = Mock(), Mock()
        audit.entries = {}
        github.pages.return_value = [pr]
        github.request.side_effect = lambda path, *a, **k: (
            {"merged": True, "sha": MERGED} if path.endswith("/merge") else pr)
        update = guard.ClusterUpdate(False, True)
        with patch.object(worker, "SCOPE", "non-major"), patch.object(worker, "SIGNALS", mode), \
                patch.object(worker, "classify", return_value=("eligible", update)), \
                patch.object(worker, "branch_head", return_value="b" * 40), \
                patch.object(worker, "strict_branch_checks", return_value=True), \
                patch.object(worker.rollout_guard, "blockers", return_value=""), \
                patch.object(worker.rollout_guard, "broken", return_value={"demo/web waiting"}), \
                patch.object(worker, "owner_comment", return_value=False), \
                patch.object(worker, "settle", return_value=True), \
                patch.object(worker, "request_rebase"):
            worker.reconcile(github, audit, "merge")
        merged = any(c.args[0].endswith("/merge") for c in github.request.call_args_list)
        return merged, [c.args[3] for c in audit.record.call_args_list]

    def test_report_mode_merges_and_says_what_it_would_have_blocked(self):
        merged, decisions = self.reconcile("report")
        self.assertTrue(merged)
        self.assertIn("signals (report): would have blocked: demo/web waiting", decisions)

    def test_enforce_mode_does_not_merge(self):
        merged, decisions = self.reconcile("enforce")
        self.assertFalse(merged)
        self.assertIn("waiting: broken workloads: demo/web waiting", decisions)


class FunctionCheckTest(unittest.TestCase):
    """A check is a probe plus the two permissions that let the prober reach it."""

    @classmethod
    def setUpClass(cls):
        folder = ROOT / "cluster/base/infrastructure/38-function-checks"
        documents = [d for d in yaml.safe_load_all((folder / "checks.yaml").read_text(encoding="utf-8")) if d]
        cls.probes = [d for d in documents if d["kind"] == "VMProbe"]
        cls.ingress = {d["metadata"]["namespace"]: d["spec"] for d in documents if d["kind"] == "CiliumNetworkPolicy"}
        cls.egress = yaml.safe_load((folder / "egress.yaml").read_text(encoding="utf-8"))["spec"]["egress"]

    def test_every_probe_is_labelled_for_the_sensor(self):
        for probe in self.probes:
            labels = probe["spec"]["targets"]["staticConfig"]["labels"]
            with self.subTest(probe=probe["metadata"]["name"]):
                self.assertEqual(labels["homelab_check"], "true")
                self.assertTrue(labels["app"])
                self.assertIn(labels["target_namespace"], self.ingress)

    def test_the_prober_may_reach_exactly_what_the_checks_allow_in(self):
        reachable = {(rule["toEndpoints"][0]["matchLabels"]["io.kubernetes.pod.namespace"],
                      rule["toPorts"][0]["ports"][0]["port"]) for rule in self.egress[1:]}
        allowed = {(namespace, spec["ingress"][0]["toPorts"][0]["ports"][0]["port"])
                   for namespace, spec in self.ingress.items()}
        self.assertEqual(reachable, allowed)

    def test_the_prober_cannot_reach_object_storage(self):
        self.assertNotIn("seaweedfs", str(self.egress))

    def test_every_critical_application_has_a_function_check(self):
        checked = {probe["spec"]["targets"]["staticConfig"]["labels"]["target_namespace"] for probe in self.probes}
        applications = {"16-immich": "immich", "17-paperless-ngx": "paperless", "26-keycloak": "keycloak"}
        for component, namespace in applications.items():
            with self.subTest(component=component):
                self.assertTrue(guard.CATALOG["components"][component]["critical"])
                self.assertIn(namespace, checked)


class NetworkTest(unittest.TestCase):
    def test_the_worker_may_reach_the_metrics_store_and_is_let_in(self):
        worker_yaml = (MAINTAINER / "worker.yaml").read_text(encoding="utf-8")
        host = guard.METRICS.split("//")[1].split(":")[0].rstrip(".")
        self.assertIn(f"matchName: {host}", worker_yaml)
        self.assertIn("app.kubernetes.io/name: vmsingle", worker_yaml)
        ingress = (ROOT / "cluster/base/infrastructure/10-network-policies/allow-monitoring.yaml").read_text(encoding="utf-8")
        self.assertIn("app.kubernetes.io/name: renovate-cluster-maintainer", ingress)


if __name__ == "__main__":
    unittest.main()
