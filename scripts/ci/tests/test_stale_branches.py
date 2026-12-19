import unittest

from scripts.ci import stale_branches as sb

OLD = 90
TIP = "a" * 40
OTHER = "b" * 40


def pr(state="closed", merged=False, sha=TIP):
    return {"state": state, "merged": merged, "head_sha": sha}


def classify(prs=(), merged=False, age=OLD, tip=TIP, branch="feat/x"):
    return sb.classify(branch, tip, age, list(prs), merged)


class ClassifyTests(unittest.TestCase):
    def test_an_open_pr_is_always_kept_even_when_merged_and_old(self):
        self.assertEqual(classify([pr("open")], merged=True), sb.KEEP_OPEN)

    def test_an_open_pr_beats_an_older_merged_pr_on_the_same_branch(self):
        self.assertEqual(classify([pr(merged=True), pr("open")]), sb.KEEP_OPEN)

    def test_recent_branches_are_kept_even_when_merged(self):
        self.assertEqual(classify([pr(merged=True)], merged=True, age=5), sb.KEEP_RECENT)

    def test_a_branch_merged_by_ancestry_is_a_candidate(self):
        self.assertEqual(classify(merged=True), sb.CANDIDATE_ANCESTRY)

    def test_a_squash_merged_branch_is_deleted_when_the_tip_is_the_merged_head(self):
        self.assertEqual(classify([pr(merged=True, sha=TIP)]), sb.CANDIDATE_PR)

    def test_commits_pushed_after_the_pr_merged_are_kept(self):
        self.assertEqual(classify([pr(merged=True, sha=OTHER)]), sb.REVIEW_LATER)

    def test_a_closed_unmerged_pr_is_left_for_a_human(self):
        self.assertEqual(classify([pr()]), sb.REVIEW_CLOSED)

    def test_a_branch_with_no_pr_that_is_not_merged_is_left_for_a_human(self):
        self.assertEqual(classify(), sb.REVIEW_NO_PR)

    def test_the_default_and_deploy_branches_are_never_candidates(self):
        for name in ("main", "ops/talos_linux"):
            self.assertFalse(sb.is_candidate(classify(merged=True, branch=name)))

    def test_only_candidate_categories_are_eligible(self):
        for c in (sb.KEEP_OPEN, sb.KEEP_RECENT, sb.REVIEW_LATER, sb.REVIEW_CLOSED, sb.REVIEW_NO_PR):
            self.assertFalse(sb.is_candidate(c), c)
        for c in (sb.CANDIDATE_ANCESTRY, sb.CANDIDATE_PR):
            self.assertTrue(sb.is_candidate(c), c)


if __name__ == "__main__":
    unittest.main()
