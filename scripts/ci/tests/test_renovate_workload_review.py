import copy
import unittest

from scripts.ci import renovate_otel_probe as telemetry
from scripts.ci import renovate_workload_review as review


class ScopeTest(unittest.TestCase):
    def test_dagster_requires_an_exact_patch_and_digest(self):
        repository = "docker.io/dagster/dagster-k8s"
        old = f"{repository}:1.13.30@sha256:" + "a" * 64
        new = f"{repository}:1.13.31@sha256:" + "b" * 64
        self.assertEqual(review.selected_image("dagster", (old, new), repository), new)
        for bad in (new.split("@")[0], new.replace("1.13.31", "1.14.0"), new.replace("docker.io", "example.org")):
            with self.subTest(candidate=bad), self.assertRaises(ValueError):
                review.selected_image("dagster", (old, bad), repository)

    def test_keycloak_import_cli_cannot_change_its_target_version(self):
        repository = "docker.io/adorsys/keycloak-config-cli"
        old = repository + ":6.5.1-26.0.5"
        new = repository + ":6.6.0-26.0.5"
        self.assertEqual(review.selected_image("keycloak", (old, new), repository), new)
        with self.assertRaises(ValueError):
            review.selected_image("keycloak", (old, new.replace("26.0.5", "26.8.2")), repository)

    def test_otel_must_update_both_workloads_and_keep_their_configuration(self):
        data = {}
        for kind, file, names, repository in review.IMAGES["otel"]:
            for key, tag in (("base", "0.165.0"), ("head", "0.166.0")):
                data[key, file] = [{"kind": kind, "spec": {"template": {"spec": {"containers": [{
                    "name": names[0], "image": f"{repository}:{tag}", "args": ["--config=/conf/config.yaml"],
                }]}}}}]
        read = lambda revision, file: data[revision, file]
        self.assertEqual(review.images_for_update("otel", read, "base", "head"),
                         "otel/opentelemetry-collector-contrib:0.166.0")
        kind, file, _, _ = review.IMAGES["otel"][0]
        review.pod(kind, data["head", file])["containers"][0]["args"].append("different")
        with self.assertRaises(ValueError):
            review.images_for_update("otel", read, "base", "head")

    def test_chart_major_is_reportable_only_for_node_exporter(self):
        old = {"spec": {"chart": {"spec": {"version": "5.2.0"}}, "values": {"enabled": True}}}
        new = copy.deepcopy(old)
        new["spec"]["chart"]["spec"]["version"] = "6.0.0"
        self.assertTrue(review.chart_upgrade("node-exporter", old, new))
        with self.assertRaises(ValueError):
            review.chart_upgrade("external-dns", old, new)
        new["spec"]["values"]["enabled"] = False
        with self.assertRaises(ValueError):
            review.chart_upgrade("node-exporter", old, new)

    def test_external_dns_requires_api_dry_run_for_schema_changes_only(self):
        key = ("CustomResourceDefinition", "dnsrecords.externaldns.k8s.io")
        resource = {"spec": {"old": True}}
        replacement = {"spec": {"schema": "changed"}}
        deploy = ("Deployment", "external-dns")
        old = {key: resource, deploy: {"spec": {"unchanged": True}}}
        self.assertEqual(review.compare_charts("external-dns", old, old | {key: replacement}), [replacement])
        with self.assertRaises(ValueError):
            review.compare_charts("external-dns", old, old | {deploy: replacement})
        with self.assertRaises(ValueError):
            review.compare_charts("node-exporter", old, old | {key: replacement})

    def test_telemetry_fixture_has_three_parseable_signals_and_fixed_ids(self):
        signals = telemetry.fixture()
        self.assertEqual(set(signals), {"logs", "metrics", "traces"})
        span = signals["traces"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(len(bytes.fromhex(span["traceId"])), 16)
        self.assertEqual(len(bytes.fromhex(span["spanId"])), 8)
        self.assertLess(int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"]))
