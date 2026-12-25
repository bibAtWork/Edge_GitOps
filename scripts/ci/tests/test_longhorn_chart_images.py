"""The Longhorn image check: how far images may run ahead of the chart, and never behind it."""
import copy
import json
from pathlib import Path
import re
import sys
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_longhorn_chart_images as check  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]

CHART = {
    "longhorn": {c: {"repository": f"longhornio/longhorn-{c}", "tag": "v1.13.1"} for c in check.RELEASE_IMAGES},
    "csi": {c: {"repository": f"longhornio/csi-{c}", "tag": "v4.13.1-20261210"} for c in check.SIDECAR_IMAGES},
}


def pinned(**changes):
    """The chart defaults with `group.component=tag` replaced."""
    result = copy.deepcopy(CHART)
    for key, tag in changes.items():
        group, component = key.split("__")
        result[group][component]["tag"] = tag
    return result


class SidecarsAreMaintainedSeparately(unittest.TestCase):
    def test_pins_equal_to_the_chart_pass(self):
        self.assertEqual(check.mismatches(pinned(), CHART), [])

    def test_a_newer_rebuild_of_the_same_release_passes(self):
        self.assertEqual(check.mismatches(pinned(csi__attacher="v4.13.1-20270105"), CHART), [])

    def test_a_patch_release_ahead_of_the_chart_passes_whatever_its_rebuild(self):
        self.assertEqual(check.mismatches(pinned(csi__resizer="v4.13.2-20260101"), CHART), [])

    def test_an_older_rebuild_is_refused(self):
        errors = check.mismatches(pinned(csi__attacher="v4.13.1-20261101"), CHART)
        self.assertEqual(len(errors), 1)
        self.assertIn("image.csi.attacher.tag", errors[0])
        self.assertIn("older", errors[0])

    def test_the_plain_upstream_tag_is_older_than_the_chart_rebuild(self):
        # What Renovate pinned in the update that stalled for fifteen days.
        errors = check.mismatches(pinned(csi__snapshotter="v4.13.1"), CHART)
        self.assertEqual(len(errors), 1)
        self.assertIn("older", errors[0])

    def test_an_older_patch_release_is_refused(self):
        self.assertEqual(len(check.mismatches(pinned(csi__provisioner="v4.13.0-20270101"), CHART)), 1)

    def test_a_newer_minor_of_a_sidecar_passes(self):
        for tag in ("v4.14.0", "v4.14.0-20270101"):
            with self.subTest(tag=tag):
                self.assertEqual(check.mismatches(pinned(csi__livenessProbe=tag), CHART), [])

    def test_another_major_of_a_sidecar_is_refused_even_when_newer(self):
        for tag in ("v5.0.0-20270101", "v3.99.9-20270101"):
            with self.subTest(tag=tag):
                errors = check.mismatches(pinned(csi__livenessProbe=tag), CHART)
                self.assertEqual(len(errors), 1)
                self.assertIn("major", errors[0])

    def test_an_older_minor_of_a_sidecar_is_refused(self):
        errors = check.mismatches(pinned(csi__livenessProbe="v4.12.9-20270101"), CHART)
        self.assertEqual(len(errors), 1)
        self.assertIn("older", errors[0])

    def test_a_tag_that_cannot_be_ordered_is_refused_not_guessed_at(self):
        for tag in ("latest", "v4.13", "4.13.1-20261210", "v4.13.1-rc1", ""):
            with self.subTest(tag=tag):
                errors = check.mismatches(pinned(csi__resizer=tag), CHART)
                self.assertEqual(len(errors), 1)
                self.assertIn("cannot order", errors[0])

    def test_a_missing_sidecar_pin_is_refused(self):
        stripped = pinned()
        del stripped["csi"]["attacher"]
        errors = check.mismatches(stripped, CHART)
        self.assertTrue(errors)
        self.assertTrue(all("attacher" in e for e in errors))

    def test_a_sidecar_from_another_repository_is_refused(self):
        moved = pinned()
        moved["csi"]["attacher"]["repository"] = "registry.k8s.io/sig-storage/csi-attacher"
        errors = check.mismatches(moved, CHART)
        self.assertEqual(len(errors), 1)
        self.assertIn("repository", errors[0])

    def test_a_chart_default_that_cannot_be_ordered_is_reported(self):
        odd = copy.deepcopy(CHART)
        odd["csi"]["attacher"]["tag"] = "latest"
        self.assertEqual(len(check.mismatches(pinned(), odd)), 1)


def release(tag):
    """The chart defaults with all four release images at `tag`."""
    return pinned(**{f"longhorn__{component}": tag for component in check.RELEASE_IMAGES})


class ReleaseImagesStayOnTheChartsMinor(unittest.TestCase):
    def test_a_newer_patch_of_the_whole_release_passes(self):
        self.assertEqual(check.mismatches(release("v1.13.2"), CHART), [])

    def test_one_release_image_alone_ahead_is_version_skew(self):
        errors = check.mismatches(pinned(longhorn__manager="v1.13.2"), CHART)
        self.assertEqual(len(errors), 1)
        self.assertIn("one release", errors[0])

    def test_another_minor_or_major_needs_the_chart(self):
        for tag in ("v1.14.0", "v2.0.0", "v1.12.9"):
            with self.subTest(tag=tag):
                errors = check.mismatches(release(tag), CHART)
                self.assertEqual(len(errors), 4)
                self.assertTrue(all("minor or major" in e for e in errors))

    def test_an_older_patch_is_refused(self):
        errors = check.mismatches(release("v1.13.0"), CHART)
        self.assertEqual(len(errors), 4)
        self.assertTrue(all("older" in e for e in errors))

    def test_an_unorderable_release_tag_is_refused(self):
        errors = check.mismatches(release("latest"), CHART)
        self.assertEqual(len(errors), 4)
        self.assertTrue(all("cannot order" in e for e in errors))

    def test_every_release_image_is_checked(self):
        for component in check.RELEASE_IMAGES:
            with self.subTest(component=component):
                errors = check.mismatches(pinned(**{f"longhorn__{component}": "v9.9.9"}), CHART)
                self.assertEqual(len(errors), 1)
                self.assertIn(component, errors[0])

    def test_a_release_image_from_another_repository_is_refused(self):
        moved = pinned()
        moved["longhorn"]["engine"]["repository"] = "example/longhorn-engine"
        errors = check.mismatches(moved, CHART)
        self.assertEqual(len(errors), 1)
        self.assertIn("repository", errors[0])

    def test_a_missing_release_pin_is_refused(self):
        stripped = pinned()
        del stripped["longhorn"]["shareManager"]
        self.assertEqual(len(check.mismatches(stripped, CHART)), 2)


class RenovateKeepsTheSidecarsCurrent(unittest.TestCase):
    """The pins above only stay current if Renovate can order and bound the dated tags."""

    @classmethod
    def setUpClass(cls):
        cls.config = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
        release = (ROOT / "cluster/base/infrastructure/32-longhorn/helmrelease.yaml")
        cls.values = next(d for d in yaml.safe_load_all(release.read_text(encoding="utf-8"))
                          if d.get("kind") == "HelmRelease")["spec"]["values"]

    def sidecar_rule(self):
        rules = [r for r in self.config["packageRules"] if "versioning" in r
                 and any("longhornio" in str(n) for n in r.get("matchPackageNames", []))]
        self.assertEqual(len(rules), 1, "exactly one rule must give the sidecars their versioning")
        return rules[0]

    def test_the_sidecar_versioning_is_the_expression_the_guard_uses(self):
        declared = self.sidecar_rule()["versioning"]
        self.assertTrue(declared.startswith("regex:"))
        self.assertEqual(declared[len("regex:"):].replace("(?<", "(?P<"), check.SIDECAR_TAG.pattern)

    def test_the_sidecar_rule_names_all_six_sidecars_and_no_release_image(self):
        rule = self.sidecar_rule()
        patterns = [re.compile(n[1:-1].replace("(?<", "(?P<")) for n in rule["matchPackageNames"]
                    if n.startswith("/") and n.endswith("/")]
        self.assertTrue(patterns, "the rule must match by pattern")
        for group, wanted in (("csi", True), ("longhorn", False)):
            for component, image in self.values["image"][group].items():
                if not isinstance(image, dict) or "repository" not in image:
                    continue
                with self.subTest(image=image["repository"]):
                    names = (image["repository"], "docker.io/" + image["repository"])
                    self.assertEqual(any(p.search(n) for p in patterns for n in names), wanted)

    def test_the_sidecar_rule_keeps_only_major_steps_out(self):
        # A rule that also limits update types cannot carry the versioning: Renovate needs the
        # versioning to classify an update, so the limit is a second rule with the same names.
        names = self.sidecar_rule()["matchPackageNames"]
        limits = [r for r in self.config["packageRules"]
                  if r.get("matchPackageNames") == names and r.get("matchUpdateTypes")]
        self.assertEqual(len(limits), 1)
        self.assertEqual(limits[0]["matchUpdateTypes"], ["major"])
        self.assertIs(limits[0]["enabled"], False)
        self.assertNotIn("versioning", limits[0])

    def test_every_pinned_sidecar_tag_is_one_the_versioning_can_order(self):
        for component in check.SIDECAR_IMAGES:
            tag = self.values["image"]["csi"][component]["tag"]
            with self.subTest(component=component):
                self.assertIsNotNone(check._sidecar(tag), tag)

    def test_the_tag_pattern_reads_plain_and_dated_tags_alike(self):
        manager = next(m for m in self.config["customManagers"] if "longhornio" in str(m.get("matchStrings")))
        pattern = manager["matchStrings"][0]
        self.assertNotRegex(pattern, r"\(\?[!=]|\(\?<[!=]")  # Renovate validates with RE2: no lookaround
        found = re.compile(pattern.replace("(?<", "(?P<"))
        text = ("repository: longhornio/longhorn-manager\n  tag: v1.13.1\n"
                "repository: longhornio/csi-attacher\n  tag: v4.13.1-20261210\n"
                "repository: longhornio/csi-resizer\n  tag: v2.3.1-20261210 # comment\n"
                "repository: longhornio/livenessprobe\r\n  tag: v2.20.1-20261210\r\n")
        self.assertEqual([m["currentValue"] for m in found.finditer(text)],
                         ["v1.13.1", "v4.13.1-20261210", "v2.3.1-20261210", "v2.20.1-20261210"])
        self.assertEqual([m["currentValue"] for m in found.finditer("repository: longhornio/csi-attacher\n  tag: v4.13.1-rc1\n")], [])

    def test_the_real_pins_satisfy_the_guard_against_themselves(self):
        # The check against the real chart runs in CI where helm exists; here the pins must at least
        # be well-formed and from the repositories the guard expects.
        for component in check.RELEASE_IMAGES:
            self.assertTrue(self.values["image"]["longhorn"][component]["repository"].startswith("longhornio/"))
        for component in check.SIDECAR_IMAGES:
            self.assertTrue(self.values["image"]["csi"][component]["repository"].startswith("longhornio/"))


if __name__ == "__main__":
    unittest.main()
