"""The learning loop must report whether a confirmed cause actually held up."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import recovery
from native_learning import report_verification
from recovery import RECURRENCE_WINDOW, flush_pending, register, verified_prior_causes


def observe(active, kind="screener", now=None, reporter=None):
    """One gate tick followed by one controller delivery pass."""
    recovery.observe(active, kind=kind, now=now)
    flush_pending(reporter or Reporter())

SCREENER = "screener-20261201T100000Z-aabbccdd"
INFRA = "infra-20261201T100000Z-11223344"
HOUR = 3600


def confirmed(incident_id):
    return {"incident_id": incident_id, "stage": "rca", "root_cause_confirmed": True,
            "hypotheses": [{"cause": "parser rejects blank cover", "evidence": "edition 2026-12 page 1"}]}


class Reporter:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, incident_id, result, success, score, note):
        if self.fail:
            raise OSError("CAO restarting")
        self.calls.append((incident_id, result, success, score))


class DeliveryTests(unittest.TestCase):
    def test_gate_observation_never_calls_cao(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(recovery, "STATE", Path(tmp)), \
                patch("recovery._default_reporter") as reporter:
            (Path(tmp) / f"{SCREENER}.json").write_text(json.dumps(
                {"incident_id": SCREENER, "signal_keys": ["k"], "status": "pending",
                 "healthy_observations": 1, "absent_since": 0, "unreported": []}))
            recovery.observe(set(), now=600)
            self.assertEqual(json.loads((Path(tmp) / f"{SCREENER}.json").read_text())["unreported"],
                             ["recovered"])
        reporter.assert_not_called()

    def test_controller_delivers_after_reconciling(self):
        import crew_controller
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(crew_controller, "QUEUE", Path(tmp)), \
                patch("crew_controller.flush_pending") as flushed:
            crew_controller.main()
        flushed.assert_called_once_with()


class RecoveryLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(recovery, "STATE", Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def register_screener(self, key="web-functionality"):
        with patch("recovery.validate_packet", return_value={"signal": {"key": key}}), \
                patch("recovery.validate_handoff", return_value=confirmed(SCREENER)):
            return register("packet", "handoff", SCREENER)

    def record(self, incident_id=SCREENER):
        return json.loads((Path(self.tmp.name) / f"{incident_id}.json").read_text())

    def test_unconfirmed_rca_is_not_tracked(self):
        handoff = dict(confirmed(SCREENER), root_cause_confirmed=False)
        with patch("recovery.validate_packet", return_value={"signal": {"key": "x"}}), \
                patch("recovery.validate_handoff", return_value=handoff):
            self.assertIsNone(register("packet", "handoff", SCREENER))

    def test_recovery_then_recurrence_is_reported_as_failure(self):
        self.register_screener()
        reporter = Reporter()
        observe(set(), now=1000, reporter=reporter)
        self.assertEqual(reporter.calls, [])
        observe(set(), now=1600, reporter=reporter)
        self.assertEqual(reporter.calls, [(SCREENER, "recovered", True, 60)])
        observe({"web-functionality"}, now=1600 + 2 * 86400, reporter=reporter)
        self.assertEqual(reporter.calls[-1], (SCREENER, "recurred", False, 0))
        self.assertEqual(self.record()["status"], "recurred")

    def test_absence_for_the_whole_window_is_reported_as_durable(self):
        self.register_screener()
        reporter = Reporter()
        observe(set(), now=1000, reporter=reporter)
        observe(set(), now=1600, reporter=reporter)
        observe(set(), now=1600 + RECURRENCE_WINDOW + 1, reporter=reporter)
        self.assertEqual([call[1] for call in reporter.calls], ["recovered", "durable"])
        # A terminal record is not reported again on later ticks.
        observe({"web-functionality"}, now=1600 + 2 * RECURRENCE_WINDOW, reporter=reporter)
        self.assertEqual(len(reporter.calls), 2)

    def test_symptom_return_before_recovery_resets_the_count(self):
        self.register_screener()
        reporter = Reporter()
        observe(set(), now=1000, reporter=reporter)
        observe({"web-functionality"}, now=1600, reporter=reporter)
        observe(set(), now=2200, reporter=reporter)
        self.assertEqual(reporter.calls, [])
        self.assertEqual(self.record()["status"], "pending")

    def test_unavailable_learning_api_keeps_the_report_for_later(self):
        self.register_screener()
        observe(set(), now=1000, reporter=Reporter(fail=True))
        observe(set(), now=1600, reporter=Reporter(fail=True))
        self.assertEqual(self.record()["unreported"], ["recovered"])
        reporter = Reporter()
        observe(set(), now=2200, reporter=reporter)
        self.assertEqual(reporter.calls, [(SCREENER, "recovered", True, 60)])
        self.assertEqual(self.record()["unreported"], [])

    def test_legacy_recovered_record_starts_its_window_without_a_report(self):
        path = Path(self.tmp.name) / f"{SCREENER}.json"
        path.write_text(json.dumps({"incident_id": SCREENER, "signal_key": "web-functionality",
                                    "healthy_observations": 2, "recovered": True}))
        reporter = Reporter()
        observe({"web-functionality"}, now=5000, reporter=reporter)
        self.assertEqual(reporter.calls, [])
        observe({"web-functionality"}, now=5600, reporter=reporter)
        self.assertEqual(reporter.calls, [(SCREENER, "recurred", False, 0)])

    def test_infrastructure_recovery_needs_an_hour_of_absence(self):
        packet = {"alert": {"alertname": "RecoveryPointStale", "application": "immich", "dataset": "library"},
                  "affected_alerts": [{"alert": {"alertname": "RecoveryPointStale",
                                                 "application": "immich", "dataset": "db"}}]}
        with patch("infra_context.validate_packet", return_value=packet), \
                patch("recovery.validate_handoff", return_value=confirmed(INFRA)):
            register("packet", "handoff", INFRA)
        self.assertEqual(self.record(INFRA)["signal_keys"], ["RecoveryPointStale:immich:db"])
        reporter = Reporter()
        observe(set(), kind="infra", now=1000, reporter=reporter)
        observe(set(), kind="infra", now=1600, reporter=reporter)
        self.assertEqual(reporter.calls, [])
        observe(set(), kind="infra", now=1000 + HOUR, reporter=reporter)
        self.assertEqual(reporter.calls, [(INFRA, "recovered", True, 60)])
        # The screener gate never advances infrastructure records.
        observe(set(), kind="screener", now=1000 + RECURRENCE_WINDOW * 2, reporter=reporter)
        self.assertEqual(self.record(INFRA)["status"], "recovered")

    def test_prior_cause_carries_its_verification(self):
        self.register_screener()
        observe(set(), now=1000, reporter=Reporter())
        observe(set(), now=1600, reporter=Reporter())
        observe({"web-functionality"}, now=2200, reporter=Reporter())
        with patch("recovery.validate_handoff", return_value=confirmed(SCREENER)):
            causes = verified_prior_causes("web-functionality")
        self.assertEqual(causes[0]["verification"], "recurred")
        self.assertEqual(verified_prior_causes("web-functionality", kind="infra"), [])


class VerificationMetricTests(unittest.TestCase):
    def test_counts_by_crew_and_status_without_incident_ids(self):
        import metrics
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / f"{SCREENER}.json").write_text(json.dumps({"status": "recurred", "recovered": True}))
            (root / f"{INFRA}.json").write_text(json.dumps({"recovered": True}))
            (root / "stray.json").write_text("{}")
            with patch.object(metrics, "RECOVERY", root), \
                    patch.object(metrics, "QUEUE", root / "absent"):
                text = metrics.snapshot()
        self.assertIn('cao_sre_rca_verifications{crew="screener",status="recurred"} 1', text)
        self.assertIn('cao_sre_rca_verifications{crew="infra",status="recovered"} 1', text)
        self.assertIn('cao_sre_rca_verifications{crew="infra",status="durable"} 0', text)
        self.assertNotIn("aabbccdd", text)


class VerificationOutcomeTests(unittest.TestCase):
    def test_verification_is_posted_once_against_the_incident_session(self):
        with patch("native_learning.urllib.request.urlopen", side_effect=[
            io.BytesIO(b'{"outcomes":[]}'), io.BytesIO(b'{"id":2}'),
        ]) as opened:
            report_verification(INFRA, "recurred", False, 0, "fixed note")
        posted = json.loads(opened.call_args_list[1].args[0].data)
        self.assertEqual(posted, {"success": False, "score": 0, "workflow_name": "infra_crew",
                                  "agent_profile": "infra-rca-codex", "friction_notes": "fixed note",
                                  "session_name": INFRA, "task_label": f"{INFRA}: recurred"})
        with patch("native_learning.urllib.request.urlopen", return_value=io.BytesIO(
            json.dumps({"outcomes": [{"task_label": f"{INFRA}: recurred"}]}).encode()
        )) as opened:
            report_verification(INFRA, "recurred", False, 0, "fixed note")
        self.assertEqual(opened.call_count, 1)


if __name__ == "__main__":
    unittest.main()
