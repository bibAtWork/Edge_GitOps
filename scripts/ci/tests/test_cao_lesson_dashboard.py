"""Only the dashboard job may decide which lessons the CAO agents get."""

import re
import unittest
from pathlib import Path

import yaml


CAO = Path(__file__).resolve().parents[3] / "cluster/base/applications/cao-sre"
DECISIONS = "cao-lesson-decisions"
WRITES = {"create", "update", "patch", "delete", "deletecollection", "*"}


def documents(name):
    return [d for d in yaml.safe_load_all((CAO / name).read_text(encoding="utf-8")) if d]


def one(name, kind):
    return next(d for d in documents(name) if d["kind"] == kind)


def pod(cronjob):
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]


class LessonDashboardManifestTest(unittest.TestCase):
    def setUp(self):
        self.job = pod(one("lesson-dashboard.yaml", "CronJob"))
        self.agents = one("workloads.yaml", "Deployment")

    def test_the_job_may_write_one_configmap_and_nothing_else(self):
        self.assertEqual(one("lesson-dashboard.yaml", "Role")["rules"], [
            {"apiGroups": [""], "resources": ["configmaps"],
             "resourceNames": [DECISIONS], "verbs": ["get", "patch"]}])

    def test_no_agent_account_can_write_anything(self):
        agents = {"cao-sre", "cao-sre-pr-worker"}
        found = [d for path in CAO.glob("*.yaml") for d in documents(path.name)]
        bound = {(d["metadata"]["namespace"], d["roleRef"]["name"]) for d in found
                 if d.get("kind") == "RoleBinding"
                 and agents & {subject["name"] for subject in d["subjects"]}}
        roles = [d for d in found if d.get("kind") == "Role"
                 and (d["metadata"]["namespace"], d["metadata"]["name"]) in bound]
        self.assertTrue(roles)
        for role in roles:
            for rule in role["rules"]:
                with self.subTest(role["metadata"]["namespace"]):
                    self.assertFalse(WRITES & set(rule["verbs"]))

    def test_the_agents_read_the_decisions_and_cannot_change_them(self):
        spec = self.agents["spec"]["template"]["spec"]
        volume = next(v for v in spec["volumes"]
                      if v.get("configMap", {}).get("name") == DECISIONS)
        mount = next(m for m in spec["containers"][0]["volumeMounts"] if m["name"] == volume["name"])
        self.assertEqual((mount["mountPath"], mount["readOnly"]), ("/decisions", True))
        self.assertNotIn("subPath", mount)  # a subPath mount never sees a later decision
        self.assertFalse([v for v in spec["volumes"]
                          if v.get("secret", {}).get("secretName") == "github-proposer-app"])

    def test_a_decision_restarts_no_investigation(self):
        annotations = self.agents["metadata"]["annotations"]
        self.assertNotIn("reloader.stakater.com/auto", annotations)
        watched = [value for key, value in annotations.items() if "reloader" in key]
        self.assertNotIn(DECISIONS, ",".join(watched))

    def test_flux_creates_the_decisions_once_and_never_overwrites_them(self):
        config = one("lesson-dashboard.yaml", "ConfigMap")
        self.assertEqual(config["metadata"]["name"], DECISIONS)
        self.assertEqual(config["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/ssa"],
                         "IfNotPresent")

    def test_the_job_reads_the_lessons_without_being_able_to_change_them(self):
        volume = next(v for v in self.job["volumes"] if "persistentVolumeClaim" in v)
        self.assertIs(volume["persistentVolumeClaim"]["readOnly"], True)

    def test_the_job_is_shipped_with_every_module_it_imports(self):
        generators = yaml.safe_load((CAO / "kustomization.yaml").read_text(encoding="utf-8"))
        files = next(g for g in generators["configMapGenerator"]
                     if g["name"] == "cao-lesson-dashboard-code")["files"]
        shipped = {entry.split("=")[0]: CAO / entry.split("=")[1] for entry in files}
        local = {path.name for folder in (CAO / "runtime", CAO.parent / "cluster-maintainer")
                 for path in folder.glob("*.py")}
        waiting, seen = ["lesson_dashboard.py"], set()
        while waiting:
            name = waiting.pop()
            seen.add(name)
            self.assertIn(name, shipped)
            for module in re.findall(r"^(?:import|from) (\w+)",
                                     shipped[name].read_text(encoding="utf-8"), re.M):
                if f"{module}.py" in local and f"{module}.py" not in seen:
                    waiting.append(f"{module}.py")


if __name__ == "__main__":
    unittest.main()
