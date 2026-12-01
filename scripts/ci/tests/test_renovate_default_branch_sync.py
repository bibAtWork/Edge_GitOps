import unittest
from unittest.mock import patch

from scripts.ci import renovate_default_branch_sync as sync


class DifferencesTests(unittest.TestCase):
    def test_identical_configs_have_no_differences(self):
        cfg = {"customManagers": [{"a": 1}], "packageRules": []}
        self.assertEqual(sync.differences(cfg, dict(cfg)), [])

    def test_a_manager_only_on_this_branch_is_reported(self):
        here = {"customManagers": [{"a": 1}, {"b": 2}]}
        there = {"customManagers": [{"a": 1}]}
        out = sync.differences(here, there)
        self.assertIn("customManagers: 2 here vs 1 on the default branch", out)
        self.assertTrue(any("only on this branch" in line and '"b"' in line for line in out))

    def test_a_scalar_difference_is_reported(self):
        self.assertEqual(sync.differences({"x": 1}, {"x": 2}), ["x: differs"])

    def test_a_key_missing_on_one_side_is_reported(self):
        self.assertEqual(sync.differences({"x": 1}, {}), ["x: differs"])


class ReferenceTests(unittest.TestCase):
    def test_an_unreadable_reference_fails_closed(self):
        with self.assertRaises(SystemExit) as ctx:
            sync.load_reference("origin/does-not-exist")
        self.assertIn("cannot read", str(ctx.exception))

    def test_invalid_json_on_the_reference_fails_closed(self):
        class P:
            returncode, stdout, stderr = 0, "{not json", ""
        with patch.object(sync.subprocess, "run", return_value=P()):
            with self.assertRaises(SystemExit):
                sync.load_reference("origin/main")


if __name__ == "__main__":
    unittest.main()
