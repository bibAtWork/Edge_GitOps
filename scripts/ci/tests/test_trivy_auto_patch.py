import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trivy_auto_patch as patch  # noqa: E402

TARGETS = {"_comment": "ignored", "quay.io/a/b": {"baseline_tag": "v1.9.0", "file": "f.yaml", "yq_path": ".image.tag"}}


def result(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class Tags(unittest.TestCase):
    def test_yq_null_means_no_override(self):
        self.assertEqual(patch.effective_tag("null\n", "v1.0.0"), "v1.0.0")
        self.assertEqual(patch.effective_tag("", "v1.0.0"), "v1.0.0")
        self.assertEqual(patch.effective_tag("v2.0.0\n", "v1.0.0"), "v2.0.0")

    def test_newest_is_by_number_within_the_major(self):
        self.assertEqual(patch.newest_same_major(["v1.10.0", "v1.9.5", "v2.0.0"], "v1.9.0"), "v1.10.0")

    def test_suffixed_and_older_tags_are_not_candidates(self):
        self.assertIsNone(patch.newest_same_major(["v1.11.0-rc.1", "latest", "v1.8.0", "v1.9.0"], "v1.9.0"))


class Decision(unittest.TestCase):
    def test_only_a_critical_score_with_something_lower_is_fixed(self):
        self.assertTrue(patch.needs_fix(9.0, 7.5))
        self.assertFalse(patch.needs_fix(8.9, 0.0))
        self.assertFalse(patch.needs_fix(9.8, 9.8))

    def test_an_unscanned_image_proposes_nothing(self):
        self.assertFalse(patch.needs_fix(9.8, None))
        self.assertFalse(patch.needs_fix(None, 0.0))


class Find(unittest.TestCase):
    def run_fn(self, listed):
        return lambda *args, **kwargs: result("null\n") if args[0] == "yq" else listed

    def test_a_fix_carries_both_tags_and_scores(self):
        fixes = patch.find_fixes(TARGETS, {"quay.io/a/b:v1.9.0": 9.8, "quay.io/a/b:v1.9.1": 5.0}.get,
                                 self.run_fn(result("v1.9.1\n")))
        self.assertEqual([(f["old_tag"], f["new_tag"], f["old_cvss"], f["new_cvss"]) for f in fixes],
                         [("v1.9.0", "v1.9.1", 9.8, 5.0)])

    def test_a_failed_tag_listing_skips_the_image(self):
        self.assertEqual(patch.find_fixes(TARGETS, None, self.run_fn(result(code=1, stderr="denied"))), [])


class Open(unittest.TestCase):
    FIX = {"repo": "quay.io/a/b", "old_tag": "v1.9.0", "new_tag": "v1.9.1", "old_cvss": 9.8, "new_cvss": 5.0,
           "file": "f.yaml", "yq_path": ".image.tag"}

    def calls(self, **answers):
        seen = []

        def run_fn(*args, **kwargs):
            seen.append(args)
            key = f"{args[0]}_{args[1]}".replace("-", "")
            return answers.get(key, result("[]" if args[:3] == ("gh", "pr", "list") else ""))

        patch.open_pull_request(self.FIX, run_fn)
        return seen

    def test_an_open_proposal_is_not_repeated(self):
        seen = self.calls(gh_pr=result('[{"number": 1}]'))
        self.assertEqual(len(seen), 1)

    def test_no_change_in_the_file_opens_nothing(self):
        seen = self.calls()
        self.assertFalse([args for args in seen if args[:2] == ("git", "push")])
        self.assertEqual(seen[-1][:2], ("git", "checkout"))

    def test_a_change_is_committed_pushed_and_proposed(self):
        seen = self.calls(git_diff=result(code=1))
        self.assertIn(("git", "push", "-q", "-u", "origin", "trivy-auto-patch/b-v1.9.1", "--force"), seen)
        self.assertTrue([args for args in seen if args[:3] == ("gh", "pr", "create")])

    def test_a_failed_push_is_an_error_and_returns_to_the_base(self):
        seen = []

        def run_fn(*args, **kwargs):
            seen.append(args)
            if args[:2] == ("git", "push"):
                return result(code=1, stderr="rejected")
            return result("[]" if args[:3] == ("gh", "pr", "list") else "", code=1 if args[:2] == ("git", "diff") else 0)

        with self.assertRaises(RuntimeError):
            patch.open_pull_request(self.FIX, run_fn)
        self.assertEqual(seen[-1][-1], patch.BASE)

    def test_one_failure_does_not_drop_the_rest(self):
        tried = []

        def open_one(fix):
            tried.append(fix["repo"])
            if fix["repo"] == "a":
                raise RuntimeError("push failed")

        self.assertEqual(patch.open_all([{"repo": "a"}, {"repo": "b"}], open_one), 1)
        self.assertEqual(tried, ["a", "b"])


if __name__ == "__main__":
    unittest.main()
