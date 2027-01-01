"""The weekly consolidation runs only after new approvals and only proposes."""

import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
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


FOUR = found(one="First.", two="Second.", three="Third.", four="Fourth.")
APPROVED = decided(approved=[mark("one", "First.")])


class ConsolidationTests(unittest.TestCase):
    def test_it_is_due_once_a_lesson_was_approved_and_a_week_has_passed(self):
        self.assertTrue(consolidation.due({}, FOUR, APPROVED, NOW))
        self.assertFalse(consolidation.due({"ranAt": NOW - WEEK + 60}, FOUR, APPROVED, NOW))
        self.assertTrue(consolidation.due({"ranAt": NOW - WEEK}, FOUR, APPROVED, NOW))
        self.assertFalse(consolidation.due({"retryAfter": NOW + 1}, FOUR, APPROVED, NOW))

    def test_it_is_not_due_without_something_new_to_merge(self):
        self.assertFalse(consolidation.due({}, FOUR, decided(), NOW))
        self.assertFalse(consolidation.due({"seen": [mark("one", "First.")]}, FOUR, APPROVED, NOW))
        three = found(one="First.", two="Second.", three="Third.")
        self.assertFalse(consolidation.due({}, three, APPROVED, NOW))

    def test_an_approved_general_rule_does_not_start_another_round(self):
        rule = "Both. Replaces: one."
        lessons_now = found(rule=rule, two="Second.", three="Third.", four="Fourth.")
        self.assertFalse(consolidation.due({}, lessons_now, decided(approved=[mark("rule", rule)]), NOW))

    def test_the_prompt_names_keys_and_leaves_out_what_was_rejected_or_retired(self):
        lessons_now = {**FOUR, **found(no="Rejected.", old="Retired.")}
        lessons_now["global/radius"] = [(STAMP, "Shared note.")]
        lessons_now["agent/screener-rca-codex/theirs"] = [(STAMP, "Another investigator.")]
        text = consolidation.prompt(lessons_now, decided(
            approved=[mark("one", "First.")], denied=[mark("no", "Rejected.")],
            replaced=[mark("old", "Retired.")]), "infra-rca-codex")
        self.assertIn("- key one: First.\n", text)
        self.assertIn("- key two: Second.\n", text)
        for absent in ("Rejected.", "Retired.", "Shared note.", "Another investigator."):
            self.assertNotIn(absent, text)

    def test_a_rejected_rewrite_leaves_the_approved_version_on_offer(self):
        lessons_now = {**FOUR, RCA + "one": [(STAMP, "First."), (STAMP, "Rewritten.")]}
        text = consolidation.prompt(lessons_now, decided(denied=[mark("one", "Rewritten.")]), "infra-rca-codex")
        self.assertIn("- key one: First.\n", text)

    def workflow(self, failing=()):
        """Run the workflow script with two investigators; the named ones' steps fail."""
        stored = {**FOUR, **{f"agent/screener-rca-codex/{n}": [(STAMP, str(n))] for n in range(4)}}
        asked = []

        def step(provider, agent, text, **options):
            investigator = options["step_id"].removeprefix("consolidate-")
            asked.append((investigator, f"Lessons of {investigator}:" in text))
            if investigator in failing:
                raise RuntimeError("timeout")
            return "stored"

        shim = ModuleType("cao_workflow")
        shim.step, shim.emit_output = step, lambda value: None
        script = Path(consolidation.__file__).with_name("lesson_consolidation.py")
        with patch.dict(sys.modules, {"cao_workflow": shim}), patch.object(lessons, "stored", return_value=stored), \
                patch.object(lessons, "decisions", return_value=decided()), \
                patch.object(sys, "stderr", io.StringIO()):
            try:
                runpy.run_path(str(script))
            except SystemExit as exc:
                return asked, exc.code
        return asked, 0

    def test_each_investigator_is_asked_alone_and_one_failure_spares_the_other(self):
        both = [("infra-rca-codex", True), ("screener-rca-codex", True)]
        self.assertEqual(self.workflow(), (both, 0))
        self.assertEqual(self.workflow(failing=("infra-rca-codex",)), (both, 1))

    def start(self, home, returncode=0, now=NOW, status=None):
        """One look at the consolidation, with CAO answering as given."""
        def cao(*args):
            if args[1] == "status":
                return SimpleNamespace(returncode=0 if status else 1, stdout=json.dumps({"state": status}))
            return SimpleNamespace(returncode=returncode, stderr="refused")

        run = Mock(side_effect=cao)
        path = home / "decisions.json"
        path.write_text(json.dumps(APPROVED), encoding="utf-8")
        with patch.object(lessons, "stored", return_value=FOUR), \
                patch.object(lessons, "hold_shared_notes") as held:
            result = consolidation.maybe_start(run, now=now, home=home, decisions=path)
        return result, run, held

    def commands(self, run):
        return [call.args[1] for call in run.call_args_list]

    def state(self, home):
        return consolidation.load(home / "consolidation.json")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)

    def test_a_due_run_holds_shared_notes_first_and_counts_only_once_it_finished(self):
        result, run, held = self.start(self.home)
        self.assertEqual(result, f"consolidate-{NOW}")
        held.assert_called_once()
        self.assertIn(consolidation.WORKFLOW, run.call_args.args)
        self.assertIn("--detach", run.call_args.args)
        self.assertNotIn("ranAt", self.state(self.home))
        again, run, _ = self.start(self.home, now=NOW + 60, status="running")
        self.assertEqual((again, self.commands(run)), (None, ["status"]))
        self.start(self.home, now=NOW + 120, status="completed")
        self.assertEqual(self.state(self.home), {"ranAt": NOW, "seen": [mark("one", "First.")]})
        again, run, _ = self.start(self.home, now=NOW + 2 * WEEK)
        self.assertEqual((again, self.commands(run)), (None, []))

    def test_a_run_cut_off_by_a_rollout_is_cancelled_and_tried_again(self):
        self.start(self.home)
        for status in ("running", None):
            self.assertEqual(self.commands(self.start(self.home, now=NOW + 60, status=status)[1]), ["status"])
        late = NOW + consolidation.STALE
        again, run, _ = self.start(self.home, now=late, status="running")
        self.assertEqual((again, self.commands(run)), (None, ["status", "cancel"]))
        self.assertNotIn("ranAt", self.state(self.home))
        again, _, _ = self.start(self.home, now=late + consolidation.RETRY)
        self.assertEqual(again, f"consolidate-{late + consolidation.RETRY}")

    def test_a_run_that_keeps_failing_is_given_up_until_the_next_approval(self):
        now, started = NOW, []
        for _ in range(consolidation.ATTEMPTS + 2):
            started.append(self.start(self.home, now=now)[0])
            self.start(self.home, now=now + 60, status="failed")
            now += 60 + consolidation.RETRY
        self.assertEqual(len([run_id for run_id in started if run_id]), consolidation.ATTEMPTS)
        self.assertEqual(self.state(self.home), {"seen": [mark("one", "First.")]})

    def test_a_forged_run_id_is_not_passed_to_cao(self):
        (self.home / "consolidation.json").write_text(
            json.dumps({"runId": "--all", "startedAt": NOW}), encoding="utf-8")
        _, run, _ = self.start(self.home)
        self.assertEqual(self.commands(run), ["run"])

    def test_a_refused_submission_is_tried_again_later_and_not_counted_as_done(self):
        with self.assertRaises(RuntimeError):
            self.start(self.home, returncode=1)
        self.assertIsNone(self.start(self.home, now=NOW + 60)[0])
        self.assertIsNotNone(self.start(self.home, now=NOW + consolidation.RETRY)[0])

    def test_unapproved_notes_that_cannot_be_held_start_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Mock()
            path = Path(directory) / "decisions.json"
            path.write_text(json.dumps(APPROVED), encoding="utf-8")
            with patch.object(lessons, "stored", return_value=FOUR), \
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
