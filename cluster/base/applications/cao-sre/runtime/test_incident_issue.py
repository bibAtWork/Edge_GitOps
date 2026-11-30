import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import incident_issue as worker


REPO_ID = 123
PRIVATE = {"id": REPO_ID, "private": True, "visibility": "private",
           "has_issues": True, "full_name": "example/incidents"}
PACKET = {"schema_version": 1, "tool_receipts": [
    {"method": "GET", "target": "/api/v1/namespaces/internal.example/pods", "status": 200},
    {"method": "GET", "target": "/health/checks", "status": 503},
    {"method": "GET", "target": "/health/ingestion", "status": "someone@example.invalid"},
], "incident_id": "infra-20261130T031314Z-12345678", "summary": "someone@example.invalid at 192.0.2.7",
   "logs": ["private report contents"], "labels": {"name": "private workload"}}


class IncidentIssueTests(unittest.TestCase):
    def test_outbound_payload_has_only_the_case_and_fixed_check_results(self):
        case = worker.PILOT_CASE
        issue = worker.issue_payload(case, PACKET)
        self.assertEqual(issue, {
            "title": case,
            "body": (f"Case: {case}\n\nApproved check results\n\n"
                     "- Kubernetes status collection: passed\n"
                     "- Service health: failed\n"
                     "- Ingestion health: unknown\n"),
            "labels": [worker.LABEL],
        })
        for unsafe_case in (PACKET["incident_id"], "someone@example.invalid", "SRE-192.0.2.7"):
            with self.assertRaises(ValueError):
                worker.issue_payload(unsafe_case, PACKET)

    def test_public_or_changed_repository_is_rejected_before_posts(self):
        payload = worker.issue_payload(worker.PILOT_CASE, PACKET)
        for changes in ({"private": False}, {"visibility": "public"}, {"id": 41}, {"has_issues": False}):
            with self.subTest(changes=changes), patch.object(worker, "github", return_value=PRIVATE | changes) as gh:
                with self.assertRaisesRegex(ValueError, "private issue repository"):
                    worker.publish(REPO_ID, payload)
                gh.assert_called_once_with(f"/repositories/{REPO_ID}")

    def test_network_timeout_and_stale_issue_listing_do_not_create_duplicates(self):
        payload = worker.issue_payload(worker.PILOT_CASE, PACKET)
        post_count = 0
        visible = False
        issue = {"number": 7, "title": payload["title"], "body": payload["body"], "labels": [{"name": worker.LABEL}]}

        def gh(*args, payload=None):
            nonlocal post_count
            if args[0].startswith("/repositories/"):
                return PRIVATE
            if args[0] == "--paginate":
                return [[issue]] if visible else [[]]
            if payload is not None:
                post_count += 1
                raise RuntimeError("Simulated timeout after creation")
            return issue

        with tempfile.TemporaryDirectory() as directory, patch.object(worker, "github", side_effect=gh):
            marker = Path(directory) / "issue.json"
            with self.assertRaisesRegex(RuntimeError, "Simulated timeout"):
                worker.publish(REPO_ID, payload, marker)
            self.assertTrue(json.loads(marker.read_text())["pending"])
            with self.assertRaisesRegex(RuntimeError, "creation is unconfirmed"):
                worker.publish(REPO_ID, payload, marker)
            visible = True
            self.assertEqual(worker.publish(REPO_ID, payload, marker), (7, "example/incidents"))
            self.assertEqual(worker.publish(REPO_ID, payload, marker), (7, "example/incidents"))
        self.assertEqual(1, post_count)

    def test_queue_does_not_export_old_failed_or_unmatched_cases(self):
        incident = PACKET["incident_id"]
        record = {"incident_id": incident, "state": "completed", "completed_at": 200}
        with tempfile.TemporaryDirectory() as directory, patch.object(worker, "publish") as publish:
            root = Path(directory)
            for name in ("queue", "packets", "state"):
                (root / name).mkdir()
            queue, packets, state = (root / name for name in ("queue", "packets", "state"))
            (queue / f"{incident}.json").write_text(json.dumps(record))
            (packets / f"{incident}.json").write_text(json.dumps(PACKET))
            worker.run_queue(REPO_ID, 201, b"synthetic-key", queue, packets, state)
            publish.assert_not_called()
            (queue / f"{incident}.json").write_text(json.dumps(record | {"state": "failed"}))
            worker.run_queue(REPO_ID, 200, b"synthetic-key", queue, packets, state)
            publish.assert_not_called()
            (queue / f"{incident}.json").write_text(json.dumps(record))
            worker.run_queue(REPO_ID, 200, b"synthetic-key", queue, packets, state)
            payload = publish.call_args.args[1]
            self.assertRegex(payload["title"], worker.CASE)
            self.assertNotIn(incident, json.dumps(payload))
