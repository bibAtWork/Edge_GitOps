import json
import unittest
from unittest.mock import Mock

from scripts.ci import schema_refresh_pr as refresh


class Commands:
    """Stands in for git and gh: records every call and answers the two that are read."""

    def __init__(self, status="", pulls=(), failing=()):
        self.status, self.pulls, self.failing, self.calls = status, list(pulls), failing, []

    def __call__(self, command, **options):
        self.calls.append(command)
        if tuple(command[:2]) == self.failing:
            return Mock(returncode=1, stdout="", stderr="refused")
        if command[:2] == ["git", "status"]:
            return Mock(returncode=0, stdout=self.status, stderr="")
        if command[:3] == ["gh", "pr", "list"]:
            return Mock(returncode=0, stdout=json.dumps([{"number": number} for number in self.pulls]), stderr="")
        return Mock(returncode=0, stdout="", stderr="")

    def ran(self, *prefix):
        return [call for call in self.calls if call[:len(prefix)] == list(prefix)]


CHANGED = " M schemas/apps/deployment_v1.json\n?? schemas/cilium.io/new_v2.json\n"


class SchemaRefreshPullRequestTest(unittest.TestCase):
    def test_changed_schemas_open_one_pull_request(self):
        run = Commands(CHANGED)
        self.assertEqual(refresh.propose("2 from pinned CRDs", run), "create")
        create, = run.ran("gh", "pr", "create")
        self.assertEqual(create[create.index("--base") + 1], "ops/talos_linux")
        text = create[create.index("--body") + 1]
        self.assertIn("2 from pinned CRDs", text)
        self.assertIn("schemas/cilium.io/new_v2.json", text)
        self.assertEqual(run.ran("git", "push"), [["git", "push", "-q", "--force", "origin", refresh.BRANCH]])
        self.assertEqual(run.ran("git", "add"), [["git", "add", "--", "schemas"]])
        # A type seen for the first time is an untracked file, listed one by one.
        self.assertIn("--untracked-files=all", run.ran("git", "status")[0])

    def test_an_open_pull_request_is_updated_not_duplicated(self):
        run = Commands(CHANGED, pulls=[7])
        self.assertEqual(refresh.propose("", run), "update")
        self.assertEqual(run.ran("gh", "pr", "create"), [])
        self.assertEqual(run.ran("gh", "pr", "edit")[0][3], "7")
        self.assertEqual(len(run.ran("git", "push")), 1)

    def test_a_pull_request_the_base_has_caught_up_with_is_closed(self):
        run = Commands(pulls=[7])
        self.assertEqual(refresh.propose("", run), "close")
        self.assertEqual(run.ran("gh", "pr", "close")[0][3], "7")
        self.assertEqual(run.ran("git", "push"), [])

    def test_nothing_changed_and_nothing_open_touches_nothing(self):
        run = Commands()
        self.assertEqual(refresh.propose("", run), "nothing")
        self.assertEqual([call[:2] for call in run.calls], [["git", "status"], ["gh", "pr"]])

    def test_a_refused_push_is_not_reported_as_proposed(self):
        with self.assertRaisesRegex(RuntimeError, "refused"):
            refresh.propose("", Commands(CHANGED, failing=("git", "push")))


if __name__ == "__main__":
    unittest.main()
