import base64
import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[3] / "cluster/base/applications/cluster-maintainer/github_app.py"
spec = importlib.util.spec_from_file_location("github_app", MODULE)
github_app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(github_app)


def decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class Mounted(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def mount(self, client_id="Iv23abc\n", key="not a key"):
        if client_id is not None:
            (self.directory / "client-id").write_text(client_id, encoding="utf-8")
        if key is not None:
            (self.directory / "private-key.pem").write_text(key, encoding="utf-8")


class CredentialsTest(Mounted):
    def test_no_app_leaves_the_caller_with_its_own_token(self):
        self.assertIsNone(github_app.credentials(self.directory))
        self.assertIsNone(github_app.installation(["o/r"], self.directory, call=self.fail))

    def test_half_an_app_is_an_error_not_a_fallback(self):
        for files in (dict(key=None), dict(client_id=None), dict(client_id=" \n")):
            with self.subTest(files):
                for leftover in self.directory.iterdir():
                    leftover.unlink()
                self.mount(**files)
                with self.assertRaises(github_app.AppError):
                    github_app.credentials(self.directory)

    def test_the_command_prints_nothing_without_an_app(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(github_app.main(["o/r"], self.directory), 0)
        self.assertEqual(output.getvalue(), "")

    def test_the_command_fails_on_half_an_app(self):
        self.mount(key=None)
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            self.assertEqual(github_app.main(["o/r"], self.directory), 1)
            self.assertEqual(github_app.main([], self.directory), 2)


class InstallationTest(Mounted):
    def call(self, path, bearer, payload=None):
        self.calls.append((path, bearer, payload))
        return {"/app": {"slug": "merger"}, "/repos/o/one/installation": {"id": 7},
                "/app/installations/7/access_tokens": {"token": "short-lived"}}[path]

    def request(self, repositories):
        self.mount()
        self.calls = []
        with patch.object(github_app, "assertion", return_value="proof"):
            return github_app.installation(repositories, self.directory, call=self.call)

    def test_the_token_is_limited_to_the_named_repositories(self):
        self.assertEqual(self.request(["o/one", "o/two"]), ("short-lived", "merger"))
        self.assertEqual(self.calls[-1],
                         ("/app/installations/7/access_tokens", "proof", {"repositories": ["one", "two"]}))

    def test_a_list_that_cannot_be_limited_is_refused(self):
        # An empty "repositories" would grant every repository the app is installed on.
        for repositories in ([], ["o"], ["o/one", "other/two"]):
            with self.subTest(repositories), self.assertRaises(github_app.AppError):
                self.request(repositories)


@unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
class AssertionTest(Mounted):
    def test_github_can_verify_the_signature_with_the_public_key(self):
        key, public = self.directory / "key.pem", self.directory / "public.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(public)],
                       check=True, capture_output=True)
        header, claims, signature = github_app.assertion("Iv23abc", key, now=1000).split(".")
        self.assertEqual(json.loads(decode(header)), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(json.loads(decode(claims)), {"iat": 940, "exp": 1540, "iss": "Iv23abc"})
        (self.directory / "signature").write_bytes(decode(signature))
        verified = subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", str(public), "-signature",
             str(self.directory / "signature")],
            input=f"{header}.{claims}".encode(), capture_output=True, check=False)
        self.assertEqual(verified.returncode, 0, verified.stdout)

    def test_an_unusable_key_is_reported(self):
        self.mount()
        with self.assertRaises(github_app.AppError):
            github_app.assertion("Iv23abc", self.directory / "private-key.pem")


if __name__ == "__main__":
    unittest.main()
