"""Regressions for the source inventory/native Renovate coverage boundary."""
import json
from pathlib import Path
import re
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import renovate_coverage as coverage  # noqa: E402


class RenovateCoverage(unittest.TestCase):
    def test_cnpg_minimal_bookworm_tags_remain_renovate_dependencies(self):
        config = json.loads((Path(__file__).resolve().parents[3] / "renovate.json").read_text())
        manager = next(m for m in config["customManagers"]
                       if "cloudnative-pg/postgresql" in str(m.get("matchStrings")))
        expression = manager["matchStrings"][0].replace("(?<", "(?P<")
        for tag in ("16.15", "16.15-minimal-bookworm", "18.7-minimal-trixie"):
            with self.subTest(tag=tag):
                match = re.search(expression, f"imageName: ghcr.io/cloudnative-pg/postgresql:{tag}")
                self.assertEqual(match.group("currentValue"), tag)
        digest = "sha256:" + "a" * 64
        pinned = re.search(expression, f"imageName: ghcr.io/cloudnative-pg/postgresql:16.15-minimal-bookworm@{digest}")
        self.assertEqual(pinned.group("currentDigest"), digest)

    def test_a_postgresql_major_is_never_proposed_and_patches_keep_their_debian_release(self):
        config = json.loads((Path(__file__).resolve().parents[3] / "renovate.json").read_text())
        rules = [r for r in config["packageRules"]
                 if "ghcr.io/cloudnative-pg/postgresql" in r.get("matchPackageNames", [])]
        self.assertTrue(any(r.get("matchUpdateTypes") == ["major"] and r.get("enabled") is False
                            for r in rules))
        expression = next(r["versioning"] for r in rules if "versioning" in r)
        versioning = re.compile(expression.removeprefix("regex:").replace("(?<", "(?P<"))
        for tag, major, release in (("16.16-minimal-bookworm", "16", "minimal-bookworm"),
                                    ("18.7-minimal-trixie", "18", "minimal-trixie")):
            with self.subTest(tag=tag):
                match = versioning.match(tag)
                self.assertEqual((match.group("major"), match.group("compatibility")), (major, release))
        self.assertIsNone(versioning.match("18.7-standard-trixie"))

    def test_a_client_image_release_is_a_patch_like_the_server_release(self):
        config = json.loads((Path(__file__).resolve().parents[3] / "renovate.json").read_text(encoding="utf-8"))
        expression = next(r["versioning"] for r in config["packageRules"]
                          if "docker.io/library/postgres" in r.get("matchPackageNames", []) and "versioning" in r)
        versioning = re.compile(expression.removeprefix("regex:").replace("(?<", "(?P<"))
        for tag, major, patch in (("17.12-alpine", "17", "12"), ("18.7-alpine", "18", "7")):
            with self.subTest(tag=tag):
                match = versioning.match(tag)
                self.assertEqual((match.group("major"), match.group("patch"), match.group("compatibility")),
                                 (major, patch, "alpine"))

    def test_a_git_repository_tag_is_a_pin_named_by_its_url(self):
        source = ("apiVersion: source.toolkit.fluxcd.io/v1\nkind: GitRepository\nspec:\n"
                  "  url: https://github.com/envoyproxy/gateway{suffix}\n  ref:\n    tag: v1.10.1\n")
        dep = {"manager": "flux", "datasource": "github-tags", "depName": "envoy-gateway",
               "packageName": "envoyproxy/gateway", "currentValue": "v1.10.1"}
        for suffix in ("", ".git"):
            files = {"cluster/base/crds.yaml": source.format(suffix=suffix)}
            pin, = coverage.inventory(files)
            self.assertEqual((pin.name, pin.datasource, pin.value), ("envoyproxy/gateway", "github-tags", "v1.10.1"))
            self.assertEqual(coverage.coverage_errors([pin], {pin.file: [dep]}, files, {}, []), [])
        other = {**dep, "packageName": "envoyproxy/other"}
        self.assertEqual(len(coverage.coverage_errors([pin], {pin.file: [other]}, files, {}, [])), 1)

    def test_a_tag_of_another_git_host_stays_unnamed_and_therefore_reported(self):
        files = {"cluster/base/crds.yaml": "kind: GitRepository\nspec:\n  url: https://git.example.test/a/b\n"
                                           "  ref:\n    tag: v1.0.0\n"}
        pin, = coverage.inventory(files)
        self.assertEqual((pin.name, pin.datasource), ("", ""))

    def setUp(self):
        self.file = "cluster/base/test.yaml"
        self.text = "apiVersion: v1\nkind: Pod\nspec:\n  containers:\n    - image: nginx:1.2.3\n"
        self.files = {self.file: self.text}
        self.pins = coverage.inventory(self.files)
        self.dep = {"manager": "kubernetes", "datasource": "docker", "depName": "nginx",
                    "currentValue": "1.2.3"}

    def errors(self, deps=None, config=None, exceptions=None):
        extracted = {self.file: [self.dep]} if deps is None else deps
        return coverage.coverage_errors(self.pins, extracted, self.files, config or {}, exceptions or [])

    def exception(self, **extra):
        pin = self.pins[0]
        return {"file": pin.file, "field": pin.field, "value": pin.value,
                "reason": "Reviewed manual maintenance", "maintenance": "manual", **extra}

    def test_builtin_image_needs_no_comment(self):
        self.assertEqual(self.errors(), [])

    def test_manager_no_longer_matching_file_fails(self):
        self.assertTrue(self.errors({"cluster/old/path.yaml": [self.dep]}))

    def test_missing_dependency_and_wrong_version_fail(self):
        self.assertTrue(self.errors({}))
        self.dep["currentValue"] = "1.2.4"
        self.assertTrue(self.errors())

    def test_skipped_dependency_is_not_coverage(self):
        for reason in ("unknown-registry", "invalid-value", "unsupported-version"):
            with self.subTest(reason=reason):
                self.dep["skipReason"] = reason
                self.assertTrue(self.errors())

    def test_unconditional_disable_fails(self):
        config = {"packageRules": [{"matchManagers": ["kubernetes"],
                                   "matchPackageNames": ["nginx"], "enabled": False}]}
        self.assertTrue(self.errors(config=config))

    def test_token_required_diagnostic_does_not_hide_valid_extraction(self):
        file = ".github/workflows/test.yml"
        text = "jobs: {test: {steps: [{uses: 'actions/checkout@v7'}]}}"
        pins = coverage.inventory({file: text})
        dep = {"manager": "github-actions", "datasource": "github-tags", "depName": "actions/checkout",
               "currentValue": "v7", "skipReason": "github-token-required"}
        self.assertEqual(coverage.coverage_errors(pins, {file: [dep]}, {file: text}, {}, []), [])

    def test_native_python_requirement_constraint(self):
        file = ".github/renovate-coverage/requirements.txt"
        text = "PyYAML==6.0.3\n"
        pins = coverage.inventory({file: text})
        dep = {"manager": "pip_requirements", "datasource": "pypi", "depName": "PyYAML", "packageName": "pyyaml",
               "currentValue": "==6.0.3", "currentVersion": "6.0.3"}
        self.assertEqual(coverage.coverage_errors(pins, {file: [dep]}, {file: text}, {}, []), [])

    def test_major_only_disable_still_has_maintenance(self):
        config = {"packageRules": [{"matchPackageNames": ["nginx"],
                                   "matchUpdateTypes": ["major"], "enabled": False}]}
        self.assertEqual(self.errors(config=config), [])

    def test_disabling_every_version_update_is_not_maintenance(self):
        rules = [{"matchPackageNames": ["nginx"], "matchUpdateTypes": [kind], "enabled": False}
                 for kind in ("major", "minor", "patch")]
        self.assertTrue(self.errors(config={"packageRules": rules}))

    def test_digest_only_pin_must_allow_digest_updates(self):
        self.files = {self.file: "kind: Pod\nspec: {containers: [{image: 'nginx@sha256:abc'}]}"}
        self.pins = coverage.inventory(self.files)
        self.dep.pop("currentValue")
        self.dep["currentDigest"] = "sha256:abc"
        self.assertEqual(self.errors(), [])
        self.assertTrue(self.errors(config={"packageRules": [{"matchPackageNames": ["nginx"],
            "matchUpdateTypes": ["digest"], "enabled": False}]}))

    def test_ansible_collection_and_node_runtime_pins(self):
        files = {"bootstrap/ansible/requirements.yml": 'collections: [{name: community.general, version: ">=13.0.0"}]',
                 ".github/workflows/test.yml": 'jobs: {test: {steps: [{uses: "actions/setup-node@v6", with: {node-version: "24"}}]}}'}
        pins = coverage.inventory(files)
        self.assertEqual({p.name for p in pins}, {"community.general", "actions/setup-node", "node"})

    def test_a_file_group_may_not_take_a_package_out_of_its_package_group(self):
        package = {"matchPackageNames": ["nginx"], "groupName": "web"}
        file_rule = {"matchFileNames": ["cluster/*.yaml"], "groupName": "app"}
        deps = {self.file: [self.dep]}
        self.assertTrue(coverage.split_groups(deps, {"packageRules": [package, file_rule]}))
        # and the coverage check reports it, so the CI job fails
        self.assertTrue(self.errors(deps, {"packageRules": [package, file_rule]}))
        self.assertEqual(self.errors(deps, {"packageRules": [file_rule, package]}), [])
        # Declared in the other order the package rule wins, which is the intent.
        self.assertEqual(coverage.split_groups(deps, {"packageRules": [file_rule, package]}), [])
        # Leaving the package out of the file rule is the fix, in any order.
        exclusive = {**file_rule, "matchPackageNames": ["!nginx"]}
        self.assertEqual(coverage.split_groups(deps, {"packageRules": [package, exclusive]}), [])
        # An exclusion that names another package leaves the shadowing in place.
        typo = {**file_rule, "matchPackageNames": ["!ngin"]}
        self.assertTrue(coverage.split_groups(deps, {"packageRules": [package, typo]}))
        # A package rule that is itself limited to a file is not a package-wide group.
        scoped = {**package, "matchFileNames": ["cluster/*.yaml"], "groupName": "web-here"}
        self.assertEqual(coverage.split_groups(deps, {"packageRules": [scoped, file_rule]}), [])
        # Other packages in that file stay in the file's group.
        other = {"cluster/a.yaml": [{**self.dep, "depName": "redis"}]}
        self.assertEqual(coverage.split_groups(other, {"packageRules": [package, file_rule]}), [])
        # A rule that names both the package and the file is a deliberate override.
        both = {**file_rule, "matchPackageNames": ["nginx"]}
        self.assertEqual(coverage.split_groups(deps, {"packageRules": [package, both]}), [])

    def test_a_grouping_rule_with_a_selector_the_check_cannot_read_fails_closed(self):
        rule = {"matchPackageNames": ["nginx"], "matchUpdateTypes": ["patch"], "groupName": "web"}
        with self.assertRaises(ValueError):
            coverage.split_groups({"cluster/a.yaml": [self.dep]}, {"packageRules": [rule]})

    def test_the_kuberlr_image_in_the_upgrade_controller_release_stays_in_its_own_group(self):
        # The image is a ConfigMap string in that HelmRelease, read by a custom manager. Its file
        # rule once took it from the kuberlr group, so one update became two pull requests that
        # each failed the check that every occurrence moves together.
        config = json.loads((Path(__file__).resolve().parents[3] / "renovate.json").read_text(encoding="utf-8"))
        release = "cluster/base/infrastructure/15-system-upgrade-controller/operator/helmrelease.yaml"
        gate = "cluster/base/infrastructure/15-system-upgrade-controller/config/upgrade-gate-cronjob.yaml"
        image = {"manager": "custom.regex", "datasource": "docker", "depName": "docker.io/rancher/kuberlr-kubectl",
                 "currentValue": "v9.0.6"}
        chart = {"manager": "flux", "datasource": "helm", "depName": "system-upgrade-controller"}
        deps = {release: [image, chart], gate: [{**image, "manager": "kubernetes"}]}
        self.assertEqual(coverage.split_groups(deps, config), [])

    def test_file_disable_and_later_enable_follow_rule_order(self):
        rule = {"matchFileNames": ["cluster/base/*.yaml"], "enabled": False}
        self.assertTrue(self.errors(config={"packageRules": [rule]}))
        self.assertEqual(self.errors(config={"packageRules": [rule, {"enabled": True}]}), [])

    def test_unknown_disable_selector_fails_closed(self):
        with self.assertRaises(ValueError):
            self.errors(config={"packageRules": [{"matchJsonata": ["true"], "enabled": False}]})

    def test_docker_registry_port_and_digest(self):
        self.files = {self.file: "kind: Pod\nspec: {containers: [{image: 'localhost:5000/app:1.2@sha256:abc'}]}"}
        self.pins = coverage.inventory(self.files)
        self.dep.update(depName="localhost:5000/app", currentValue="1.2", currentDigest="sha256:abc")
        self.assertEqual(self.errors(), [])
        self.assertEqual(coverage.image_parts("localhost:5000/app"), ("localhost:5000/app", "", ""))

    def test_unpinned_image_fails(self):
        self.files = {self.file: "kind: Pod\nspec: {containers: [{image: nginx}]}"}
        self.pins = coverage.inventory(self.files)
        self.dep.pop("currentValue")
        self.assertTrue(self.errors())

    def test_kustomize_transform_covers_only_its_declared_untagged_resources(self):
        image = "ghcr.io/example/app"
        digest = "sha256:" + "a" * 64
        directory = "cluster/base/applications/example/"
        kustomization = directory + "kustomization.yaml"
        workload = directory + "workload.yaml"
        unlisted = directory + "unlisted.yaml"
        files = {
            kustomization: ("resources:\n- workload.yaml\nimages:\n- name: " + image
                            + "\n  newTag: v1.2.3@" + digest + "\n"),
            workload: "kind: Pod\nspec: {containers: [{image: " + image + "}]}\n",
            unlisted: "kind: Pod\nspec: {containers: [{image: " + image + "}]}\n",
        }
        dep = {"manager": "kustomize", "datasource": "docker", "depName": image,
               "currentValue": "v1.2.3", "currentDigest": digest}
        pins = coverage.inventory(files)
        errors = coverage.coverage_errors(pins, {kustomization: [dep]}, files, {}, [])
        self.assertEqual(len(errors), 1)
        self.assertIn(unlisted, errors[0])
        files.pop(unlisted)
        pins = coverage.inventory(files)
        self.assertEqual(coverage.coverage_errors(pins, {kustomization: [dep]}, files, {}, []), [])
        self.assertTrue(coverage.coverage_errors(pins, {kustomization: [{**dep, "currentDigest": "sha256:wrong"}]}, files, {}, []))

    def test_init_containers_lists_and_multi_document_images_are_inventoried(self):
        text = "kind: Pod\nspec: {initContainers: [{image: 'busybox:1.2'}]}\n---\nkind: Job\nspec: {image: 'nginx:1.3'}"
        pins = coverage.inventory({self.file: text})
        self.assertEqual([p.value for p in pins], ["busybox:1.2", "nginx:1.3"])
        self.assertEqual([p.line for p in pins], [2, 5])

    def test_chart_version_and_split_image_values_keep_string_spelling(self):
        text = "kind: HelmRelease\nspec:\n  chart:\n    spec: {chart: app, version: 16.10}\n  values:\n    engine: {registry: quay.io, repository: example/engine, tag: 16.10}\n"
        pins = coverage.inventory({self.file: text})
        self.assertEqual([p.value for p in pins], ["16.10", "16.10"])
        deps = [{"manager": "flux", "datasource": "helm", "depName": "app", "currentValue": "16.10"},
                {"manager": "flux", "datasource": "docker", "depName": "quay.io/example/engine", "currentValue": "16.10"}]
        self.assertEqual(coverage.coverage_errors(pins, {self.file: deps}, {self.file: text}, {}, []), [])

    def test_unknown_chart_registry_fails(self):
        text = "kind: HelmRelease\nspec: {chart: {spec: {chart: app, version: 1.2.3}}}"
        pins = coverage.inventory({self.file: text})
        dep = {"manager": "flux", "datasource": "helm", "depName": "app", "currentValue": "1.2.3",
               "skipReason": "unknown-registry"}
        self.assertTrue(coverage.coverage_errors(pins, {self.file: [dep]}, {self.file: text}, {}, []))

    def test_oci_helm_chart_is_covered_by_flux_docker_datasource(self):
        pin = coverage.Pin(self.file, "spec.chart.spec.version", 1, "1.2.3", "app", "helm")
        dep = {"manager": "flux", "datasource": "docker", "depName": "ghcr.io/example/charts/app",
               "currentValue": "1.2.3"}
        self.assertTrue(coverage.covers(pin, dep, "", {}))

    def test_custom_pin_needs_native_replacement_span(self):
        text = "kind: Cluster\nspec:\n  imageName: ghcr.io/example/postgres:16.10\n"
        pins = coverage.inventory({self.file: text})
        dep = {"manager": "regex", "datasource": "docker", "depName": "ghcr.io/example/postgres",
               "currentValue": "16.10", "replaceString": "imageName: ghcr.io/example/postgres:16.10"}
        self.assertEqual(coverage.coverage_errors(pins, {self.file: [dep]}, {self.file: text}, {}, []), [])
        dep["replaceString"] = "other: 16.10"
        self.assertTrue(coverage.coverage_errors(pins, {self.file: [dep]}, {self.file: text}, {}, []))

    def test_custom_comment_alone_does_not_prove_coverage(self):
        text = "# renovate: datasource=docker depName=example/app\nkind: HelmRelease\nspec: {values: {image: {tag: v1.2.3}}}\n"
        pins = coverage.inventory({self.file: text})
        self.assertTrue(coverage.coverage_errors(pins, {}, {self.file: text}, {}, []))

    def test_same_version_in_another_custom_field_is_not_coverage(self):
        text = "first_version: 1.2.3\nsecond_version: 1.2.3\n"
        pins = coverage.inventory({self.file: text})
        dep = {"manager": "regex", "datasource": "github-releases", "depName": "example/first",
               "currentValue": "1.2.3", "replaceString": "first_version: 1.2.3"}
        errors = coverage.coverage_errors(pins, {self.file: [dep]}, {self.file: text}, {}, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("second_version", errors[0])

    def test_embedded_talos_manifest_image_and_cli_version(self):
        text = textwrap.dedent("""\
            kind: MachineConfig
            contents: |
              apiVersion: batch/v1
              kind: Job
              spec:
                image: quay.io/cilium/cilium-cli:v1.2.3
                args: [--version=v1.2.4]
            """)
        pins = coverage.inventory({self.file: text})
        self.assertEqual([p.value for p in pins], ["quay.io/cilium/cilium-cli:v1.2.3", "v1.2.4"])
        self.assertEqual([p.line for p in pins], [6, 7])

    def test_flux_generated_bundle_tracks_release_instead_of_individual_images(self):
        text = "# Flux Version: v2.9.6\n# Components: source-controller\nkind: Deployment\nspec: {image: 'ghcr.io/fluxcd/source-controller:v1.9.6'}"
        pins = coverage.inventory({self.file: text})
        self.assertEqual(len(pins), 1)
        self.assertEqual(pins[0].name, "fluxcd/flux2")

    def test_crd_schema_and_metadata_are_not_dependency_pins(self):
        text = "kind: CustomResourceDefinition\nspec: {version: v1, image: {type: string}, tag: {type: string}}\n---\nkind: ConfigMap\nmetadata: {tag: config}\n"
        self.assertEqual(coverage.inventory({self.file: text}), [])

    def test_workflow_actions_sha_tools_urls_and_pip_installs(self):
        file = ".github/workflows/test.yml"
        text = "jobs:\n  test:\n    steps:\n      - uses: example/action@abc123\n      - run: |\n          VERSION=v1.2.3\n          VERSION=v2.3.4\n          curl https://get.helm.sh/helm-v4.3.0-linux-amd64.tar.gz\n          pip install --quiet pyyaml==6.0.3\n"
        pins = coverage.inventory({file: text})
        self.assertEqual([p.value for p in pins], ["abc123", "v1.2.3", "v2.3.4", "v4.3.0", "6.0.3"])
        self.assertEqual(len({p.field for p in pins}), len(pins))

    def test_versions_env_and_ansible_tools(self):
        pins = coverage.inventory({"cluster/config/versions.env": "TALOS_VERSION=v1.2.3\nKUBERNETES_VERSION=v2.3.4\n",
                                   "bootstrap/ansible/all.yml": 'tool_version: "1.2.3"\n'})
        self.assertEqual([p.value for p in pins], ["1.2.3", "v1.2.3", "v2.3.4"])

    def test_native_extraction_log_is_required(self):
        for log in ("", '{"msg":"Repository finished","level":30}', "not json"):
            with self.subTest(log=log), self.assertRaises(ValueError):
                coverage.extracted_packages(log)

    def test_native_errors_or_empty_extraction_fail(self):
        for payload in ({"msg": "failure", "level": 50}, {"msg": "Extracted dependencies", "packageFiles": {}}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                coverage.extracted_packages(json.dumps(payload))

    def test_native_log_maps_manager_and_file(self):
        payload = {"msg": "Extracted dependencies", "level": 30,
                   "packageFiles": {"kubernetes": [{"packageFile": self.file, "deps": [self.dep]}]}}
        self.assertEqual(coverage.extracted_packages(json.dumps(payload)), {self.file: [self.dep]})

    def test_exception_must_be_exact_current_and_reasoned(self):
        self.assertEqual(self.errors({}, exceptions=[self.exception()]), [])
        for extra in ({"value": "nginx:old"}, {"reason": ""}, {"field": "deleted.field"}, {"maintenance": ""}):
            with self.subTest(extra=extra):
                self.assertTrue(self.errors({}, exceptions=[self.exception(**extra)]))

    def test_derived_exception_needs_covered_source(self):
        exception = self.exception(source={"file": self.file, "field": "missing_version"})
        self.assertTrue(self.errors({}, exceptions=[exception]))

    def test_duplicate_exceptions_fail(self):
        self.assertTrue(self.errors({}, exceptions=[self.exception(), self.exception()]))

    def test_parse_failure_is_not_silently_skipped(self):
        with self.assertRaises(Exception):
            coverage.inventory({self.file: "kind: [broken"})

    def test_scope_includes_new_application_paths_and_yml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "cluster/base/applications/new/deferred/workload.yml"
            path.parent.mkdir(parents=True)
            path.write_text(self.text, encoding="utf-8")
            self.assertEqual(len(coverage.inventory(coverage.source_files(root))), 1)


    def test_every_secret_the_config_names_gets_a_stand_in(self):
        text = '{"hostRules": [{"password": "{{ secrets.A_TOKEN }}"}, {"token": "{{secrets.B}}"}]}'
        self.assertEqual(set(coverage.placeholder_secrets(text)), {"A_TOKEN", "B"})

    def test_the_committed_config_has_no_secret_without_a_stand_in(self):
        text = (Path(__file__).resolve().parents[3] / "renovate.json").read_text(encoding="utf-8")
        self.assertEqual(text.count("secrets."), len(coverage.placeholder_secrets(text)))


if __name__ == "__main__":
    unittest.main()
