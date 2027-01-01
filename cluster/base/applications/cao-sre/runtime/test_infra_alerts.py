"""Offline contracts for bounded infrastructure alert routing."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from alert_webhook import ALLOWED, active_alerts, apply_notification
from crew_controller import packet_validator
from gate import decision
from infra_context import collect, failing_containers, queries_for, validate_packet


class InfraAlertTests(unittest.TestCase):
    def test_recovery_identity_and_resolve_are_per_dataset(self):
        def notice(dataset, status="firing"):
            return {"alerts": [{"status": status, "fingerprint": dataset,
                                "labels": {"alertname": "RecoveryPointStale",
                                           "application": "immich", "dataset": dataset}}]}
        state = apply_notification({}, notice("postgres"), 100)
        state = apply_notification(state, notice("photos"), 101)
        self.assertEqual(len(state), 2)
        self.assertEqual(len(active_alerts(state, 102)), 2)
        state = apply_notification(state, notice("postgres", "resolved"), 103)
        self.assertEqual(len(state), 1)
        self.assertEqual(next(iter(state.values()))["dataset"], "photos")

    def test_recovery_without_scope_is_not_enqueued(self):
        alert = {"status": "firing", "fingerprint": "one",
                 "labels": {"alertname": "RecoveryOffsiteStale"}}
        self.assertEqual(apply_notification({}, {"alerts": [alert]}, 100), {})

    def test_unrelated_alert_is_ignored(self):
        alert = {"status": "firing", "fingerprint": "one",
                 "labels": {"alertname": "FalcoCriticalEvent"}}
        self.assertEqual(apply_notification({}, {"alerts": [alert]}, 100), {})

    def test_gold_staleness_captures_only_the_publication_timestamps(self):
        notice = {"alerts": [{"status": "firing", "fingerprint": "one",
                              "labels": {"alertname": "LakehouseGoldStale"},
                              "annotations": {"description": "must-not-copy"}}]}
        alert = next(iter(apply_notification({}, notice, 100).values()))
        with patch("infra_context.metric_query", side_effect=[{"gold_published_at_alert": 10},
                                                              {"gold_published_now": 200}, {"daemon_oom_at": 95}]) as query:
            packet = collect(alert)
        self.assertEqual(packet["daemon_oom_at"], 95)
        self.assertEqual(packet["namespace"], "lakehouse")
        self.assertEqual(packet["gold_publication"], {"threshold_hours": 26,
                         "last_published_at_alert": 10, "last_published_now": 200})
        self.assertEqual(query.call_args_list[0].args[1], 100)
        self.assertNotIn("must-not-copy", json.dumps(packet))

    def test_repeated_paperless_alert_has_one_bounded_packet(self):
        notice = {"alerts": [{"status": "firing", "fingerprint": "one",
                              "labels": {"alertname": "PaperlessUnavailable"}}]}
        state = apply_notification(apply_notification({}, notice, 100), notice, 110)
        self.assertEqual(len(state), 1)
        with patch("infra_context.metric_query", return_value={"failed_probes": 12}), \
                patch("infra_context.rejected_hosts", return_value=15):
            packet = collect(next(iter(state.values())))
        self.assertEqual(packet["paperless_30m"], {"failed_probes": 12, "disallowed_host": 15})

    def test_one_incident_per_firing_episode(self):
        signal = [{"key": "LonghornDiskNotReady:disk-a",
                   "confirmed_alert": "LonghornDiskNotReady"}]
        selected, state = decision(signal, {}, 100)
        repeated, state = decision(signal, state, 200)
        self.assertIsNotNone(selected)
        self.assertIsNone(repeated)
        decision([], state, 300)
        decision([], state, 400)
        rearmed, _ = decision(signal, state, 500)
        self.assertIsNotNone(rearmed)

    def test_collector_uses_targeted_workflow_and_redacts_spec(self):
        alert = {"alertname": "RecoveryPointStale", "application": "immich",
                 "dataset": "postgres", "fingerprint": "one"}
        self.assertIn("recovery-point-immich", queries_for(alert)[0][0])
        def get(path, receipts, max_bytes):
            self.assertEqual(max_bytes, 4_000_000)
            receipts.append({"method": "GET", "target": path, "status": 200})
            return {"items": [{"metadata": {"name": "safe"},
                               "spec": {"secret": "must-not-copy"},
                               "status": {"phase": "Failed", "message": "must-not-copy"}}]}
        with patch("infra_context.kube_get", side_effect=get):
            packet = collect(alert, archive={})
        self.assertNotIn("must-not-copy", json.dumps(packet))
        self.assertEqual(packet["resources"]["workflows"][0]["status"]["phase"], "Failed")
        packet["incident_id"] = "infra-20261114T200000Z-12345678"
        with patch("infra_context.Path") as path_type:
            path_type.return_value.read_text.return_value = json.dumps(packet)
            self.assertEqual(validate_packet("packet.json", packet["incident_id"]), packet)
        self.assertIs(packet_validator(packet["incident_id"]), validate_packet)


class ApplicationAlertTests(unittest.TestCase):
    def notice(self, application="value-screener", dataset="value-screener-web", name="ApplicationBroken"):
        return {"alerts": [{"status": "firing", "fingerprint": dataset,
                            "labels": {"alertname": name, "application": application,
                                       "dataset": dataset}}]}

    def test_unknown_application_is_dropped_at_the_webhook(self):
        self.assertEqual(apply_notification({}, self.notice(application="paperless"), 100), {})
        self.assertEqual(len(apply_notification({}, self.notice(), 100)), 1)

    def test_packet_has_code_locations_and_no_message_text(self):
        log = ('Traceback (most recent call last):\n'
               '  File "/app/src/valuescreener/load.py", line 41, in fetch\n'
               '    call()\n'
               'valuescreener.errors.SourceError: token for person@example.org refused\n'
               '2027-01-01 ERROR load failed for person@example.org\n')
        pods = {"items": [{"metadata": {"name": "value-screener-web-1", "creationTimestamp": "2027-01-01T00:00:00Z"},
                           "status": {"phase": "Running", "containerStatuses": [{
                               "name": "web", "restartCount": 2, "ready": True,
                               "lastState": {"terminated": {"reason": "Error", "exitCode": 1,
                                                            "message": "person@example.org"}}}]}}]}
        paths = []

        def get(path, raw=False, receipts=None, max_bytes=0):
            paths.append(path)
            receipts.append({"method": "GET", "target": path, "status": 200})
            if raw:
                return log
            return pods if "/pods?" in path else {"items": []}

        alert = next(iter(apply_notification({}, self.notice(), 100).values()))
        with patch("infra_context.kube_get", side_effect=get):
            packet = collect(alert)
        self.assertEqual(packet["namespace"], "value-screener")
        evidence = packet["error_summary"][0]
        self.assertEqual(evidence["traceback_frames"], ["/app/src/valuescreener/load.py:41 in fetch"])
        self.assertEqual(evidence["exception_types"], {"valuescreener.errors.SourceError": 1})
        self.assertEqual(evidence["error_level_lines"], 1)
        self.assertIn("previous=true", paths[-1])
        self.assertNotIn("person@example.org", json.dumps(packet))

    def test_healthy_pods_are_not_read(self):
        healthy = [{"name": "web", "status": {"phase": "Running", "containers": [
            {"name": "web", "restarts": 0, "now": {"state": "running", "reason": None}}]}}]
        self.assertEqual(failing_containers(healthy), [])

    def test_one_application_is_one_incident(self):
        from infra_gate import episode
        packet = {"alert": {"alertname": "ApplicationBroken", "application": "value-screener"},
                  "recovery_failure": None}
        first, second = episode(packet, "a", 7300), episode(packet, "b", 7900)
        self.assertEqual(first, second)
        self.assertEqual(first, ("app:value-screener:7200", 7200))

    def test_every_alert_routed_to_cao_is_accepted_by_the_webhook(self):
        rules = Path(__file__).resolve().parents[3] / "infrastructure/04-grafana/alerting"
        routed = set()
        for path in rules.glob("rules-*.yaml"):
            title = None
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("title:"):
                    title = line.split(":", 1)[1].strip()
                elif line.strip() == "receiver: Telegram + CAO":
                    routed.add(title)
        self.assertTrue({"ApplicationBroken", "ValueScreenerRunMissing"} <= routed)
        self.assertEqual(routed - ALLOWED, set())


class InfraVerificationTests(unittest.TestCase):
    def test_unreadable_alert_store_is_not_an_empty_one(self):
        import tempfile
        from pathlib import Path as P
        import alert_webhook
        with tempfile.TemporaryDirectory() as tmp:
            store = P(tmp) / "alerts.json"
            with patch.object(alert_webhook, "STATE", store):
                self.assertEqual(alert_webhook.read_state(strict=True), {})
                store.write_text("{not json")
                self.assertEqual(alert_webhook.read_state(), {})
                with self.assertRaises(ValueError):
                    alert_webhook.read_state(strict=True)

    def test_active_keys_ignore_episode_and_screener_alerts(self):
        from infra_gate import active_signal_keys
        firing = {
            "RecoveryPointStale:a": {"alertname": "RecoveryPointStale", "application": "immich",
                                     "dataset": "db", "fingerprint": "a", "starts_at": 1},
            "RecoveryPointStale:b": {"alertname": "RecoveryPointStale", "application": "immich",
                                     "dataset": "db", "fingerprint": "b", "starts_at": 2},
            "RealEstateScreenerUnavailable": {"alertname": "RealEstateScreenerUnavailable"},
        }
        self.assertEqual(active_signal_keys(firing), {"RecoveryPointStale:immich:db"})

    def test_blind_gate_does_not_advance_recovery(self):
        import tempfile
        from pathlib import Path as P
        import infra_gate
        with tempfile.TemporaryDirectory() as tmp, \
                patch("infra_gate.read_state", side_effect=ValueError("corrupt")), \
                patch("infra_gate.observe") as observed, \
                patch("infra_gate.STATE", P(tmp) / "state.json"), \
                patch("infra_gate.STATUS", P(tmp) / "status.json"):
            infra_gate.main()
            self.assertIn("last_success", json.loads((P(tmp) / "status.json").read_text()))
        observed.assert_not_called()

    def test_readable_gate_observes_firing_alerts(self):
        import tempfile
        from pathlib import Path as P
        import infra_gate
        alert = {"alertname": "LonghornDiskNotReady", "application": "", "dataset": "",
                 "fingerprint": "f", "updated_at": 1000}
        with tempfile.TemporaryDirectory() as tmp, \
                patch("infra_gate.read_state", return_value={"LonghornDiskNotReady:f": alert}), \
                patch("infra_gate.time.time", return_value=1000), \
                patch("infra_gate.build_signals", return_value=[]), \
                patch("infra_gate.observe") as observed, \
                patch("infra_gate.STATE", P(tmp) / "state.json"), \
                patch("infra_gate.STATUS", P(tmp) / "status.json"):
            infra_gate.main()
        observed.assert_called_once_with({"LonghornDiskNotReady::"}, kind="infra", now=1000)

    def test_prior_causes_merge_all_affected_targets(self):
        from infra_gate import prior_causes
        packet = {"alert": {"alertname": "RecoveryPointStale", "application": "immich", "dataset": "db"},
                  "affected_alerts": [{"alert": {"alertname": "RecoveryPointStale", "application": "immich",
                                                 "dataset": d}} for d in ("db", "library")]}
        found = {"RecoveryPointStale:immich:db": [{"incident_id": "infra-20261101T000000Z-00000001"}],
                 "RecoveryPointStale:immich:library": [{"incident_id": "infra-20261101T000000Z-00000001"},
                                                       {"incident_id": "infra-20261102T000000Z-00000002"}]}
        with patch("infra_gate.verified_prior_causes", side_effect=lambda key, kind: found[key]):
            causes = prior_causes(packet)
        self.assertEqual([c["incident_id"] for c in causes],
                         ["infra-20261102T000000Z-00000002", "infra-20261101T000000Z-00000001"])


if __name__ == "__main__":
    unittest.main()
