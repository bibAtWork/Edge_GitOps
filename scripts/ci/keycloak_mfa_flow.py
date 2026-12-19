#!/usr/bin/env python3
"""Check that the owner and maintainer groups cannot sign in with a password alone.

Static, over realm-config/homelab.yaml. It cannot prove Keycloak behaves; it proves
the declared pieces still fit together, because each way they can stop doing so is
silent: a group loses the role, the flow is renamed and the binding left on the old
one, the OTP step is made ALTERNATIVE (which a user can skip), or the role condition
is negated by mistake. The authenticator ids and the condUserRole/negate keys were
read from the Keycloak 26.8.2 jars; an id outside KNOWN is a typo or an upgrade to
re-verify, and fails.
"""
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT  # noqa: E402

REALM = ROOT / "cluster/base/infrastructure/26-keycloak/realm-config/homelab.yaml"
ROLE = "mfa-required"
GROUPS = ("owner", "maintainer")
KNOWN = {"auth-cookie", "auth-username-password-form", "auth-otp-form",
         "conditional-user-role", "conditional-user-configured"}


def _flows(realm):
    return {f["alias"]: f for f in realm.get("authenticationFlows", [])}


def _configs(realm):
    return {c["alias"]: c.get("config", {}) for c in realm.get("authenticatorConfig", [])}


def _ordered(flow):
    return sorted(flow.get("authenticationExecutions", []), key=lambda e: e.get("priority", 0))


def _reachable(flows, start):
    """Aliases reachable from `start` through executions that are not DISABLED."""
    seen, todo = set(), [start]
    while todo:
        alias = todo.pop()
        if alias in seen or alias not in flows:
            continue
        seen.add(alias)
        todo += [e["flowAlias"] for e in _ordered(flows[alias])
                 if e.get("authenticatorFlow") and e.get("requirement") != "DISABLED"]
    return seen


def _holder_condition(execution, configs):
    """True for a REQUIRED conditional-user-role on ROLE that is not negated."""
    if execution.get("authenticator") != "conditional-user-role" or execution.get("requirement") != "REQUIRED":
        return False
    config = configs.get(execution.get("authenticatorConfig"), {})
    return config.get("condUserRole") == ROLE and str(config.get("negate", "false")).lower() == "false"


def problems(realm):
    errors = []
    flows, configs = _flows(realm), _configs(realm)

    if ROLE not in [r["name"] for r in realm.get("roles", {}).get("realm", [])]:
        errors.append(f"realm role '{ROLE}' is not declared")
    for name in GROUPS:
        group = next((g for g in realm.get("groups", []) if g["name"] == name), None)
        if group is None:
            errors.append(f"group '{name}' is not declared")
        elif ROLE not in group.get("realmRoles", []):
            errors.append(f"group '{name}' does not grant '{ROLE}', so its members are not asked for a second factor")

    for flow in flows.values():
        for e in flow.get("authenticationExecutions", []):
            if e.get("authenticator") and e["authenticator"] not in KNOWN:
                errors.append(f"flow '{flow['alias']}' uses authenticator '{e['authenticator']}', "
                              f"which was not verified against Keycloak; check it, then add it to KNOWN")
            if e.get("authenticatorFlow") and e.get("flowAlias") not in flows:
                errors.append(f"flow '{flow['alias']}' references undeclared subflow '{e.get('flowAlias')}'")
            if e.get("authenticatorConfig") and e["authenticatorConfig"] not in configs:
                errors.append(f"flow '{flow['alias']}' references undeclared authenticatorConfig "
                              f"'{e['authenticatorConfig']}'")

    bound = realm.get("browserFlow")
    if bound not in flows:
        errors.append(f"browserFlow is '{bound}', which is not a flow declared here; the realm would not "
                      f"use the MFA flow")
        return errors
    if not flows[bound].get("topLevel", False):
        errors.append(f"browserFlow '{bound}' is not declared topLevel")

    for alias in sorted(_reachable(flows, bound)):
        forms = _ordered(flows[alias])
        password = [e for e in forms if e.get("authenticator") == "auth-username-password-form"
                    and e.get("requirement") == "REQUIRED"]
        if not password:
            continue
        after = [e for e in forms if e.get("priority", 0) > password[0].get("priority", 0)
                 and e.get("authenticatorFlow") and e.get("requirement") == "CONDITIONAL"]
        for sub in after:
            inner = _ordered(flows.get(sub["flowAlias"], {}))
            if any(_holder_condition(e, configs) for e in inner) and any(
                    e.get("authenticator") == "auth-otp-form" and e.get("requirement") == "REQUIRED"
                    for e in inner):
                return errors
    errors.append(f"no CONDITIONAL subflow after the password form requires '{ROLE}' holders to pass a "
                  f"REQUIRED auth-otp-form (an ALTERNATIVE OTP can be skipped; a negated or misspelled "
                  f"role condition never matches)")
    return errors


def main():
    errors = problems(yaml.safe_load(REALM.read_text(encoding="utf-8")))
    for e in errors:
        print(f"::error::{e}")
    if errors:
        sys.exit(1)
    print(f"ok    {', '.join(GROUPS)} must present OTP at password login")


if __name__ == "__main__":
    main()
