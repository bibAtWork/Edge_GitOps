import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from urllib.error import URLError

import fredy_publish
import fredy_review


def release_api(before, after, status="ahead", truncated=False):
    """GitHub's answers for one comparison and the two file trees it names."""
    trees = {"a" * 40: before, "b" * 40: after}

    def answer(path):
        if path.startswith("compare/"):
            return {"status": status, "files": []}
        tree = trees[path.split("/")[2].split("?")[0]]
        return {"truncated": truncated, "tree": [{"path": name, "type": "blob", "sha": blob}
                                                 for name, blob in tree.items()]
                + [{"path": "lib", "type": "tree", "sha": "dir"}]}

    return patch.object(fredy_review, "api", side_effect=answer)


class FredyReviewTests(unittest.TestCase):
    def test_proposal_links_paired_benchmark_without_claiming_results(self):
        body = fredy_publish.proposal_body("31.7.0", ["lib/provider/kleinanzeigen.js"], "cao-sre/fredy-123")
        self.assertIn("branch%3Acao-sre%2Ffredy-123", body)
        self.assertIn("Kleinanzeigen listing counts", body)
        self.assertIn("detail URLs", body)
        self.assertIn("peak container memory", body)
        self.assertIn("inconclusive", body)

    def test_docs_and_unused_providers_do_not_trigger_review(self):
        before = {"README.md": "1", "lib/provider/funda.js": "1", "package.json": "1"}
        after = {"README.md": "2", "lib/provider/funda.js": "2", "package.json": "2"}
        with release_api(before, after), patch.object(fredy_review, "deps", return_value={}):
            self.assertEqual(fredy_review.relevant_paths("a" * 40, "b" * 40), [])

    def test_a_release_changing_more_than_the_comparison_lists_is_read_completely(self):
        # GitHub's comparison stops at 300 files; the gate failed on every run from then on.
        before = {f"docs/page{n}.md": "1" for n in range(450)}
        after = {f"docs/page{n}.md": "2" for n in range(450)}
        before["lib/provider/immowelt.js"], after["lib/provider/immowelt.js"] = "1", "2"
        before["lib/utils/late.js"], after["lib/utils/late.js"] = "1", "2"
        with release_api(before, after):
            self.assertEqual(fredy_review.relevant_paths("a" * 40, "b" * 40),
                             ["lib/provider/immowelt.js", "lib/utils/late.js"])

    def test_only_files_whose_content_changed_count(self):
        before = {"lib/provider/immoscout.js": "same", "lib/provider/immowelt.js": "old",
                  "lib/provider/sparkasse.js": "gone"}
        after = {"lib/provider/immoscout.js": "same", "lib/provider/immowelt.js": "new",
                 "lib/provider/kleinanzeigen.js": "added"}
        with release_api(before, after):
            self.assertEqual(fredy_review.relevant_paths("a" * 40, "b" * 40),
                             ["lib/provider/immowelt.js", "lib/provider/kleinanzeigen.js",
                              "lib/provider/sparkasse.js"])

    def test_package_json_counts_when_a_tracked_dependency_changed(self):
        files = ({"package.json": "1"}, {"package.json": "2"})
        with release_api(*files), patch.object(fredy_review, "deps", side_effect=[{"puppeteer-core": "1"}, {"puppeteer-core": "2"}]):
            self.assertEqual(fredy_review.relevant_paths("a" * 40, "b" * 40), ["package.json"])

    def test_a_release_that_does_not_descend_from_the_reviewed_commit_is_refused(self):
        with release_api({}, {}, status="diverged"), self.assertRaises(ValueError):
            fredy_review.relevant_paths("a" * 40, "b" * 40)

    def test_a_truncated_file_tree_is_refused_not_read_as_unchanged(self):
        with release_api({}, {"lib/provider/immowelt.js": "1"}, truncated=True), self.assertRaises(ValueError):
            fredy_review.relevant_paths("a" * 40, "b" * 40)

    def test_a_failing_gate_still_answers_the_scheduler(self):
        # CAO moves a flow's next run only after its script exits 0, so a failure was repeated every minute.
        with tempfile.TemporaryDirectory() as temporary, patch.object(fredy_review, "STATE", Path(temporary)), \
             patch.object(fredy_review, "gate", side_effect=URLError("rate limit")), \
             patch("builtins.print") as output, patch.object(fredy_review.sys, "stderr"):
            fredy_review.main()
            fredy_review.main()
            status = json.loads((Path(temporary) / "status.json").read_text())
        self.assertEqual(json.loads(output.call_args.args[0]), {"execute": False, "output": {}})
        # Both runs are on one day, so one failed day.
        self.assertEqual((status["failures"], status["error"]), (1, "URLError"))
        self.assertNotIn("last_success", status)

    def test_failures_are_counted_in_days_not_runs(self):
        day = 86400
        with tempfile.TemporaryDirectory() as temporary, patch.object(fredy_review, "STATE", Path(temporary)):
            counts = []
            for now in (100, 200, 5000, day + 100, day + 200, 2 * day + 100):
                fredy_review.record("HTTPError", now=now)
                counts.append(json.loads((Path(temporary) / "status.json").read_text())["failures"])
        self.assertEqual(counts, [1, 1, 1, 2, 2, 3])

    def test_success_clears_the_failure_count_and_is_timestamped(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(fredy_review, "STATE", Path(temporary)):
            fredy_review.record("HTTPError", now=100)
            fredy_review.record("HTTPError", now=86400 + 200)
            fredy_review.record(now=86400 + 300)
            status = json.loads((Path(temporary) / "status.json").read_text())
            fredy_review.record("HTTPError", now=2 * 86400 + 400)
            after = json.loads((Path(temporary) / "status.json").read_text())
        self.assertEqual((status["failures"], status["error"], status["last_success"]), (0, None, 86400 + 300))
        self.assertEqual(after["failures"], 1)

    def test_a_status_file_that_cannot_be_written_does_not_fail_the_gate(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(fredy_review, "STATE", Path(temporary)), \
             patch.object(fredy_review, "gate", return_value={"execute": False, "output": {}}), \
             patch.object(fredy_review, "save", side_effect=OSError("read-only")), \
             patch("builtins.print") as output, patch.object(fredy_review.sys, "stderr"):
            fredy_review.main()
        self.assertEqual(json.loads(output.call_args.args[0]), {"execute": False, "output": {}})

    def test_metrics_report_nothing_before_the_first_run_then_failures_and_last_success(self):
        import metrics
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "status.json"
            with patch.object(metrics, "FREDY_STATUS", path):
                self.assertEqual(metrics.fredy_lines(), [])
                path.write_text("not json")
                self.assertEqual(metrics.fredy_lines(), [])
                path.write_text(json.dumps({"failures": 3, "last_success": None}))
                text = "\n".join(metrics.fredy_lines())
                self.assertIn("cao_sre_fredy_review_consecutive_failures 3", text)
                self.assertNotIn("last_success_timestamp", text)
                path.write_text(json.dumps({"failures": 0, "last_success": 1234}))
                text = "\n".join(metrics.fredy_lines())
                self.assertIn("cao_sre_fredy_review_consecutive_failures 0", text)
                self.assertIn("cao_sre_fredy_review_last_success_timestamp_seconds 1234", text)

    def test_the_alert_reads_a_series_the_exporter_publishes(self):
        import metrics
        rules = Path(__file__).resolve().parents[5] / "cluster/base/infrastructure/04-grafana/alerting/rules-cao-gate-health.yaml"
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "status.json"
            path.write_text(json.dumps({"failures": 2}))
            with patch.object(metrics, "FREDY_STATUS", path):
                published = {line.split()[0] for line in metrics.fredy_lines() if not line.startswith("#")}
        block = rules.read_text(encoding="utf-8").split("uid: cao-sre-fredy-review-failing")[1].split("          - uid:")[0]
        self.assertIn("max(cao_sre_fredy_review_consecutive_failures)", block)
        self.assertIn("cao_sre_fredy_review_consecutive_failures", published)

    def test_the_agent_is_told_what_to_review(self):
        """CAO fills `[[name]]` and leaves anything else as it stands (its utils/template.py). The
        flow once used `{{name}}`, so every review started without a release or a file to write."""
        flow = Path(__file__).parent.parent / "flows" / "fredy-review.md"
        prompt = flow.read_text(encoding="utf-8").split("---", 2)[2]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(fredy_review, "STATE", Path(directory)), \
                patch.object(fredy_review, "stable_release", return_value=("32.3.0", "a" * 40)), \
                patch.object(fredy_review, "relevant_paths", return_value=["lib/provider/immowelt.js"]):
            output = fredy_review.gate()["output"]
        self.assertEqual(set(re.findall(r"\[\[(\w+)\]\]", prompt)), set(output))
        rendered = re.sub(r"\[\[(\w+)\]\]", lambda match: str(output[match[1]]), prompt)
        self.assertNotRegex(rendered, r"\{\{|\}\}|\[\[|\]\]")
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
