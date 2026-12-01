import json
import unittest
from unittest.mock import patch

from scripts.ci import renovate_ci as ci


HEAD = "a" * 40
BASE = "b" * 40
PR = 123


def run(workflow, number=100, status="completed", conclusion="success", attempt=1):
    return {"path": ci.WORKFLOW_DIR + workflow, "id": number, "status": status,
            "conclusion": conclusion, "run_attempt": attempt, "event": "pull_request",
            "head_sha": HEAD, "head_repository": {"full_name": ci.REPO},
            "pull_requests": [{"number": PR, "base": {"ref": ci.BRANCH}, "head": {"sha": HEAD}}]}


class RenovateCITests(unittest.TestCase):
    def test_rbac_workflow_changes_require_the_rbac_check(self):
        self.assertEqual(ci.required_workflows([".github/workflows/rbac-guardrail.yml"]),
                         ci.ALWAYS | {"rbac-guardrail.yml"})

    def test_requires_all_pipeline_workflows_with_path_scoped_checks(self):
        expected = ci.required_workflows([
            "cluster/base/infrastructure/15-system-upgrade-controller/config/versions.env",
            "cluster/overlays/1-node/flux-system/gotk-components.yaml",
        ])
        self.assertEqual(expected, ci.ALWAYS | {"talos-image-check.yml", "flux-image-signatures.yml"})
        latest = ci.current_runs([run(name) for name in ci.ALWAYS], expected, PR, HEAD)
        self.assertEqual(ci.assessment(expected, latest),
                         ({"flux-image-signatures.yml": "missing", "talos-image-check.yml": "missing"}, {}, {}))

    def test_latest_run_and_attempt_must_pass_for_the_same_pr_and_head(self):
        workflow = "gitops-lint.yml"
        passed = run(workflow)
        foreign = run(workflow, number=105) | {"pull_requests": [{"number": 456}]}
        different_head = run(workflow, number=106) | {"head_sha": "c" * 40}
        newer = run(workflow, number=101, conclusion="cancelled")
        retry = run(workflow, number=101, status="in_progress", conclusion=None, attempt=2)
        completed_retry = run(workflow, number=101, attempt=2)
        for candidates, expected in (
            ([foreign, different_head, passed, newer], ({}, {}, {workflow: 101})),
            ([foreign, passed, newer, retry], ({workflow: "in_progress"}, {}, {})),
            ([foreign, passed, newer, completed_retry], ({}, {}, {})),
        ):
            latest = ci.current_runs(candidates, {workflow}, PR, HEAD)
            self.assertEqual(ci.assessment({workflow}, latest), expected)

    def test_failed_test_or_second_interruption_blocks_merge(self):
        workflow = "gitops-lint.yml"
        for conclusion, attempt in (("failure", 1), ("cancelled", 2), ("skipped", 1)):
            latest = {workflow: run(workflow, conclusion=conclusion, attempt=attempt)}
            self.assertEqual(ci.assessment({workflow}, latest), ({}, {workflow: conclusion}, {}))

    def test_cli_restarts_once_and_waits_for_a_successful_attempt(self):
        args = ["renovate_ci", "--pr", str(PR), "--head", HEAD, "--base", BASE,
                "--wait", "60", "--retry-interrupted"]
        ran = []

        def github(*call):
            if call[:2] == ("run", "rerun"):
                ran.append(call[2])
                return ""
            if "/files?" in call[-1]:
                return json.dumps([[{"filename": "cluster/base/applications/demo/app.yaml"}]])
            attempts = [run(name) for name in ci.ALWAYS - {"gitops-lint.yml"}]
            attempts.append(run("gitops-lint.yml", conclusion="cancelled") if not ran
                            else run("gitops-lint.yml", attempt=2))
            return json.dumps([{"workflow_runs": attempts}])

        with (patch("sys.argv", args), patch.object(ci, "git_hub", side_effect=github),
              patch.object(ci, "require_same_pr", return_value={"headRefName": "renovate/demo"}),
              patch.object(ci.time, "sleep"), patch("builtins.print")):
            self.assertEqual(ci.main(), 0)
        self.assertEqual(ran, ["100"])
