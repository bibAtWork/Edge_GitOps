"""Flux must apply itself, and must never be able to prune itself."""
import unittest

from scripts.ci import platform_contracts as contracts


def obj(kind, name, flux=False, protected=True):
    metadata = {"name": name}
    if flux:
        metadata["labels"] = {"app.kubernetes.io/part-of": "flux"}
    if protected:
        metadata["annotations"] = {contracts.PRUNE: "disabled"}
    return {"kind": kind, "metadata": metadata}


def complete():
    docs = [obj("Deployment", name, flux=True) for name in sorted(contracts.FLUX_CONTROLLERS)]
    docs += [obj(kind, "flux-system") for kind in ("Namespace", "GitRepository", "Kustomization")]
    docs += [obj("Secret", "flux-git-verify"), obj("CustomResourceDefinition", "kustomizations", flux=True)]
    return docs


class FluxSelfManagement(unittest.TestCase):
    def test_complete_and_protected_passes(self):
        contracts.check_flux_self_management(complete())

    def test_sync_objects_alone_fail(self):
        docs = [d for d in complete() if d["kind"] in ("Namespace", "GitRepository", "Kustomization", "Secret")]
        with self.assertRaisesRegex(AssertionError, "does not apply its own"):
            contracts.check_flux_self_management(docs)

    def test_one_missing_controller_fails(self):
        docs = [d for d in complete() if d["metadata"]["name"] != "helm-controller"]
        with self.assertRaisesRegex(AssertionError, "helm-controller"):
            contracts.check_flux_self_management(docs)

    def test_missing_signer_key_fails(self):
        docs = [d for d in complete() if d["kind"] != "Secret"]
        with self.assertRaisesRegex(AssertionError, "flux-git-verify"):
            contracts.check_flux_self_management(docs)

    def test_each_prunable_object_fails(self):
        for index, original in enumerate(complete()):
            kind, name = original["kind"], original["metadata"]["name"]
            with self.subTest(kind=kind, name=name):
                docs = complete()
                del docs[index]["metadata"]["annotations"]
                with self.assertRaisesRegex(AssertionError, f"{kind}/{name}"):
                    contracts.check_flux_self_management(docs)

    def test_unrelated_objects_need_no_protection(self):
        contracts.check_flux_self_management(complete() + [obj("Deployment", "grafana", protected=False)])


if __name__ == "__main__":
    unittest.main()
