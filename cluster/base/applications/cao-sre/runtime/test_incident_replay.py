"""Replay duplicate inputs through the evidence, crew, and PR gates offline."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import crew_controller
import crew_handoff
import gate
import infra_gate
import pr_queue
from alert_webhook import apply_notification
from recovery_evidence import epoch, workflow_status
from screener_context import detect_signals, rental_pdf_evidence

FIRED = "2026-11-30T03:20:00Z"
OBSERVED = epoch(FIRED)
PDF = {
    "event": "rental_pdf_assertion_failed", "source_key": "lkes", "year": 2026,
    "status": "failed", "pdf_sha256": "a" * 64, "parser_version": "lkes-cover-v1",
    "failed_assertion": "cover_title_and_validity", "cover_text_empty": True,
    "cover_has_title": False, "cover_has_validity": False,
    "later_validity_page": 5, "later_validity_year": 2026,
    "source": "not trusted", "raw": "private text must never leave the importer",
}


def notice(application, fingerprint, value=26.3):
    return {"alerts": [{"fingerprint": fingerprint, "status": "firing", "startsAt": FIRED,
                        "values": {"A": value, "B": 1},
                        "labels": {"alertname": "RecoveryPointStale",
                                   "application": application, "dataset": "db"}}]}


def workflow(application, failure=""):
    name = f"recovery-point-{application}-{epoch('2026-11-30T01:00:00Z')}"
    return {"metadata": {"name": name, "creationTimestamp": "2026-11-30T01:00:00Z"},
            "status": {"startedAt": "2026-11-30T01:00:00Z", "phase": "Failed",
                       "nodes": {"pod": {"id": f"{name}-123", "type": "Pod", "phase": "Error",
                                         "name": f"{name}.protect(1:adapter:cnpg,dataset:db,namespace:test)[0]",
                                         "templateName": "recover-scratch-cluster",
                                         "message": failure, "finishedAt": "2026-11-30T01:02:30Z"}}}}


def write_artifacts(root, incident, stage, candidate=False, cause="Fixture diagnosis"):
    handoff, report = crew_handoff.paths(incident, stage, root)
    handoff.parent.mkdir(parents=True, exist_ok=True)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(cause, encoding="utf-8")
    canonical = f"/home/cao/reports/{report.name}" if candidate else str(report)
    handoff.write_text(json.dumps({
        "schema_version": 1, "incident_id": incident, "stage": stage, "status": "active" if candidate else "investigated",
        "summary": cause, "report_path": canonical, "recommended_checks": [],
        "hypotheses": [{"cause": cause, "evidence": ["fixture"], "confidence": 0.96}],
        "root_cause_confirmed": True, "scope": "application" if incident.startswith("screener") else "cluster",
        "pr_candidate": candidate, "proposed_change": "Check the bounded later validity page with synthetic coverage.",
    }), encoding="utf-8")


class IncidentReplayTests(unittest.TestCase):
    def test_backup_age_and_shared_kyverno_failure_create_one_investigation(self):
        state = apply_notification({}, notice("immich", "one"), OBSERVED)
        state = apply_notification(state, notice("paperless", "two"), OBSERVED)
        state = apply_notification(state, notice("immich", "one", 32.3), OBSERVED + 21600)

        def kube_get(path, receipts, **_kwargs):
            app = "immich" if "immich" in path else "paperless"
            receipts.append({"method": "GET", "target": path, "status": 200})
            return {"items": [workflow(app, "failed calling webhook kyverno: no route to host "
                                            "private token=discard-me")]}

        def metrics(_expression, _at, _receipts, observation):
            return ({"age_hours": 26.3} if observation == "age_hours" else
                    {"etcd_wal_fsync_p99_seconds": 1.07,
                     "etcd_backend_commit_p99_seconds": 2.04,
                     "kyverno_admission_restarts": 6})

        with patch("infra_gate.archive_data", return_value={}), patch(
            "infra_context.kube_get", side_effect=kube_get
        ), patch("recovery_evidence.metric_query", side_effect=metrics):
            signals = infra_gate.build_signals(state, OBSERVED + 21600)
            self.assertEqual(len(signals), 1)
            packet = infra_gate.investigation_packet(signals[0])
            self.assertEqual(len(packet["affected_alerts"]), 2)
            for entry in packet["affected_alerts"]:
                self.assertEqual(entry["value"]["threshold_hours"], 26)
                self.assertEqual(entry["value"]["first_webhook_age_hours"], 26.3)
                self.assertEqual(entry["value"]["reconstructed_age_hours"], 26.3)
                self.assertEqual(entry["value"]["evaluated_at"], OBSERVED)
                self.assertEqual(entry["failed_step"]["reason"], "kyverno_admission_unreachable")
            self.assertEqual(packet["control_plane_timeline"]["samples"]["kyverno_admission_restarts"], 6)
            self.assertNotIn("discard-me", json.dumps(packet))
            first, state = gate.decision(signals, {}, OBSERVED)
            repeated, state = gate.decision(signals, state, OBSERVED + 21600)
            self.assertIsNone(repeated)
            later = apply_notification({}, notice("paperless", "two"), OBSERVED + 21601)
            after_clear = infra_gate.build_signals(later, OBSERVED + 21601)[0]
            self.assertEqual(infra_gate.incident_for(first), infra_gate.incident_for(after_clear))
            bindings = {}
            infra_gate.bind(first, bindings, OBSERVED)
            with patch("infra_context.kube_get", return_value={"items": []}):
                pruned = infra_gate.build_signals(later, OBSERVED + 21601, bindings)
            self.assertEqual(infra_gate.incident_for(first), infra_gate.incident_for(pruned[0]))

    def test_archived_cnpg_failure_and_etcd_timeout_are_distinct(self):
        item = workflow("real-estate-screener")
        name = item["metadata"]["name"]
        slot = f"real-estate-screener-{int(name.rsplit('-', 1)[1]) // 86400 % 8}"
        summary = {slot: f"{name} {name}-recover-scratch-cluster-123=cnpg_admission_unreachable"}
        failure = workflow_status(item, summary)[0]
        self.assertEqual(failure["reason"], "cnpg_admission_unreachable")
        self.assertEqual(failure["source"], "archived_pod_log")
        self.assertEqual(workflow_status(workflow("lakehouse", "etcdserver: request timed out"), {})[0]
                         ["reason"], "etcd_request_timeout")
        self.assertIsNone(workflow_status(item, {slot: summary[slot].replace(name, "different")})[0]["reason"])

    def test_esslingen_fingerprint_and_pr_queue_do_not_duplicate(self):
        evidence = rental_pdf_evidence([json.dumps(PDF)])
        self.assertEqual(evidence["confirmed_failure"], "blank_cover_validity_on_later_page")
        self.assertNotIn("private text", json.dumps(evidence))
        self.assertIsNone(rental_pdf_evidence([json.dumps(dict(PDF, later_validity_year=2024))])
                          ["confirmed_failure"])
        def signal(job):
            cron = "screener-rental-pdf-import"
            snapshot = {"deployments": [{"name": "screener-web", "available": 1}],
                        "cnpg": [{"name": "screener-pg", "ready_instances": 1}],
                        "cronjobs": [{"name": cron}],
                        "jobs": [{"name": job, "cronjob": cron, "failed": 1}],
                        "rental_pdf_failure": dict(evidence, job=job)}
            return detect_signals(snapshot)[0]
        incident = gate.incident_for(signal("first-job"), OBSERVED)
        self.assertEqual(incident, gate.incident_for(signal("a-month-later"), OBSERVED + 31 * 86400))
        infra = "infra-20261130T010000Z-00000000"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            queue, state = root / "queue", root / "pr-state"
            queue.mkdir()
            write_artifacts(root, incident, "rca", candidate=True, cause="Blank cover, validity on page five")
            write_artifacts(root, infra, "rca", cause="Kyverno admission unavailable during scheduled backup")
            for identifier in (incident, infra):
                (queue / f"{identifier}.json").write_text(json.dumps({
                    "incident_id": identifier, "state": "completed", "completed_at": OBSERVED,
                }), encoding="utf-8")
            with patch.multiple(pr_queue, QUEUE=queue, STATE=state,
                                HANDOFFS=root / "handoffs", REPORTS=root / "reports"):
                self.assertEqual([row[0] for row in pr_queue.candidates(OBSERVED)], [incident])
                response = [{"number": 123, "url": "https://github.com/bibAtWork/real-estate-screener/pull/123",
                             "headRefOid": "0" * 40}]
                with patch("builtins.print"):
                    pr_queue.record_pr(incident, "bibAtWork/real-estate-screener", json.dumps(response))
                self.assertEqual(list(pr_queue.candidates(OBSERVED + 900)), [])
                self.assertEqual(len(list(state.glob("*.json"))), 1)

    def test_only_one_repair_and_only_validated_artifacts_complete(self):
        incident = "screener-20261201T010000Z-00000000"
        validate_packet = Mock()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch("crew_handoff.ROOT", root):
                options = (incident, "triage", "fixture", validate_packet, 420, time.monotonic() + 60)
                steps = []
                def step(*_args, step_id, **_kwargs):
                    steps.append(step_id)
                    if step_id.endswith("repair"):
                        write_artifacts(root, incident, "triage")
                crew_handoff.run_stage(step, "triage", "Investigate.", *options)
                self.assertEqual(steps, ["triage", "triage-artifact-repair"])
                validate_packet.assert_called_once()
                record = {"incident_id": incident, "state": "running", "require_handoff_validation": True}
                crew_controller.complete(record, OBSERVED)
                self.assertEqual(record["reason"], "rca:missing_handoff")
                fail = Mock()
                rca = (incident, "rca", "fixture", validate_packet, 600, time.monotonic() + 60)
                for _ in range(2):
                    with self.assertRaisesRegex(crew_handoff.HandoffError, "missing_handoff"):
                        crew_handoff.run_stage(fail, "rca", "Investigate.", *rca)
                self.assertEqual(fail.call_count, 2)
                repair = fail.call_args.args[2]
                self.assertIn("missing_handoff", repair)
                self.assertIn(str(root / "handoffs" / f"{incident}-rca.json"), repair)
                self.assertIn("root_cause_confirmed", repair)
                self.assertIn("--validate-handoff", repair)
                self.assertNotIn("Investigate.", repair)
                self.assertEqual(crew_handoff.outcome(incident, "rca")["status"], "failed")

    def test_incomplete_rca_fields_cannot_complete_crew(self):
        incident = "infra-20261201T010000Z-00000000"
        with tempfile.TemporaryDirectory() as temporary, patch("crew_handoff.ROOT", Path(temporary)):
            write_artifacts(Path(temporary), incident, "triage")
            crew_handoff.record(incident, "triage", "validated")
            write_artifacts(Path(temporary), incident, "rca")
            handoff_path, _ = crew_handoff.paths(incident, "rca")
            document = json.loads(handoff_path.read_text(encoding="utf-8"))
            document["pr_candidate"] = None
            handoff_path.write_text(json.dumps(document), encoding="utf-8")
            record = {"incident_id": incident, "state": "running", "require_handoff_validation": True}
            crew_controller.complete(record, OBSERVED)
            self.assertEqual(record["reason"], "rca:invalid_rca_fields")

    def test_repair_gets_its_full_timeout_within_the_run_deadline(self):
        incident = "screener-20261201T010000Z-00000000"
        with tempfile.TemporaryDirectory() as temporary:
            step = Mock()
            with self.assertRaisesRegex(crew_handoff.HandoffError, "missing_handoff"):
                crew_handoff.run_stage(step, "triage", "Investigate.", incident, "triage", "fixture",
                                       Mock(), 420, time.monotonic() + 1200, Path(temporary))
            self.assertEqual(step.call_args_list[-1].kwargs["timeout"], 180)

    def test_expired_evidence_skips_repair(self):
        with tempfile.TemporaryDirectory() as temporary:
            step = Mock()
            with self.assertRaisesRegex(crew_handoff.HandoffError, "evidence_expired_before_repair"):
                crew_handoff.run_stage(
                    step, "rca", "Investigate.", "infra-20261201T010000Z-00000000",
                    "rca", "fixture", Mock(side_effect=ValueError("old")), 600,
                    time.monotonic() + 60, Path(temporary))
            step.assert_called_once()
