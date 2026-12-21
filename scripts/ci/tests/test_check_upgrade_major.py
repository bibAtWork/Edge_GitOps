"""A Talos or Kubernetes major step never merges by itself."""

import unittest
from pathlib import Path

from scripts.ci.check_upgrade_major import VERSIONS, refusals


def env(talos="v1.14.7", kubernetes="v1.37.3"):
    return f"TALOS_VERSION={talos}\nKUBERNETES_VERSION={kubernetes}\n"


class UpgradeMajorTest(unittest.TestCase):
    def test_patch_and_minor_steps_pass(self):
        self.assertEqual(refusals(env(), env(talos="v1.14.8")), [])
        self.assertEqual(refusals(env(), env(talos="v1.15.0", kubernetes="v1.38.0")), [])

    def test_a_major_step_of_either_is_refused(self):
        self.assertEqual(refusals(env(), env(talos="v2.0.0")), ["TALOS_VERSION changes major version"])
        self.assertEqual(refusals(env(), env(kubernetes="v2.0.0")), ["KUBERNETES_VERSION changes major version"])

    def test_a_missing_or_unreadable_version_is_refused(self):
        self.assertEqual(len(refusals(env(), "TALOS_VERSION=v1.14.8\n")), 1)
        self.assertEqual(len(refusals(env(), env(talos="latest"))), 1)

    def test_the_real_file_is_readable(self):
        text = (Path(__file__).resolve().parents[3] / VERSIONS).read_text(encoding="utf-8")
        self.assertEqual(refusals(text, text), [])


if __name__ == "__main__":
    unittest.main()
