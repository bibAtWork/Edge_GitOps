import copy
import unittest

import yaml

from scripts.ci import keycloak_mfa_flow as mfa


def realm():
    return copy.deepcopy(yaml.safe_load(mfa.REALM.read_text(encoding="utf-8")))


def flow(r, alias):
    return next(f for f in r["authenticationFlows"] if f["alias"] == alias)


def execution(r, alias, authenticator, nth=0):
    return [e for e in flow(r, alias)["authenticationExecutions"]
            if e.get("authenticator") == authenticator][nth]


def has(errors, text):
    return any(text in e for e in errors)


class MfaFlowTests(unittest.TestCase):
    def test_the_repository_realm_conforms(self):
        self.assertEqual(mfa.problems(realm()), [])

    def test_a_group_without_the_role_is_reported(self):
        r = realm()
        next(g for g in r["groups"] if g["name"] == "owner")["realmRoles"] = []
        self.assertTrue(has(mfa.problems(r), "group 'owner' does not grant"))

    def test_a_missing_group_is_reported(self):
        r = realm()
        r["groups"] = [g for g in r["groups"] if g["name"] != "maintainer"]
        self.assertTrue(has(mfa.problems(r), "group 'maintainer' is not declared"))

    def test_an_undeclared_role_is_reported(self):
        r = realm()
        r["roles"]["realm"] = []
        self.assertTrue(has(mfa.problems(r), "is not declared"))

    def test_a_flow_that_is_declared_but_not_bound_is_reported(self):
        r = realm()
        r["browserFlow"] = "browser"
        self.assertTrue(has(mfa.problems(r), "not a flow declared here"))

    def test_a_missing_binding_is_reported(self):
        r = realm()
        del r["browserFlow"]
        self.assertTrue(has(mfa.problems(r), "browserFlow is 'None'"))

    def test_an_alternative_otp_is_reported_because_it_can_be_skipped(self):
        r = realm()
        execution(r, "browser-mfa required otp", "auth-otp-form")["requirement"] = "ALTERNATIVE"
        self.assertTrue(has(mfa.problems(r), "no CONDITIONAL subflow"))

    def test_a_negated_holder_condition_is_reported(self):
        r = realm()
        next(c for c in r["authenticatorConfig"] if c["alias"] == "mfa-required-holder")["config"]["negate"] = "true"
        self.assertTrue(has(mfa.problems(r), "no CONDITIONAL subflow"))

    def test_a_condition_on_another_role_is_reported(self):
        r = realm()
        next(c for c in r["authenticatorConfig"] if c["alias"] == "mfa-required-holder")["config"]["condUserRole"] = "viewer"
        self.assertTrue(has(mfa.problems(r), "no CONDITIONAL subflow"))

    def test_a_disabled_subflow_is_reported(self):
        r = realm()
        for e in flow(r, "browser-mfa forms")["authenticationExecutions"]:
            if e.get("flowAlias") == "browser-mfa required otp":
                e["requirement"] = "DISABLED"
        self.assertTrue(has(mfa.problems(r), "no CONDITIONAL subflow"))

    def test_an_otp_step_placed_before_the_password_is_reported(self):
        r = realm()
        for e in flow(r, "browser-mfa forms")["authenticationExecutions"]:
            if e.get("flowAlias") == "browser-mfa required otp":
                e["priority"] = 1
        self.assertTrue(has(mfa.problems(r), "no CONDITIONAL subflow"))

    def test_a_disabled_forms_flow_is_reported(self):
        r = realm()
        for e in flow(r, "browser-mfa")["authenticationExecutions"]:
            if e.get("flowAlias") == "browser-mfa forms":
                e["requirement"] = "DISABLED"
        self.assertTrue(has(mfa.problems(r), "no CONDITIONAL subflow"))

    def test_an_unverified_authenticator_is_reported(self):
        r = realm()
        execution(r, "browser-mfa required otp", "auth-otp-form")["authenticator"] = "auth-otp-formm"
        self.assertTrue(has(mfa.problems(r), "not verified against Keycloak"))

    def test_a_dangling_subflow_or_config_reference_is_reported(self):
        r = realm()
        execution(r, "browser-mfa required otp", "conditional-user-role")["authenticatorConfig"] = "nope"
        flow(r, "browser-mfa forms")["authenticationExecutions"][1]["flowAlias"] = "gone"
        errors = mfa.problems(r)
        self.assertTrue(has(errors, "undeclared authenticatorConfig"))
        self.assertTrue(has(errors, "undeclared subflow"))


if __name__ == "__main__":
    unittest.main()
