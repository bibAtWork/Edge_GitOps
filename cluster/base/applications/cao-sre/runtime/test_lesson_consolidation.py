"""The weekly consolidation runs only after new approvals and only proposes."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import consolidation
import crew_controller
import lessons

STAMP = "2026-12-29T10:00:00Z"
RCA = "agent/infra-rca-codex/"
WEEK = consolidation.INTERVAL
NOW = 100 * WEEK


def found(**texts):
    return {RCA + key: [(STAMP, text)] for key, text in texts.items()}


def mark(key, text):
    return lessons.fingerprint(RCA + key, text)


def decided(approved=(), denied=(), replaced=()):
    return {"approved": {m: "x" for m in approved}, "denied": {m: "x" for m in denied},
            "replaced": {m: {} for m in replaced}}


TWO = found(one="First.", two="Second.")
APPROVED = decided(approved=[mark("one", "First.")])


class ConsolidationTests(unittest.TestCase):
    def test_it_is_due_once_a_lesson_was_approved_and_a_week_has_passed(self):
        self.assertTrue(consolidation.due({}, TWO, APPROVED, NOW))
        self.assertFalse(consolidation.due({"ranAt": NOW - WEEK + 60}, TWO, APPROVED, NOW))
        self.assertTrue(consolidation.due({"ranAt": NOW - WEEK}, TWO, APPROVED, NOW))
        self.assertFalse(consolidation.due({"retryAfter": NOW + 1}, TWO, APPROVED, NOW))

    def test_it_is_not_due_without_something_new_to_merge(self):
        self.assertFalse(consolidation.due({}, TWO, decided(), NOW))
        self.assertFalse(consolidation.due({}, found(one="First."), APPROVED, NOW))
        self.assertFalse(consolidation.due({"seen": [mark("one", "First.")]}, TWO, APPROVED, NOW))

    def test_an_approved_general_rule_does_not_start_another_round(self):
        rule = "Both. Replaces: one."
        lessons_now = found(rule=rule, two="Second.")
        self.assertFalse(consolidation.due({}, lessons_now, decided(approved=[mark("rule", rule)]), NOW))

    def test_the_prompt_names_keys_and_leaves_out_what_was_rejected_or_retired(self):
        lessons_now = found(one="First.", two="Second.", no="Rejected.", old="Retired.")
        lessons_now["global/radius"] = [(STAMP, "Shared note.")]
        lessons_now["agent/infra-triage-codex/other"] = [(STAMP, "Not an investigator.")]
        text = consolidation.prompt(lessons_now, decided(
            approved=[mark("one", "First.")], denied=[mark("no", "Rejected.")],
            replaced=[mark("old", "Retired.")]))
        self.assertIn("- key one: First.\n", text)
        self.assertIn("- key two: Second.\n", text)
        for absent in ("Rejected.", "Retired.", "Shared note.", "Not an investigator."):
            self.assertNotIn(absent, text)

    def test_a_rejected_rewrite_leaves_the_approved_version_on_offer(self):
        lessons_now = {RCA + "one": [(STAMP, "First."), (STAMP, "Rewritten.")], RCA + "two": [(STAMP, "2.")]}
        text = consolidation.prompt(lessons_now, decided(denied=[mark("one", "Rewritten.")]))
        self.assertIn("- key one: First.\n", text)

    def start(self, home, returncode=0, now=NOW):
        run = Mock(return_value=SimpleNamespace(returncode=returncode, stderr="refused"))
        path = home / "decisions.json"
        path.write_text(json.dumps(APPROVED), encoding="utf-8")
        with patch.object(lessons, "stored", return_value=TWO), \
                patch.object(lessons, "hold_shared_notes") as held:
            result = consolidation.maybe_start(run, now=now, home=home, decisions=path)
        return result, run, held

    def test_a_due_run_holds_shared_notes_first_and_is_remembered(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            result, run, held = self.start(home)
            self.assertEqual(result, f"consolidate-{NOW}")
            held.assert_called_once()
            self.assertIn(consolidation.WORKFLOW, run.call_args.args)
            self.assertIn("--detach", run.call_args.args)
            again, run, _ = self.start(home, now=NOW + WEEK)
            self.assertIsNone(again)
            run.assert_not_called()

    def test_a_refused_submission_is_tried_again_later_and_not_counted_as_done(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with self.assertRaises(RuntimeError):
                self.start(home, returncode=1)
            self.assertIsNone(self.start(home, now=NOW + 60)[0])
            self.assertIsNotNone(self.start(home, now=NOW + consolidation.RETRY)[0])

    def test_unapproved_notes_that_cannot_be_held_start_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Mock()
            path = Path(directory) / "decisions.json"
            path.write_text(json.dumps(APPROVED), encoding="utf-8")
            with patch.object(lessons, "stored", return_value=TWO), \
                    patch.object(lessons, "hold_shared_notes", side_effect=OSError), \
                    self.assertRaises(OSError):
                consolidation.maybe_start(run, now=NOW, home=Path(directory), decisions=path)
            run.assert_not_called()


    def control(self, home, state):
        """One controller tick over a queue holding one record in this state."""
        queue = home / "queue"
        queue.mkdir(exist_ok=True)
        (queue / "infra-20270101T000000Z-0123abcd.json").write_text(
            json.dumps({"state": state, "incident_id": "infra-20270101T000000Z-0123abcd"}), encoding="utf-8")
        with patch.dict(sys.modules, {"fcntl": Mock(LOCK_EX=2, LOCK_NB=4)}), patch.object(crew_controller, "QUEUE", queue), \
                patch.object(crew_controller, "reconcile"), patch.object(crew_controller, "flush_pending"), \
                patch.object(crew_controller, "hold_shared_notes"), \
                patch.object(crew_controller, "maybe_start") as started:
            crew_controller.main()
        return started

    def test_it_starts_only_while_no_investigation_is_open(self):
        with tempfile.TemporaryDirectory() as directory:
            for state in ("queued", "waiting", "running"):
                self.control(Path(directory), state).assert_not_called()
            for state in ("completed", "needs_review"):
                self.control(Path(directory), state).assert_called_once_with(crew_controller.command)


if __name__ == "__main__":
    unittest.main()
