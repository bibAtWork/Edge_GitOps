import copy
import sys
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from scripts.ci import renovate_otel_probe as telemetry
from scripts.ci import renovate_smoke as smoke
from scripts.ci import renovate_workload_review as review


class ScopeTest(unittest.TestCase):
    def test_dagster_requires_a_digest_and_stays_in_its_major(self):
        repository = "docker.io/dagster/dagster-k8s"
        old = f"{repository}:1.13.30@sha256:" + "a" * 64
        new = f"{repository}:1.13.31@sha256:" + "b" * 64
        self.assertEqual(review.selected_image("dagster", (old, new), repository), new)
        minor = new.replace("1.13.31", "1.14.0")
        self.assertEqual(review.selected_image("dagster", (old, minor), repository), minor)
        for bad in (new.split("@")[0], new.replace("1.13.31", "2.0.0"), new.replace("1.13.31", "1.12.9"),
                    new.replace("docker.io", "example.org")):
            with self.subTest(candidate=bad), self.assertRaises(ValueError):
                review.selected_image("dagster", (old, bad), repository)

    def test_dagster_runs_the_candidate_on_the_schema_of_the_deployed_release(self):
        deployed = "docker.io/dagster/dagster-k8s:1.13.35@sha256:" + "a" * 64
        read_at = lambda revision, file: [{"kind": "Deployment", "spec": {"template": {"spec": {
            "containers": [{"image": deployed if revision == "base" else "candidate"}]}}}}]
        fixture = smoke.fixture("dagster", "base", read_at)
        self.assertEqual(fixture("previous"), deployed)
        runs = []

        class Box:
            network, containers = "n", []

            def file(self, name, _):
                return name

            def run(self, image, *arguments, **options):
                runs.append((image, options["env"]["DAGSTER_POSTGRES_URL"]))

        with patch.object(smoke, "docker"):
            smoke.dagster(Box(), "candidate", fixture)
        self.assertEqual([image for image, _ in runs], [deployed, "candidate"])
        self.assertEqual(len({database for _, database in runs}), 1)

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

    def chart(self, version="5.2.0", enabled=True):
        return {"spec": {"chart": {"spec": {"version": version}}, "values": {"enabled": enabled}}}

    def test_a_chart_update_of_any_size_is_a_version_only_update(self):
        for version in ("5.2.1", "5.3.0", "6.0.0", "11.0.0"):
            with self.subTest(version):
                self.assertTrue(review.chart_upgrade(self.chart(), self.chart(version)))
        self.assertFalse(review.chart_upgrade(self.chart(), self.chart("6.0.0", enabled=False)))
        for version in ("5.2.0", "4.9.9"):
            with self.subTest(version), self.assertRaisesRegex(ValueError, "forward"):
                review.chart_upgrade(self.chart(), self.chart(version))

    def test_external_dns_requires_api_dry_run_for_schema_changes_only(self):
        key = ("CustomResourceDefinition", "dnsrecords.externaldns.k8s.io")
        resource = {"spec": {"old": True}}
        replacement = {"spec": {"schema": "changed"}}
        deploy = ("Deployment", "external-dns")
        old = {key: resource, deploy: {"spec": {"unchanged": True}}}
        self.assertEqual(review.compare_charts("external-dns", old, old | {key: replacement}), [replacement])
        self.assertIsNone(review.compare_charts("external-dns", old, old | {deploy: replacement}))
        self.assertIsNone(review.compare_charts("node-exporter", old, old | {key: replacement}))
        self.assertIsNone(review.compare_charts("external-dns", old, {key: resource}))

    def test_only_an_equivalent_chart_update_is_attested(self):
        renders = {"5.2.0": {("Service", "zot"): {"port": 1}}, "6.0.0": {("Service", "zot"): {"port": 1}},
                   "7.0.0": {("Service", "zot"): {"port": 2}}}
        render = lambda release, *_: renders[review.chart_version(release)]

        def attest(proposed):
            with patch.object(review, "render_chart", render):
                return review.chart_equivalence("zot", self.chart(), proposed, "https://charts.invalid",
                                                "v1.37.0", None)

        self.assertEqual(attest(self.chart("6.0.0")), [])
        self.assertIsNone(attest(self.chart("7.0.0")))
        self.assertIsNone(attest(self.chart("6.0.0", enabled=False)))

    def run_main(self, proposed, render_port, *extra):
        releases = {"a" * 40: self.chart(), "b" * 40: proposed}

        def git(*command):
            if "--name-only" in command:
                return review.CHARTS["zot"][0]
            return "KUBERNETES_VERSION=v1.37.2\n"

        render = lambda release, *_: {("Service", "zot"): {
            "port": 1 if review.chart_version(release) == "5.2.0" else render_port}}
        argv = ["review", "--base", "a" * 40, "--head", "b" * 40, *extra]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), patch.object(review, "run", git), \
                patch.object(review, "read_at", lambda revision, _: [releases[revision]]), \
                patch.object(review, "render_chart", render), redirect_stdout(out), redirect_stderr(err):
            code = review.main()
        return code, out.getvalue().strip(), err.getvalue()

    def test_a_chart_update_that_changes_the_render_is_not_held(self):
        for proposed, port in ((self.chart("5.3.0"), 2), (self.chart("6.0.0"), 2),
                               (self.chart("5.3.0", enabled=False), 1)):
            for extra in (("--identify",), ()):
                with self.subTest(chart=review.chart_version(proposed), extra=extra):
                    code, out, err = self.run_main(proposed, port, *extra)
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("Nothing to attest", err)

    def test_an_equivalent_chart_major_is_attested_and_a_downgrade_is_held(self):
        self.assertEqual(self.run_main(self.chart("6.0.0"), 1, "--identify")[:2], (0, "zot"))
        code, out, _ = self.run_main(self.chart("6.0.0"), 1)
        self.assertEqual(code, 0)
        self.assertIn("Preflight passed: zot 6.0.0", out)
        code, out, _ = self.run_main(self.chart("5.1.0"), 1)
        self.assertEqual(code, 1)
        self.assertIn("Review held", out)

    def release(self, tag="v2.1.23", chart="0.2.2"):
        return {"spec": {"chart": {"spec": {"chart": "zot", "version": chart}},
                         "values": {"image": {"repository": "ghcr.io/project-zot/zot-linux-amd64", "tag": tag}}}}

    def test_a_chart_workload_takes_a_pr_that_only_moves_the_image(self):
        self.assertEqual(review.image_update(self.release(), self.release("v2.1.24")), ("v2.1.23", "v2.1.24"))
        self.assertEqual(review.image_update(self.release(), self.release("v2.2.0")), ("v2.1.23", "v2.2.0"))

    def test_an_image_update_stays_forward_in_its_major_and_alone(self):
        for tag in ("v3.0.0", "v2.1.22", "v2.1.23", "2.1.24", "v2.1", "latest", "v2.1.24-rc1"):
            with self.subTest(tag), self.assertRaises(ValueError):
                review.image_update(self.release(), self.release(tag))
        more = self.release("v2.1.24")
        more["spec"]["values"]["replicaCount"] = 2
        with self.assertRaisesRegex(ValueError, "more than the image tag"):
            review.image_update(self.release(), more)

    def test_the_image_review_judges_the_image_and_its_renders_not_the_chart_version(self):
        render = lambda release, *_: self.rendered(release["spec"]["values"]["image"]["tag"])
        for chart in ("0.2.2", "7.0.0"):
            arguments = (self.release(chart=chart), self.release("v2.1.24", chart=chart),
                         "https://charts.invalid", "v1.37.0", None)
            with self.subTest(chart), patch.object(review, "render_chart", render):
                self.assertEqual(review.review_image_update(*arguments), "image v2.1.23 -> v2.1.24")
        arguments = (self.release(), self.release("v2.1.24"), "https://charts.invalid", "v1.37.0", None)
        with patch.object(review, "render_chart", lambda release, *_: self.rendered(
                release["spec"]["values"]["image"]["tag"], args=[release["spec"]["values"]["image"]["tag"]])), \
                self.assertRaisesRegex(ValueError, "more than the image"):
            review.review_image_update(*arguments)

    def rendered(self, tag, sidecar="docker.io/library/busybox:v2.1.23", args=()):
        return {("StatefulSet", "zot"): {"spec": {"template": {"spec": {"containers": [
            {"image": f"ghcr.io/project-zot/zot-linux-amd64:{tag}", "args": list(args)},
            {"image": sidecar},
        ]}}}}}

    def compare(self, proposed, previous=None):
        review.compare_image_renders(previous or self.rendered("v2.1.23"), proposed,
                                     "ghcr.io/project-zot/zot-linux-amd64", "v2.1.23", "v2.1.24")

    def test_the_renders_may_differ_in_that_image_only(self):
        self.compare(self.rendered("v2.1.24"))
        for name, proposed in (
                ("another argument", self.rendered("v2.1.24", args=["--new"])),
                ("another image with the same tag", self.rendered("v2.1.24", "docker.io/library/busybox:v2.1.24")),
                ("the image did not move", self.rendered("v2.1.23")),
                ("an extra object", self.rendered("v2.1.24") | {("ConfigMap", "zot"): {}})):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "more than the image"):
                self.compare(proposed)

    def test_an_image_the_chart_never_renders_proves_nothing(self):
        other = self.rendered("v2.0.0")
        with self.assertRaisesRegex(ValueError, "does not render"):
            self.compare(other, other)

    def test_a_registry_prefix_in_the_render_still_matches_the_repository(self):
        old = {("DaemonSet", "node-exporter"): {"image": "quay.io/prometheus/node-exporter:v1.13.0"}}
        new = {("DaemonSet", "node-exporter"): {"image": "quay.io/prometheus/node-exporter:v1.13.1"}}
        review.compare_image_renders(old, new, "prometheus/node-exporter", "v1.13.0", "v1.13.1")

    def bootstrap_job(self, cli="2.44.7", busybox="1.38", args=("-c",)):
        return [{"kind": "Job", "spec": {"template": {"spec": {
            "initContainers": [{"name": "wait", "image": f"docker.io/library/busybox:{busybox}"}],
            "containers": [{"name": "create-buckets", "image": f"amazon/aws-cli:{cli}", "args": list(args)}],
        }}}}]

    def job_read(self, **head):
        return lambda revision, _: self.bootstrap_job(**(head if revision == "head" else {}))

    def test_another_image_in_a_profile_file_needs_no_profile_test(self):
        read = self.job_read(busybox="1.39")
        self.assertIsNone(review.images_for_update("aws-cli", read, "base", "head"))
        self.assertTrue(review.nothing_to_test("aws-cli", read, "base", "head"))

    def test_the_profile_image_is_still_tested_when_another_moves_with_it(self):
        read = self.job_read(cli="2.45.0", busybox="1.39")
        self.assertEqual(review.images_for_update("aws-cli", read, "base", "head"), "amazon/aws-cli:2.45.0")
        self.assertFalse(review.nothing_to_test("aws-cli", read, "base", "head"))

    def test_anything_else_in_a_profile_file_is_still_held(self):
        for name, head in (("a major of the other image", {"busybox": "2.0"}),
                           ("the other image going back", {"busybox": "1.37"}),
                           ("an edited argument", {"args": ("-x",)}),
                           ("an edited argument beside an image", {"busybox": "1.39", "args": ("-x",)}),
                           ("nothing that is an image", {})):
            with self.subTest(name):
                read = self.job_read(**head)
                self.assertFalse(review.nothing_to_test("aws-cli", read, "base", "head"))
                with self.assertRaises(ValueError):
                    review.images_for_update("aws-cli", read, "base", "head")

    def test_an_image_moves_forward_only_as_the_same_image(self):
        digest = "@sha256:" + "a" * 64
        self.assertTrue(review.forward_same_major("busybox:1.38", "busybox:1.38.1"))
        self.assertTrue(review.forward_same_major("x/y:1.2.3-alpine" + digest, "x/y:1.2.4-alpine" + digest))
        for before, after in (("busybox:1.38", "alpine:1.39"), ("x/y:1.2.3-alpine", "x/y:1.2.4-slim"),
                              ("x/y:1.2.3" + digest, "x/y:1.2.4"), ("x/y:latest", "x/y:1.2.4"),
                              ("x/y:1.2.3", "x/y:2.0.0"), ("x/y:1.2.3", "x/y:1.2.3")):
            with self.subTest(before=before, after=after):
                self.assertFalse(review.forward_same_major(before, after))

    def test_telemetry_fixture_has_three_parseable_signals_and_fixed_ids(self):
        signals = telemetry.fixture()
        self.assertEqual(set(signals), {"logs", "metrics", "traces"})
        span = signals["traces"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(len(bytes.fromhex(span["traceId"])), 16)
        self.assertEqual(len(bytes.fromhex(span["spanId"])), 8)
        self.assertLess(int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"]))
