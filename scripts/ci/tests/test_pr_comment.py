"""The image gate keeps one report comment per pull request."""

import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("pr_comment", ROOT / "scripts/ci/pr_comment.py")
pr_comment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pr_comment)

REPORT = "## 🔍 Image gate\n\n| a | b |\n"
OLDER = "## 🔍 Image gate\n\n| a | c |\n"
BOT = pr_comment.BOT


def comment(number, body, login=BOT):
    return {"id": number, "body": body, "login": login}


class DecideTest(unittest.TestCase):
    def test_first_report_is_posted(self):
        self.assertEqual(pr_comment.decide([], REPORT), ("create", None))

    def test_a_rerun_updates_instead_of_posting(self):
        self.assertEqual(pr_comment.decide([comment(1, OLDER)], REPORT), ("update", 1))

    def test_an_unchanged_report_is_left_alone(self):
        for body in (REPORT, REPORT.strip(), REPORT.replace("\n", "\r\n")):
            self.assertEqual(pr_comment.decide([comment(1, body)], REPORT), ("keep", 1))

    def test_the_newest_of_the_old_duplicates_is_the_one_kept_current(self):
        found = pr_comment.decide([comment(9, OLDER), comment(3, OLDER)], REPORT)
        self.assertEqual(found, ("update", 9))

    def test_another_authors_comment_with_the_same_heading_is_not_overwritten(self):
        self.assertEqual(pr_comment.decide([comment(1, OLDER, "someone")], REPORT), ("create", None))

    def test_another_bot_report_is_not_overwritten(self):
        others = [comment(1, "## Major update checklist\n\n## 🔍 Image gate"), comment(2, None)]
        self.assertEqual(pr_comment.decide(others, REPORT), ("create", None))

    def test_an_empty_report_is_an_error(self):
        with self.assertRaises(ValueError):
            pr_comment.decide([comment(1, "")], "  \n")


class MainTest(unittest.TestCase):
    def run_main(self, listing):
        calls = []

        def gh(*args, payload=None):
            calls.append((args, payload))
            return listing if "--paginate" in args else ""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.md"
            path.write_text(REPORT, encoding="utf-8")
            with patch.object(pr_comment, "gh", gh), patch("builtins.print"):
                pr_comment.main(["--repo", "o/r", "--pr", "5", "--body-file", str(path)])
        return calls[1:]

    def test_update_patches_the_existing_comment(self):
        listing = "\n".join(json.dumps(c) for c in (comment(1, "hello", "someone"), comment(2, OLDER))) + "\n"
        [(args, payload)] = self.run_main(listing)
        self.assertEqual(args[:3], ("-X", "PATCH", "repos/o/r/issues/comments/2"))
        self.assertEqual(payload, {"body": REPORT})

    def test_create_posts_on_the_pull_request(self):
        [(args, payload)] = self.run_main("")
        self.assertEqual(args[0], "repos/o/r/issues/5/comments")
        self.assertEqual(payload, {"body": REPORT})

    def test_unchanged_writes_nothing(self):
        self.assertEqual(self.run_main(json.dumps(comment(2, REPORT)) + "\n"), [])


class WorkflowTest(unittest.TestCase):
    def test_the_gate_report_goes_through_the_script_from_the_base_branch(self):
        workflow = (ROOT / ".github/workflows/trivy-automerge.yml").read_text(encoding="utf-8")
        step = workflow.split("- name: Post image gate report", 1)[1].split("\n      - name:", 1)[0]
        # The checkout is the PR head, which may predate the script.
        self.assertIn("python3 -I .gate/scripts/ci/automerge.py comment", step)
        steps = (ROOT / "scripts/ci/automerge.py").read_text(encoding="utf-8")
        self.assertIn('str(HERE / "pr_comment.py")', steps)
        self.assertNotRegex(workflow + steps, r"gh pr comment .*image-gate")

    def test_the_report_always_starts_with_the_same_heading(self):
        source = (ROOT / "scripts/pr-image-gate.py").read_text(encoding="utf-8")
        body = source.split("def markdown(", 1)[1]
        self.assertTrue(re.search(r'out = \["## 🔍 Image gate", ""\]', body))


if __name__ == "__main__":
    unittest.main()
