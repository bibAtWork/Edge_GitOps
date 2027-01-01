import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cao_image_smoke as smoke


class SmokeTest(unittest.TestCase):
    pinned = {name: "1.2.3" for name in smoke.TOOLS}

    def results(self, **override):
        return {**{name: (0, "tool 1.2.3\n") for name in smoke.TOOLS}, **override}

    def test_matching_versions_pass(self):
        self.assertEqual(smoke.failures(self.pinned, self.results()), [])

    def test_a_tool_that_does_not_start_fails(self):
        self.assertEqual(len(smoke.failures(self.pinned, self.results(CODEX_VERSION=(1, "boom 1.2.3")))), 1)

    def test_a_longer_version_is_not_the_pinned_one(self):
        self.assertEqual(len(smoke.failures(self.pinned, self.results(CODEX_VERSION=(0, "1.2.30")))), 1)

    def test_a_missing_pin_fails(self):
        pinned = {k: v for k, v in self.pinned.items() if k != "CAO_VERSION"}
        self.assertEqual(len(smoke.failures(pinned, self.results())), 1)

    def test_every_tool_is_pinned_in_the_real_dockerfile(self):
        self.assertLessEqual(set(smoke.TOOLS), set(smoke.pins(smoke.DOCKERFILE.read_text(encoding="utf-8"))))


if __name__ == "__main__":
    unittest.main()
