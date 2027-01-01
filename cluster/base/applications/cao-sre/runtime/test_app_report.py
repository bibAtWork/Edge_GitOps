"""The weekly report: fixed figures, error kinds without log text, once a week."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cluster-maintainer"))

import app_report  # noqa: E402

END = 1799042400  # Monday 2027-01-04T06:00:00Z


def query(expression, at):
    week = 0 if at == END else 1
    if "upstream_rq_xx" in expression:
        if "value-screener" in expression:
            return []
        return [({"envoy_response_code_class": "2"}, 30.0 - week), ({"envoy_response_code_class": "5"}, 2.0)]
    if "upstream_rq_time_bucket" in expression:
        return [({}, float("nan"))]
    if "probe_success" in expression:
        return [({}, 0.99999)]
    if "kube_job_status_failed" in expression:
        return [({"job_name": "screener-collector-29974740"}, 1.0)] if not week else []
    if expression.startswith("count_over_time"):
        return [({"target": "screener-web-56876777cd-xn859", "signal": "not-ready"}, 12.0),
                ({"target": "screener-collector-29974740-abcde", "signal": "job-failed"}, 58.0)]
    return [({}, 3.0)]


def search(statement, start, end):
    week = 0 if end == END else 1
    if "sql_state_code" in statement:
        return [{"kind": "42P01", "n": "2"}]
    if "lines at" in statement or "stats by (container) count()" in statement:
        return [{"container": "web", "n": "4"}] if not week else []
    return [{"container": "daily", "kind": "ValueError", "n": "5"}]


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.data = app_report.collect(END, query, search)
        self.text = app_report.render(self.data, END)

    def test_figures_compare_with_the_week_before(self):
        self.assertIn("| Page requests | 32 (31) | - (-) |", self.text)
        self.assertIn("| Server errors (5xx) | 2 (2) | - (-) |", self.text)
        self.assertIn("| Jobs failed | 1 (0) |", self.text)

    def test_missing_and_undefined_values_are_not_shown_as_numbers(self):
        self.assertIn("| 95% answered within | - (-) |", self.text)
        self.assertNotIn("nan", self.text)

    def test_a_check_that_ever_failed_is_not_rounded_to_all(self):
        self.assertIn("99.9%", self.text)
        self.assertNotIn("100.0%", self.text)

    def test_broken_targets_are_named_without_pod_suffixes(self):
        self.assertIn("`screener-web` was not-ready for 12 minutes", self.text)
        self.assertNotIn("xn859", self.text)
        # A failed job is listed once, as a job.
        self.assertIn("job `screener-collector-29974740` failed", self.text)
        self.assertNotIn("was job-failed", self.text)

    def test_only_error_kinds_absent_the_week_before_are_new(self):
        self.assertIn("| web | lines at level error **new** | 4 | 0 |", self.text)
        self.assertIn("| daily | ValueError | 5 | 5 |", self.text)
        self.assertIn("| database | query of a table that does not exist | 2 | 2 |", self.text)

    def test_log_queries_count_and_never_return_lines(self):
        statements = []
        app_report.errors("value-screener", 0, 1, lambda statement, *_: statements.append(statement) or [])
        self.assertEqual(len(statements), 3)
        for statement in statements:
            self.assertIn("| stats by (", statement)
            self.assertTrue(statement.endswith("count() n"))
            self.assertIn('pods/value-screener_', statement)

    def test_one_comment_a_week(self):
        dashboard = Mock()
        dashboard.find.return_value = {"id": "I1", "number": 3}
        dashboard.comments.return_value = ["<!-- app-report:2026-W53 -->"]
        app_report.publish(dashboard, "app", self.text, END)
        dashboard.comment.assert_called_once_with("I1", self.text)
        dashboard.comments.return_value.append(self.text)
        app_report.publish(dashboard, "app", self.text, END)
        dashboard.comment.assert_called_once()

    def test_the_issue_is_made_the_first_time(self):
        dashboard = Mock()
        dashboard.find.return_value = None
        dashboard.create.return_value = (7, "now")
        dashboard.read.return_value = {"id": "I7", "number": 7}
        dashboard.comments.return_value = []
        self.assertEqual(app_report.publish(dashboard, "app", self.text, END), "reported on issue 7")


if __name__ == "__main__":
    unittest.main()
