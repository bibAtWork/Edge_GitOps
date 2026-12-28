"""The CAO PR worker may hold the GitHub App key only where it already holds the GitHub token."""

import unittest
from pathlib import Path

import yaml


CAO = Path(__file__).resolve().parents[3] / "cluster/base/applications/cao-sre"
VOLUME = "github-app"


def containers():
    documents = yaml.safe_load_all((CAO / "pr-worker.yaml").read_text(encoding="utf-8"))
    job = next(d for d in documents if d and d["kind"] == "CronJob")
    spec = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return spec, {c["name"]: c for c in spec["initContainers"] + spec["containers"]}


def mounts_app(container):
    return any(mount["name"] == VOLUME for mount in container.get("volumeMounts", []))


def has_token(container):
    return any(item["name"] == "GH_TOKEN" for item in container.get("env", []))


class AppKeyTest(unittest.TestCase):
    def test_the_key_goes_exactly_where_the_token_goes(self):
        _, found = containers()
        self.assertEqual({name for name, c in found.items() if mounts_app(c)},
                         {name for name, c in found.items() if has_token(c)})

    def test_the_stage_that_runs_the_agent_gets_neither(self):
        _, found = containers()
        self.assertFalse(mounts_app(found["author"]) or has_token(found["author"]))

    def test_the_secret_is_optional_so_the_worker_runs_before_it_exists(self):
        spec, _ = containers()
        volume = next(v for v in spec["volumes"] if v["name"] == VOLUME)
        self.assertIs(volume["secret"]["optional"], True)

    def test_every_stage_with_the_token_asks_for_an_app_token_first(self):
        for name in ("pr_source_entrypoint.sh", "pr_publisher_entrypoint.sh"):
            script = (CAO / "runtime" / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertLess(script.index("/config/github_app.py"), script.index("\ngh auth "))
                self.assertLess(script.index("/config/github_app.py"), script.rindex("\npython3 /config/pr_"))
        fredy = (CAO / "runtime/fredy_publish.py").read_text(encoding="utf-8")
        self.assertLess(fredy.index("        use_app_token()"), fredy.index('run("gh", "auth"'))

    def test_the_helper_is_shipped_with_the_scripts(self):
        configuration = yaml.safe_load((CAO / "kustomization.yaml").read_text(encoding="utf-8"))
        files = next(g for g in configuration["configMapGenerator"] if g["name"] == "cao-sre-pr-code")["files"]
        self.assertIn("github_app.py=../cluster-maintainer/github_app.py", files)


if __name__ == "__main__":
    unittest.main()
