import unittest

from scripts.ci import renovate_workload_policy as policy

DAGSTER_REPO = "docker.io/dagster/dagster-k8s"
OLD_DIGEST = "@sha256:" + "a" * 64
NEW_DIGEST = "@sha256:" + "b" * 64
OTEL_REPO = "otel/opentelemetry-collector-contrib"


def dagster_patch(old="1.13.30", new="1.13.31", old_digest=OLD_DIGEST, new_digest=NEW_DIGEST, count=3):
    hunks = []
    for index in range(count):
        hunks.append(f"@@ -{index * 20},3 +{index * 20},3 @@\n context\n"
                     f"-          image: {DAGSTER_REPO}:{old}{old_digest}\n"
                     f"+          image: {DAGSTER_REPO}:{new}{new_digest}\n context")
    return "\n".join(hunks)


def dagster(**kwargs):
    return [{"filename": policy.DAGSTER, "status": "modified", "patch": dagster_patch(**kwargs)}]


def otel(old="0.166.0", new="0.166.1", gateway_old=None):
    def entry(name, before):
        return {"filename": f"{policy.OTEL}/{name}", "status": "modified",
                "patch": f"@@ -1,3 +1,3 @@\n-        image: {OTEL_REPO}:{before}\n+        image: {OTEL_REPO}:{new}"}
    return [entry("daemonset.yaml", old), entry("gateway-deployment.yaml", gateway_old or old)]


def aws_cli(old, new):
    return [{"filename": policy.AWS_CLI_JOB, "status": "modified",
             "patch": f"@@ -58,3 +58,3 @@\n-          image: amazon/aws-cli:{old}\n+          image: amazon/aws-cli:{new}"}]


class WorkloadPolicyTests(unittest.TestCase):
    def test_patch_update_of_each_profile_qualifies_and_reports_the_exact_images(self):
        self.assertEqual(policy.workload_update(dagster()), policy.WorkloadUpdate(
            "dagster", f"{DAGSTER_REPO}:1.13.30{OLD_DIGEST}", f"{DAGSTER_REPO}:1.13.31{NEW_DIGEST}"))
        self.assertEqual(policy.workload_update(otel()), policy.WorkloadUpdate(
            "otel", f"{OTEL_REPO}:0.166.0", f"{OTEL_REPO}:0.166.1"))

    def test_a_minor_or_major_bump_stays_with_a_human(self):
        # otel ships breaking changes in 0.x minors, so 0.165 -> 0.166 must not auto-merge.
        self.assertIsNone(policy.workload_update(otel(old="0.165.0", new="0.166.0", gateway_old="0.165.0")))
        self.assertIsNone(policy.workload_update(dagster(old="1.13.31", new="1.14.0")))
        self.assertIsNone(policy.workload_update(dagster(old="1.13.31", new="2.0.0")))

    def test_downgrades_and_no_ops_do_not_qualify(self):
        self.assertIsNone(policy.workload_update(dagster(old="1.13.31", new="1.13.30")))
        self.assertIsNone(policy.workload_update(dagster(old="1.13.31", new="1.13.31")))

    def test_every_image_line_of_the_profile_must_change_to_the_same_version(self):
        self.assertIsNone(policy.workload_update(dagster(count=2)))
        self.assertIsNone(policy.workload_update(otel(gateway_old="0.166.1")))
        mixed = dagster()
        mixed[0]["patch"] = mixed[0]["patch"].replace("1.13.31" + NEW_DIGEST, "1.13.32" + NEW_DIGEST, 1)
        self.assertIsNone(policy.workload_update(mixed))

    def test_the_digest_format_of_the_profile_is_required_or_forbidden(self):
        self.assertIsNone(policy.workload_update(dagster(old_digest="", new_digest="")))
        self.assertIsNone(policy.workload_update(dagster(new_digest="@sha256:short")))

    def test_any_extra_edited_line_disqualifies_the_update(self):
        extra = dagster()
        extra[0]["patch"] += "\n-    memory: 256Mi\n+    memory: 1Gi"
        self.assertIsNone(policy.workload_update(extra))
        env = otel()
        env[0]["patch"] += "\n+        - name: NEW\n+          value: x"
        self.assertIsNone(policy.workload_update(env))

    def test_other_repositories_files_and_statuses_are_never_matched(self):
        other = dagster()
        other[0]["patch"] = other[0]["patch"].replace(DAGSTER_REPO, "docker.io/evil/dagster-k8s")
        self.assertIsNone(policy.workload_update(other))
        self.assertIsNone(policy.workload_update([{**dagster()[0], "filename": "cluster/base/other.yaml"}]))
        self.assertIsNone(policy.workload_update(dagster() + otel()))
        self.assertIsNone(policy.workload_update([{**dagster()[0], "status": "added"}]))
        self.assertIsNone(policy.workload_update([{**dagster()[0], "patch": None}]))
        self.assertIsNone(policy.workload_update([]))

    def test_aws_cli_accepts_a_minor_release_but_never_a_major_one(self):
        # aws-cli ships routine releases as minors; its isolated S3 smoke test gates them.
        self.assertEqual(policy.workload_update(aws_cli("2.42.5", "2.44.2")),
                         policy.WorkloadUpdate("aws-cli", "amazon/aws-cli:2.42.5", "amazon/aws-cli:2.44.2"))
        self.assertIsNone(policy.workload_update(aws_cli("2.44.2", "3.0.0")))
        self.assertIsNone(policy.workload_update(aws_cli("2.44.2", "2.43.0")))
        self.assertIsNone(policy.workload_update(aws_cli("2.44.2", "2.44.2")))

    def test_aws_cli_must_change_only_its_own_image_line(self):
        other = aws_cli("2.42.5", "2.44.2")
        other[0]["patch"] = other[0]["patch"].replace("amazon/aws-cli", "docker.io/library/busybox")
        self.assertIsNone(policy.workload_update(other))
        extra = aws_cli("2.42.5", "2.44.2")
        extra[0]["patch"] += "\n-          image: amazon/aws-cli:2.42.5\n+          image: amazon/aws-cli:2.44.2"
        self.assertIsNone(policy.workload_update(extra))

    def test_one_profile_file_alone_or_duplicated_does_not_qualify(self):
        self.assertIsNone(policy.workload_update(otel()[:1]))
        self.assertIsNone(policy.workload_update(otel() + otel()[:1]))


if __name__ == "__main__":
    unittest.main()
