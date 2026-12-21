"""The pre-push SOPS guard checks the pushed tree, with the same rule as CI."""

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.ci import sops_pre_push as guard

PLAINTEXT = "apiVersion: v1\nkind: Secret\nmetadata:\n  name: s\nstringData:\n  key: hunter2\n"
ENCRYPTED = PLAINTEXT.replace("hunter2", "ENC[AES256_GCM,data:x]") + "sops:\n  version: 3.9.0\n"
# Paths that merely contain "secret" and held no Secret blocked every push of a new branch.
REFERENCE_GRANT = "apiVersion: gateway.networking.k8s.io/v1beta1\nkind: ReferenceGrant\nmetadata:\n  name: oidc-secret\n"
KUSTOMIZATION = "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - secret.yaml\n"
ZERO = "0" * 40


def run(repository, *args):
    return subprocess.run(["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Repository:
    def __init__(self, directory):
        self.path = Path(directory)
        run(self.path, "init", "-q", "-b", "main")

    def commit(self, files, message="c"):
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        run(self.path, "add", "-A")
        run(self.path, "commit", "-q", "-m", message)
        return run(self.path, "rev-parse", "HEAD")

    def push_line(self, revision, remote=ZERO):
        return f"refs/heads/feature {revision} refs/heads/feature {remote}"

    def check(self, revision):
        return guard.unencrypted_in_revision(revision, self.path)


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = Repository(self.directory.name)

    def test_a_plaintext_secret_in_the_pushed_commit_is_found(self):
        revision = self.repo.commit({"cluster/app/secret.yaml": PLAINTEXT})
        self.assertEqual(self.repo.check(revision), ["cluster/app/secret.yaml"])

    def test_it_is_the_content_that_counts_not_the_file_name(self):
        revision = self.repo.commit({"cluster/app/credentials.yaml": PLAINTEXT})
        self.assertEqual(self.repo.check(revision), ["cluster/app/credentials.yaml"])

    def test_an_encrypted_secret_and_files_that_only_mention_secrets_pass(self):
        revision = self.repo.commit({
            "cluster/app/secret.yaml": ENCRYPTED,
            "cluster/app/oidc-secret-referencegrant.yaml": REFERENCE_GRANT,
            "cluster/base/secrets/app/kustomization.yaml": KUSTOMIZATION,
        })
        self.assertEqual(self.repo.check(revision), [])

    def test_a_new_branch_needs_no_upstream_and_no_other_branch(self):
        # The old hook compared with another branch and failed on files it had not touched.
        self.repo.commit({"cluster/base/secrets/app/kustomization.yaml": KUSTOMIZATION,
                          "cluster/app/oidc-secret-referencegrant.yaml": REFERENCE_GRANT})
        run(self.repo.path, "checkout", "-q", "-b", "feature")
        revision = self.repo.commit({"docs/note.md": "x"})
        self.assertEqual(self.repo.check(revision), [])

    def test_the_pushed_commit_is_checked_not_the_working_copy(self):
        revision = self.repo.commit({"cluster/app/secret.yaml": PLAINTEXT})
        (self.repo.path / "cluster/app/secret.yaml").write_text(ENCRYPTED, encoding="utf-8")
        self.assertEqual(self.repo.check(revision), ["cluster/app/secret.yaml"])
        fixed = self.repo.commit({"cluster/app/secret.yaml": ENCRYPTED})
        self.assertEqual(self.repo.check(fixed), [])

    def test_an_older_pushed_commit_is_checked_even_when_head_has_moved_on(self):
        leaked = self.repo.commit({"cluster/app/secret.yaml": PLAINTEXT})
        fixed = self.repo.commit({"cluster/app/secret.yaml": ENCRYPTED})
        self.assertEqual(self.repo.check(leaked), ["cluster/app/secret.yaml"])
        self.assertEqual(self.repo.check(fixed), [])

    def test_a_commit_without_a_cluster_directory_has_nothing_to_find(self):
        self.assertEqual(self.repo.check(self.repo.commit({"README.md": "x"})), [])

    def test_a_secret_marked_as_a_deliberate_placeholder_passes_like_in_ci(self):
        marked = PLAINTEXT.replace("name: s\n", "name: s\n  annotations:\n    gitops.homelab/sops-skip: 'true'\n")
        self.assertEqual(self.repo.check(self.repo.commit({"cluster/app/placeholder.yaml": marked})), [])


class MainTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = Repository(self.directory.name)

    def main(self, lines):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            return guard.main(lines, self.repo.path), errors.getvalue()

    def test_the_push_is_refused_and_names_the_file(self):
        revision = self.repo.commit({"cluster/app/secret.yaml": PLAINTEXT})
        code, message = self.main([self.repo.push_line(revision)])
        self.assertEqual(code, 1)
        self.assertIn("cluster/app/secret.yaml", message)
        self.assertIn("sops --encrypt", message)

    def test_a_clean_push_passes(self):
        revision = self.repo.commit({"cluster/app/secret.yaml": ENCRYPTED})
        self.assertEqual(self.main([self.repo.push_line(revision)]), (0, ""))

    def test_every_pushed_ref_is_checked(self):
        clean = self.repo.commit({"cluster/app/secret.yaml": ENCRYPTED})
        dirty = self.repo.commit({"cluster/app/other.yaml": PLAINTEXT})
        code, _ = self.main([self.repo.push_line(clean), self.repo.push_line(dirty)])
        self.assertEqual(code, 1)

    def test_every_offending_ref_is_reported_not_only_the_first(self):
        first = self.repo.commit({"cluster/app/one.yaml": PLAINTEXT})
        second = self.repo.commit({"cluster/app/two.yaml": PLAINTEXT})
        code, message = self.main([self.repo.push_line(first), self.repo.push_line(second)])
        self.assertEqual(code, 1)
        self.assertIn("cluster/app/one.yaml", message)
        self.assertIn("cluster/app/two.yaml", message)

    def test_deleting_a_remote_branch_pushes_nothing_to_check(self):
        self.repo.commit({"cluster/app/secret.yaml": PLAINTEXT})
        self.assertEqual(guard.pushed_revisions([f"(delete) {ZERO} refs/heads/old {'a' * 40}"]), [])
        self.assertEqual(self.main([f"(delete) {ZERO} refs/heads/old {'a' * 40}"]), (0, ""))

    def test_malformed_lines_are_ignored_and_a_revision_is_checked_once(self):
        revision = "a" * 40
        self.assertEqual(guard.pushed_revisions(["", "garbage", f"r {revision} r {ZERO}", f"r2 {revision} r2 {ZERO}"]),
                         [revision])


if __name__ == "__main__":
    unittest.main()
