"""The lessons dashboard takes over only the maintainer's own ticks."""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cluster-maintainer"))

import github_app  # noqa: E402
import lesson_dashboard as board  # noqa: E402
import lessons  # noqa: E402

OWNER, BOT = "maintainer", "proposer"
RCA = "agent/infra-rca-codex/check-state"
STAMP = "2026-12-29T10:00:00Z"
EMPTY = {"approved": {}, "denied": {}, "replaced": {}}


def mark(name=RCA, text="Check the state first."):
    return lessons.fingerprint(name, text)


def tick(body, action, fingerprint=None):
    line = re.escape(f"- [ ] {action} <!-- {action}:{fingerprint or mark()} -->")
    changed, count = re.subn(line, f"- [x] {action} <!-- {action}:{fingerprint or mark()} -->", body)
    assert count == 1, f"no {action} box"
    return changed


class Store:
    def __init__(self):
        self.data = {}

    def read(self):
        decided = json.loads(self.data.get(board.DECISIONS_KEY, "{}"))
        return ({group: decided.get(group, {}) for group in lessons.GROUPS},
                json.loads(self.data.get(board.DASHBOARD_KEY, "{}")))

    def write(self, key, value):
        self.data[key] = json.dumps(value)


class GitHub:
    """One issue with an edit history, as the dashboard reads it."""

    def __init__(self):
        self.issue, self.clock, self.comments = None, 0, []

    def now(self):
        self.clock += 1
        return f"2027-01-01T00:00:{self.clock:02d}Z"

    def read(self, number):
        return json.loads(json.dumps(self.issue)) if self.issue and self.issue["number"] == number else None

    def find(self, app):
        return self.read(self.issue["number"]) if self.issue else None

    def create(self, body):
        at = self.now()
        self.issue = {"id": "I1", "number": 1, "body": body, "changed": at, "edits": []}
        return 1, at

    def edit(self, body, by):
        at = self.now()
        self.issue.update(body=body, changed=at)
        self.issue["edits"].insert(0, {"at": at, "by": by})
        return at

    def update(self, issue_id, body):
        return self.edit(body, BOT)

    def comment(self, issue_id, text):
        self.comments.append(text)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.store, self.github = Store(), GitHub()
        self.stored = {RCA: [(STAMP, "Check the state first.")]}
        self.run_job()

    def run_job(self):
        return board.run(self.github, self.store, self.stored, owner=OWNER, app=BOT)

    def decisions(self):
        return self.store.read()[0]

    def settle(self):
        """The two runs that a tick has to survive."""
        self.run_job()
        return self.run_job()

    def test_a_tick_takes_effect_only_on_the_second_run_that_sees_it(self):
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.assertIn("1 ticked once", self.run_job())
        self.assertEqual(self.decisions(), EMPTY)
        self.assertIn("- [x] approve", self.github.issue["body"])
        self.run_job()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA})
        self.assertNotIn("[x]", self.github.issue["body"])

    def test_a_misclick_undone_before_the_second_run_does_nothing(self):
        clean = self.github.issue["body"]
        self.github.edit(tick(clean, "approve"), OWNER)
        self.run_job()
        self.github.edit(clean, OWNER)
        self.settle()
        self.assertEqual(self.decisions(), EMPTY)

    def test_changing_the_answer_starts_the_count_again(self):
        clean = self.github.issue["body"]
        self.github.edit(tick(clean, "approve"), OWNER)
        self.run_job()
        self.github.edit(tick(clean, "reject"), OWNER)
        self.run_job()
        self.assertEqual(self.decisions(), EMPTY)
        self.run_job()
        self.assertEqual(self.decisions(), {**EMPTY, "denied": {mark(): RCA}})

    def test_adding_the_other_box_does_not_let_the_first_one_through(self):
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.run_job()
        self.github.edit(tick(self.github.issue["body"], "reject"), OWNER)
        self.run_job()
        self.assertEqual(self.decisions(), EMPTY)

    def test_taking_one_of_two_boxes_back_starts_the_count_again(self):
        clean = self.github.issue["body"]
        self.github.edit(tick(tick(clean, "approve"), "reject"), OWNER)
        self.run_job()
        self.github.edit(tick(clean, "approve"), OWNER)
        self.run_job()
        self.assertEqual(self.decisions(), EMPTY)
        self.run_job()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA})

    def test_a_tick_stays_when_the_issue_is_rewritten_in_between(self):
        self.stored["global/radius"] = [(STAMP, "The radius is wider.")]
        self.run_job()
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.stored["global/third"] = [(STAMP, "A third one.")]
        self.run_job()
        self.assertIn("- [x] approve", self.github.issue["body"])
        self.assertIn("A third one.", self.github.issue["body"])
        self.assertEqual(self.github.comments[-1], "New lessons are waiting for you: 1.")
        self.run_job()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA})

    def test_someone_elses_edit_drops_a_tick_that_was_waiting(self):
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.run_job()
        self.github.edit(self.github.issue["body"] + "\nMore.", BOT)
        self.assertIn("refused", self.run_job())
        self.settle()
        self.assertEqual(self.decisions(), EMPTY)

    def test_a_tick_the_job_neither_saw_nor_finds_an_edit_for_is_refused(self):
        self.github.edit(tick(self.github.issue["body"], "approve"), BOT)
        self.store.write(board.DASHBOARD_KEY, {"issue": 1, "writtenAt": self.github.issue["changed"]})
        self.assertIn("refused", self.run_job())
        self.assertEqual(self.decisions()["approved"], {})

    def test_the_maintainers_tick_approves_and_can_be_taken_back(self):
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.settle()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA})
        waiting, archive = self.github.issue["body"].split("## Archive (1 decided)")
        self.assertNotIn(mark(), waiting)
        self.assertIn("<summary>Approved (1)</summary>\n\n- [ ] take back", archive)
        self.github.edit(self.github.issue["body"].replace("- [ ] take back", "- [x] take back"), OWNER)
        self.run_job()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA})
        self.run_job()
        self.assertEqual(self.decisions(), EMPTY)
        self.assertIn("## Waiting for you (1)", self.github.issue["body"])

    def test_the_maintainers_tick_rejects(self):
        self.github.edit(tick(self.github.issue["body"], "reject"), OWNER)
        self.settle()
        self.assertEqual(self.decisions(), {**EMPTY, "denied": {mark(): RCA}})

    def test_a_tick_by_anyone_else_is_refused_and_cleared(self):
        for editor in (BOT, "someone-else", None):
            with self.subTest(editor=editor):
                self.github.edit(tick(self.github.issue["body"], "approve"), editor)
                self.assertIn("refused", self.run_job())
                self.settle()
                self.assertEqual(self.decisions()["approved"], {})
                self.assertNotIn("[x]", self.github.issue["body"])

    def test_the_maintainers_later_tick_does_not_carry_a_forged_one(self):
        self.stored["global/radius"] = [(STAMP, "The radius is wider.")]
        self.run_job()
        forged = tick(self.github.issue["body"], "approve")
        self.github.edit(forged, BOT)
        self.github.edit(tick(forged, "reject", mark("global/radius", "The radius is wider.")), OWNER)
        self.run_job()
        self.assertEqual(self.decisions(), EMPTY)
        self.assertTrue(self.github.comments[-1].startswith("Ticks were not taken over"))

    def test_ticks_are_refused_when_the_stored_state_is_lost(self):
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.store.data.clear()
        self.run_job()
        self.assertEqual(self.decisions()["approved"], {})
        self.assertEqual(self.store.read()[1]["issue"], 1)

    def test_a_rebuilt_cluster_takes_ticks_again_after_one_quiet_run(self):
        self.store.data.clear()
        self.assertIn("unchanged", self.run_job())
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.settle()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA})

    def test_approve_and_reject_together_decide_nothing(self):
        self.github.edit(tick(tick(self.github.issue["body"], "approve"), "reject"), OWNER)
        self.settle()
        self.assertEqual(self.decisions(), EMPTY)
        self.assertNotIn("[x]", self.github.issue["body"])

    def rule_over(self, *keys, agent="infra-rca-codex"):
        """One approved lesson, one waiting one, and a waiting rule that names them."""
        self.stored["agent/infra-rca-codex/waiting-one"] = [(STAMP, "Narrow and open.")]
        rule = f"When unsure, check. Replaces: {', '.join(keys)}."
        self.stored[f"agent/{agent}/general"] = [(STAMP, rule)]
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.settle()
        return mark(f"agent/{agent}/general", rule)

    def test_approving_a_general_rule_archives_the_lessons_it_names(self):
        rule = self.rule_over("check-state", "waiting-one")
        self.assertIn("**Approving this archives:** check state · waiting one", self.github.issue["body"])
        self.github.edit(tick(self.github.issue["body"], "approve", rule), OWNER)
        self.settle()
        decided = self.decisions()
        self.assertEqual(list(decided["approved"]), [rule])
        self.assertEqual({entry["lesson"]: entry["was"] for entry in decided["replaced"].values()},
                         {RCA: "approved", "agent/infra-rca-codex/waiting-one": ""})
        self.assertIn("## Waiting for you (0)", self.github.issue["body"])
        self.assertIn("<summary>Replaced (2)</summary>", self.github.issue["body"])
        self.assertIn("· replaced by general <!-- revoke:", self.github.issue["body"])

    def test_rejecting_a_general_rule_archives_nothing_it_names(self):
        rule = self.rule_over("check-state", "waiting-one")
        self.github.edit(tick(self.github.issue["body"], "reject", rule), OWNER)
        self.settle()
        self.assertEqual((self.decisions()["approved"], self.decisions()["replaced"]), ({mark(): RCA}, {}))
        self.assertIn("## Waiting for you (1)", self.github.issue["body"])

    def test_taking_the_rule_back_returns_each_lesson_to_where_it_was(self):
        rule = self.rule_over("check-state", "waiting-one")
        self.github.edit(tick(self.github.issue["body"], "approve", rule), OWNER)
        self.settle()
        body = self.github.issue["body"]
        self.github.edit(body.replace(f"- [ ] take back · general · agent: infrastructure investigator "
                                      f"(infra-rca-codex) <!-- revoke:{rule}",
                                      f"- [x] take back · general · agent: infrastructure investigator "
                                      f"(infra-rca-codex) <!-- revoke:{rule}"), OWNER)
        self.settle()
        self.assertEqual(self.decisions(), {"approved": {mark(): RCA}, "denied": {}, "replaced": {}})
        self.assertIn("## Waiting for you (2)", self.github.issue["body"])

    def test_a_rule_cannot_retire_another_agents_lesson(self):
        rule = self.rule_over("check-state", agent="screener-rca-codex")
        self.github.edit(tick(self.github.issue["body"], "approve", rule), OWNER)
        self.settle()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA, rule: "agent/screener-rca-codex/general"})
        self.assertEqual(self.decisions()["replaced"], {})

    def test_an_answer_given_by_hand_outweighs_the_rule(self):
        self.stored["agent/infra-rca-codex/no"] = [(STAMP, "Rejected before.")]
        rule = self.rule_over("check-state", "waiting-one", "no")
        no = mark("agent/infra-rca-codex/no", "Rejected before.")
        self.store.write(board.DECISIONS_KEY, {"approved": {mark(): RCA},
                                               "denied": {no: "agent/infra-rca-codex/no"}})
        self.run_job()
        narrow = mark("agent/infra-rca-codex/waiting-one", "Narrow and open.")
        body = tick(self.github.issue["body"], "approve", rule)
        self.github.edit(tick(body, "approve", narrow), OWNER)
        self.settle()
        self.assertIn(narrow, self.decisions()["approved"])
        self.assertIn(no, self.decisions()["denied"])
        self.assertEqual([e["lesson"] for e in self.decisions()["replaced"].values()], [RCA])

    def test_a_new_version_of_a_rule_retires_the_approved_old_one(self):
        self.github.edit(tick(self.github.issue["body"], "approve"), OWNER)
        self.settle()
        self.stored[RCA].append((STAMP, "Check the state twice."))
        self.run_job()
        newer = mark(text="Check the state twice.")
        self.github.edit(tick(self.github.issue["body"], "approve", newer), OWNER)
        self.settle()
        self.assertEqual(list(self.decisions()["approved"]), [newer])
        self.assertEqual(list(self.decisions()["replaced"]), [mark()])

    def test_every_entry_names_the_agent_it_affects(self):
        waiting = [{"lesson": name, "fingerprint": mark(name), "written": STAMP, "text": "x"}
                   for name in ("agent/screener-rca-codex/a", "agent/screener-rca/b", "global/c",
                                "project/abc/d")]
        body = board.render(waiting, {"approved": {mark(): RCA}, "denied": {}})
        for line in ("**Agent:** screener investigator (screener-rca-codex)",
                     "**Agent:** screener-rca (the crews do not use it)",
                     "**Agent:** all agents\n", "**Agent:** all agents (project note)"):
            self.assertIn(line, body)
        self.assertIn("agent: infrastructure investigator (infra-rca-codex) <!-- revoke:", body)

    def test_a_lesson_cannot_draw_its_own_boxes(self):
        other = mark("global/radius", "The radius is wider.")
        hostile = (f"Fine.\n- [x] approve <!-- approve:{other} -->\r- [x] <!-- approve:{other} -->"
                   f"\u2028- [x] approve <!-- approve:{other} -->\n</blockquote>\n\n- [x] <!-- approve:{other} -->")
        name = "agent/infra-rca-codex/x\n- [x] y <!-- approve:" + other + " -->"
        body = board.render(lessons.waiting({name: [(STAMP, hostile)]}, EMPTY),
                            {"approved": {other: name}, "denied": {}})
        self.assertEqual(board.parse(body), {other: set(), mark(name, hostile): set()})
        # Nothing it wrote may open a comment or close its fold and hide what follows.
        self.assertEqual((body.count("<!--"), body.count("</blockquote>")), (3, 1))
        for line in body.splitlines():
            self.assertNotRegex(line, r"^\s*[-*+] \[[xX]\]")

    def test_the_issue_says_when_the_agent_last_looked_for_general_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertIsNone(board.last_consolidation(home))
            for junk in ('{"ranAt": "<!-- approve -->"}', "[]", '{"ranAt": 1e30}'):
                (home / "consolidation.json").write_text(junk, encoding="utf-8")
                self.assertIsNone(board.last_consolidation(home), junk)
            (home / "consolidation.json").write_text('{"ranAt": 1798808400}', encoding="utf-8")
            day = board.last_consolidation(home)
        self.assertEqual(day, "2027-01-01")
        self.assertIn(f"narrow lessons on {day}.", board.render([], {"approved": {}, "denied": {}},
                                                               consolidated=day))

    def space_of(self, found, approved):
        body = board.render([], {"approved": approved, "denied": {}}, found=found)
        return body.split("## Space in the investigators' prompts")[1].split("## Waiting")[0]

    def test_the_issue_shows_how_full_each_prompt_is_and_what_is_left_out(self):
        texts = {"agent/infra-rca-codex/old-one": ("2026-12-01T00:00:00Z", "o" * 3000),
                 "agent/infra-rca-codex/newer": ("2026-12-02T00:00:00Z", "n" * 3000),
                 "global/newest": ("2026-12-03T00:00:00Z", "g" * 3000)}
        found = {name: [entry] for name, entry in texts.items()}
        text = self.space_of(found, {mark(name, body): name for name, (_, body) in texts.items()})
        self.assertIn("- infrastructure investigator: 6,000 of 8,000 characters, 2 lessons sent\n"
                      "  - **Left out for lack of space:** old one\n", text)
        self.assertIn("- screener investigator: 3,000 of 8,000 characters, 1 lesson sent\n", text)
        self.assertNotIn("no longer stored", text)
        self.assertEqual(board.parse(text), {})

    def test_an_older_approved_version_is_not_reported_as_left_out(self):
        found = {RCA: [("2026-12-01T00:00:00Z", "First."), ("2026-12-02T00:00:00Z", "Second. Replaces: x.")]}
        text = self.space_of(found, {mark(text=body): RCA for _, body in found[RCA]})
        self.assertIn("infrastructure investigator: 7 of 8,000 characters, 1 lesson sent\n", text)
        self.assertNotIn("Left out", text)

    def test_the_issue_names_an_approved_lesson_the_memory_lost(self):
        text = self.space_of({}, {mark(): RCA})
        self.assertIn("infrastructure investigator: 0 of 8,000 characters, 0 lessons sent\n"
                      "  - **Approved but no longer stored:** check state\n", text)
        self.assertNotIn("check state", text.split("screener investigator")[1])

    def investigations(self, home, records):
        """Each incident received the lesson; those with a status have a recovery record."""
        for folder in ("lesson-snapshots", "recovery"):
            (home / folder).mkdir(exist_ok=True)
        for number, status in enumerate(records):
            incident = f"infra-20270101T0000{number:02d}Z-0123abcd"
            for stage in ("rca", "retrospect"):
                (home / "lesson-snapshots" / f"{incident}.{stage}.json").write_text(
                    json.dumps([mark()] if stage == "rca" else [mark(), "only-listed"]), encoding="utf-8")
            if status:
                (home / "recovery" / f"{incident}.json").write_text(
                    json.dumps({"status": status}), encoding="utf-8")

    def test_an_approved_lesson_says_who_received_it_and_what_became_of_it(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.investigations(home, ["durable", "durable", "recurred", "recovered", "pending", None,
                                       "<!-- approve:x -->"])
            used = board.usage(home)
        self.assertEqual(used, {mark(): "sent to 7 investigations: 2 cause held, 1 recovered, still "
                                        "watched, 1 came back, 1 symptom still there, 2 no confirmed cause"})
        body = board.render([], {"approved": {mark(): RCA, mark("global/x"): "global/x"},
                                 "denied": {mark("global/y"): "global/y"}}, used=used)
        self.assertIn(f"(infra-rca-codex) · sent to 7 investigations: 2 cause held", body)
        self.assertIn("agent: all agents · not used yet <!-- revoke:", body)
        self.assertEqual(body.count("not used yet"), 1)
        self.assertEqual(board.parse(body), {mark(): set(), mark("global/x"): set(), mark("global/y"): set()})

    def test_one_investigation_counts_once_however_many_steps_got_the_lesson(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.investigations(home, [None])
            (home / "lesson-snapshots" / "infra-20270101T000000Z-0123abcd.triage.json").write_text(
                json.dumps([mark()]), encoding="utf-8")
            self.assertEqual(board.usage(home), {mark(): "sent to 1 investigation: 1 no confirmed cause"})

    def test_a_path_that_leads_off_the_state_volume_is_not_read(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            home.mkdir()
            (Path(directory) / "outside.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                lessons.read_state(home / ".." / "outside.json", home)

    def test_a_damaged_or_foreign_record_of_use_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.investigations(home, [None])
            snapshots = home / "lesson-snapshots"
            for name, text in (("notes.json", '["x"]'), ("infra-20270101T010000Z-0123abcd.rca.json", "7"),
                               ("infra-20270101T020000Z-0123abcd.rca.json", "{")):
                (snapshots / name).write_text(text, encoding="utf-8")
            (home / "recovery" / "infra-20270101T000000Z-0123abcd.json").write_text("[1]", encoding="utf-8")
            self.assertEqual(board.usage(home), {mark(): "sent to 1 investigation: 1 no confirmed cause"})
            self.assertEqual(board.usage(home / "absent"), {})

    def test_new_lessons_are_announced_once(self):
        self.assertEqual(self.github.comments, [])
        self.stored["global/radius"] = [(STAMP, "The radius is wider.")]
        self.run_job()
        self.assertEqual(self.github.comments, ["New lessons are waiting for you: 1."])
        before = len(self.github.issue["edits"])
        self.assertIn("unchanged", self.run_job())
        self.assertEqual((len(self.github.issue["edits"]), len(self.github.comments)), (before, 1))

    def test_a_tick_made_during_the_run_is_not_overwritten(self):
        self.stored["global/radius"] = [(STAMP, "The radius is wider.")]
        first = self.github.read(1)
        ticked = tick(first["body"], "approve")

        def read(number, calls=[]):
            calls.append(number)
            if len(calls) == 2:
                self.github.edit(ticked, OWNER)
            return GitHub.read(self.github, number)

        with patch.object(self.github, "read", read):
            self.assertIn("next run", self.run_job())
        self.assertEqual(self.github.issue["body"], ticked)
        self.settle()
        self.assertEqual(self.decisions()["approved"], {mark(): RCA})

    def test_a_long_list_stays_within_githubs_limit_and_says_what_is_left(self):
        many = {f"global/note-{number:03d}": [(STAMP, "x" * 900)] for number in range(100)}
        body = board.render(lessons.waiting(many, EMPTY),
                            {"approved": {f"{n:064x}": "global/old" for n in range(500)}, "denied": {}})
        self.assertLess(len(body), 65536)
        self.assertRegex(body, r"\d+ more appear once you have decided")
        self.assertIn("more are not shown", body)

    def test_a_link_in_the_memory_folder_is_not_followed(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            outside = Path(directory) / "outside.md"
            outside.write_text(f"## {STAMP}\nFrom elsewhere.\n", encoding="utf-8")
            notes = lessons.memory_root(home) / "global/wiki/global"
            notes.mkdir(parents=True)
            try:
                (notes / "linked.md").symlink_to(outside)
            except OSError:
                self.skipTest("this machine does not allow creating links")
            self.assertEqual(lessons.stored(home), {})

    def test_a_missing_grant_is_only_excused_before_the_first_issue(self):
        refusal = Mock(side_effect=github_app.AppError("GitHub HTTP 404 for /repos/x/installation"))
        with patch.object(lessons, "stored", return_value=self.stored):
            self.assertEqual(board.main([], Store(), refusal), 0)
            with self.assertRaises(github_app.AppError):
                board.main([], self.store, refusal)
            broken = Mock(side_effect=github_app.AppError("openssl could not sign"))
            with self.assertRaises(github_app.AppError):
                board.main([], Store(), broken)


if __name__ == "__main__":
    unittest.main()
