"""The proposer app's key may only reach jobs that a branch push cannot rewrite."""

import unittest
from pathlib import Path

import yaml


WORKFLOWS = Path(__file__).resolve().parents[3] / ".github/workflows"
KEY = "secrets.PROPOSER_APP_KEY"


def exposures(name, text):
    """Why a workflow that reads the key would hand it to the wrong run."""
    workflow = yaml.safe_load(text)
    # YAML 1.1 reads the key `on` as a boolean.
    events = workflow.get("on", workflow.get(True)) or {}
    events = {events} if isinstance(events, str) else set(events)
    problems = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        if KEY not in yaml.safe_dump(job):
            continue
        if job.get("environment") != "automation":
            problems.append(f"{name}: job {job_name} reads the key outside the automation environment")
        for event in sorted(events & {"pull_request", "pull_request_target"}):
            problems.append(f"{name}: job {job_name} reads the key on {event}")
    return problems


class ProposerKeyTest(unittest.TestCase):
    def test_no_workflow_exposes_the_key(self):
        problems = [problem for path in sorted(WORKFLOWS.glob("*.yml"))
                    for problem in exposures(path.name, path.read_text(encoding="utf-8"))]
        self.assertEqual(problems, [])

    def test_the_workflows_that_open_pull_requests_use_the_app(self):
        for name in ("trivy-auto-patch.yml", "schema-refresh.yml"):
            with self.subTest(name):
                text = (WORKFLOWS / name).read_text(encoding="utf-8")
                self.assertIn(KEY, text)
                self.assertNotIn("secrets.AUTOPATCH_TOKEN", text)

    def test_each_exposure_is_reported(self):
        job = "jobs:\n  a:\n    steps:\n      - with: {k: '${{ secrets.PROPOSER_APP_KEY }}'}\n"
        guarded = job.replace("  a:\n", "  a:\n    environment: automation\n")
        self.assertEqual(exposures("w", "on: push\n" + guarded), [])
        self.assertEqual(len(exposures("w", "on: push\n" + job)), 1)
        for trigger in ("on: pull_request\n", "on: [push, pull_request_target]\n",
                        "on:\n  pull_request: {}\n"):
            with self.subTest(trigger):
                self.assertEqual(len(exposures("w", trigger + guarded)), 1)


if __name__ == "__main__":
    unittest.main()
