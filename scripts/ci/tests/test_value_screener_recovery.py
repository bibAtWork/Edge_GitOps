"""Behavioral acceptance for value-screener's recoverable database."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, kustomize, parse_docs  # noqa: E402
from scripts.ci.tests.postgres_image import PINNED  # noqa: E402

BUCKET = "s3://value-screener-recovery/postgres/"


def render(path):
    text, error = kustomize(ROOT / path)
    if error:
        raise AssertionError(error)
    return parse_docs(text)


def resource(docs, kind, name, namespace):
    return next(d for d in docs if d.get("kind") == kind
                and d.get("metadata", {}).get("name") == name
                and d.get("metadata", {}).get("namespace") == namespace)


class ValueScreenerRecoveryBehavior(unittest.TestCase):
    def test_given_the_database_when_manifests_render_then_its_own_archive_is_restored_and_promoted(self):
        app = render("cluster/base/applications/value-screener")
        deferred = render("cluster/base/applications/value-screener/deferred")
        recovery = render("cluster/base/infrastructure/37-backup-system/deferred")
        access = render("cluster/base/infrastructure/37-backup-system")

        cluster = resource(deferred, "Cluster", "value-screener-pg", "value-screener")
        self.assertRegex(cluster["spec"]["imageName"], PINNED)
        self.assertTrue(any(p.get("name") == "barman-cloud.cloudnative-pg.io"
                            and p.get("isWALArchiver") for p in cluster["spec"]["plugins"]))
        archive = resource(deferred, "ObjectStore", "recovery", "value-screener")
        self.assertEqual(archive["spec"]["configuration"]["destinationPath"], BUCKET)
        self.assertEqual(archive["spec"]["configuration"]["s3Credentials"]["accessKeyId"]["name"],
                         "recovery-object-store")
        secret = resource(app, "Secret", "recovery-object-store", "value-screener")
        self.assertTrue(secret["stringData"]["access_key_id"].startswith("ENC["))
        self.assertTrue(secret["stringData"]["secret_access_key"].startswith("ENC["))

        policy = resource(recovery, "ConfigMap", "recovery-policy", "backup-system")["data"]
        self.assertIn("value-screener important important", " ".join(policy["applications"].split()))
        self.assertIn("value-screener-db value-screener cnpg cnpg:value-screener/value-screener-pg "
                      "value-screener-recovery", " ".join(policy["datasets"].split()))
        self.assertIn("value-screener-db", policy["restore-checks"])
        for prefix, template in (("recovery-point", "recovery-point"), ("promote", "promote")):
            cron = resource(recovery, "CronWorkflow", f"{prefix}-value-screener", "backup-system")
            self.assertEqual(cron["spec"]["workflowSpec"]["workflowTemplateRef"]["name"], template)
            self.assertEqual(cron["spec"]["workflowSpec"]["arguments"]["parameters"][0]["value"],
                             "value-screener")
        role = resource(access, "Role", "recovery-base-backups", "value-screener")
        self.assertTrue(any("backups" in rule["resources"] for rule in role["rules"]))
        resource(access, "RoleBinding", "recovery-base-backups", "value-screener")

    def test_given_the_recovery_policy_when_manifests_render_then_the_operator_and_monthly_drill_cover_it(self):
        docs = render("cluster/overlays/1-node-config")
        scope = resource(docs, "ValidatingPolicy", "argo-operator-workflow-scope", None)
        allowed = next(v["expression"] for v in scope["spec"]["variables"]
                       if v["name"] == "allowedApplications")
        self.assertIn("'value-screener'", allowed)
        cron = resource(docs, "CronWorkflow", "drill-value-screener-pitr", "backup-system")
        self.assertEqual(cron["spec"]["workflowSpec"]["workflowTemplateRef"]["name"],
                         "drill-value-screener-pitr")
        drill = resource(docs, "WorkflowTemplate", "drill-value-screener-pitr", "backup-system")
        self.assertEqual(drill["spec"]["onExit"], "cleanup")
        self.assertTrue(any(step.get("templateRef", {}).get("name") == "drill-evidence"
                            and step["arguments"]["parameters"][0]["value"] == "value-screener"
                            for template in drill["spec"]["templates"]
                            for group in template.get("steps", []) for step in group))
        store = resource(docs, "ObjectStore", "restore-value-screener-archive", "backup-system")
        self.assertEqual(store["spec"]["configuration"]["destinationPath"], BUCKET)


if __name__ == "__main__":
    unittest.main()
