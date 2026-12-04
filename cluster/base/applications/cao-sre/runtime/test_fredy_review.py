import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fredy_publish
import fredy_review


class FredyReviewTests(unittest.TestCase):
    def test_proposal_links_paired_benchmark_without_claiming_results(self):
        body = fredy_publish.proposal_body("31.7.0", ["lib/provider/kleinanzeigen.js"], "cao-sre/fredy-123")
        self.assertIn("branch%3Acao-sre%2Ffredy-123", body)
        self.assertIn("Kleinanzeigen listing counts", body)
        self.assertIn("detail URLs", body)
        self.assertIn("peak container memory", body)
        self.assertIn("inconclusive", body)

    def test_docs_and_unused_providers_do_not_trigger_review(self):
        comparison = {"status": "ahead", "files": [
            {"filename": "README.md"}, {"filename": "lib/provider/funda.js"}, {"filename": "package.json"}]}
        with patch.object(fredy_review, "api", return_value=comparison), patch.object(fredy_review, "deps", return_value={}):
            self.assertEqual(fredy_review.relevant_paths("a" * 40, "b" * 40), [])

    def test_relevant_release_runs_agent_and_records_valid_review(self):
        sha = "b" * 40
        file = "lib/provider/immoscout.js"
        with tempfile.TemporaryDirectory() as temporary, patch.object(fredy_review, "STATE", Path(temporary)), \
             patch.object(fredy_review, "stable_release", return_value=("31.7.0", sha)), \
             patch.object(fredy_review, "relevant_paths", return_value=[file]):
            initial = fredy_review.gate()
            self.assertTrue(initial["execute"])
            report = Path(initial["output"]["review_path"])
            report.write_text(json.dumps({"relevant": True, "paths": ["README.md"]}), encoding="utf-8")
            self.assertTrue(fredy_review.gate()["execute"])
            report.write_text(json.dumps({"relevant": True, "paths": [file]}), encoding="utf-8")
            self.assertFalse(fredy_review.gate()["execute"])
            self.assertFalse(fredy_review.gate()["execute"])

    def test_publisher_changes_only_pin_and_attribution(self):
        old, new = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            version = root / "src/version.js"
            version.write_text(f"export const FREDY_COMMIT = '{old}';\nexport const SCHEMA_VERSION = 2;\n")
            notice = root / "NOTICE.md"
            notice.write_text(f"Copyright reference `{old}`.\n")
            fredy_publish.patch_pin(root, old, new)
            self.assertIn(f"'{new}'", version.read_text())
            self.assertIn("SCHEMA_VERSION = 2", version.read_text())
            self.assertIn(f"`{new}`", notice.read_text())
