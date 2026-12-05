import unittest

from scripts.ci.check_vmstack_operator_crds import VMESTIMATOR, check_rendered_crds


DEPLOYMENT = "vmstack-victoria-metrics-operator"


def rendered_operator(tag):
    return {
        ("Deployment", DEPLOYMENT): {"spec": {"template": {"spec": {"containers": [
            {"name": "operator", "image": f"victoriametrics/operator:v{tag}"},
        ]}}}},
    }


class VMStackOperatorCRDs(unittest.TestCase):
    def test_existing_operator_works_without_estimator(self):
        check_rendered_crds(DEPLOYMENT, rendered_operator("0.75.2"))

    def test_operator_with_estimator_controller_requires_its_crd(self):
        objects = rendered_operator("0.76.0")
        with self.assertRaisesRegex(ValueError, "requires vmestimators"):
            check_rendered_crds(DEPLOYMENT, objects)
        objects[VMESTIMATOR] = {}
        check_rendered_crds(DEPLOYMENT, objects)

    def test_missing_operator_fails_the_check(self):
        with self.assertRaisesRegex(ValueError, "missing the operator container"):
            check_rendered_crds(DEPLOYMENT, {})
