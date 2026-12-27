"""The retention counts decide what is deleted, so a typo must not get through."""

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import retention_config  # noqa: E402

DIRECTORY = retention_config.DIRECTORY
SCHEMA = json.loads((DIRECTORY / "retention.schema.json").read_text(encoding="utf-8"))
VALID = json.loads((DIRECTORY / "retention.json").read_text(encoding="utf-8"))


def problems_after(change):
    config = copy.deepcopy(VALID)
    change(config)
    return retention_config.problems(json.dumps(config), SCHEMA)


class RetentionConfigTest(unittest.TestCase):
    def test_the_committed_file_is_valid(self):
        text = (DIRECTORY / "retention.json").read_text(encoding="utf-8")
        self.assertEqual(retention_config.problems(text, SCHEMA), [])

    def test_a_misspelled_key_is_rejected(self):
        def misspell(config):
            config["remote"]["weekley"] = config["remote"].pop("weekly")

        found = problems_after(misspell)
        self.assertIn("retention.remote: missing key 'weekly'", found)
        self.assertIn("retention.remote: unknown key 'weekley'", found)

    def test_an_unknown_repository_is_rejected(self):
        found = problems_after(lambda config: config.update(offsite={}))
        self.assertEqual(found, ["retention: unknown key 'offsite'"])

    def test_both_repositories_are_required(self):
        found = problems_after(lambda config: config.pop("local"))
        self.assertEqual(found, ["retention: missing key 'local'"])

    def test_the_read_back_option_must_be_a_boolean(self):
        found = problems_after(lambda config: config["remote"].update(readBackOldSnapshots="True"))
        self.assertEqual(found, ['retention.remote.readBackOldSnapshots: expected boolean, got "True"'])

    def test_counts_must_be_whole_numbers(self):
        for wrong in ("7", 7.5, True, None):
            with self.subTest(wrong=wrong):
                found = problems_after(lambda config: config["local"].update(daily=wrong))
                self.assertEqual(len(found), 1, found)
                self.assertIn("retention.local.daily: expected integer", found[0])

    def test_counts_that_would_keep_no_history_are_rejected(self):
        for key, wrong in (("weekly", 0), ("monthly", 0), ("daily", -1)):
            with self.subTest(key=key):
                found = problems_after(lambda config: config["remote"].update({key: wrong}))
                self.assertEqual(len(found), 1, found)
                self.assertIn("is below the minimum", found[0])

    def test_an_implausibly_large_count_is_rejected(self):
        found = problems_after(lambda config: config["local"].update(monthly=600))
        self.assertEqual(found, ["retention.local.monthly: 600 is above the maximum 60"])

    def test_a_repeated_key_is_rejected(self):
        # json keeps the last one silently, and so does the workflow's jq.
        text = json.dumps(VALID).replace('"daily": 7', '"daily": 7, "daily": 1')
        self.assertEqual(retention_config.problems(text, SCHEMA), ["not usable JSON: duplicate key(s): daily"])

    def test_broken_json_is_rejected(self):
        found = retention_config.problems('{"local": {', SCHEMA)
        self.assertEqual(len(found), 1)
        self.assertIn("not usable JSON", found[0])

    def test_a_keyword_the_validator_cannot_check_is_an_error(self):
        schema = copy.deepcopy(SCHEMA)
        schema["properties"]["local"]["properties"]["daily"]["multipleOf"] = 7
        found = retention_config.problems(json.dumps(VALID), schema)
        self.assertEqual(found, ["retention.local.daily: the schema uses unsupported keyword(s) multipleOf"])


if __name__ == "__main__":
    unittest.main()
