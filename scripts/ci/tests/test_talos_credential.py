"""Tests for the upgrade controller's certificate expiry export.

The certificates are throwaway self-signed ones made for this test; their keys
were never kept.
"""
import base64
import importlib.util
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[3]
          / "cluster/base/infrastructure/15-system-upgrade-controller/config/talos-credential-check.py")
spec = importlib.util.spec_from_file_location("talos_credential_check", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

# notAfter Dec 23 17:26:44 2036 GMT, encoded as UTCTime.
NEAR = """-----BEGIN CERTIFICATE-----
MIIBOjCB7aADAgECAhQua2TfGzaAKx4wxT3Z/dLyvAwZ2TAFBgMrZXAwEzERMA8G
A1UECgwIb3M6YWRtaW4wHhcNMjYxMjI2MTcyNjQ0WhcNMzYxMjIzMTcyNjQ0WjAT
MREwDwYDVQQKDAhvczphZG1pbjAqMAUGAytlcAMhAHtLGrdrPRoWmJ/nGpFh8jgM
W+AtfWiGsZS5+JOy9C5Wo1MwUTAdBgNVHQ4EFgQUqk+838LBVYFpgvnFBVLnvHJ7
mkIwHwYDVR0jBBgwFoAUqk+838LBVYFpgvnFBVLnvHJ7mkIwDwYDVR0TAQH/BAUw
AwEB/zAFBgMrZXADQQBP4in6FbNkc/yIZZp24lmnyD65qWtQSCkq5dsoam7z6Gtu
sr0p9JviiQP09uHN7rsVL+aBcrD0tp3t5mQJp6sD
-----END CERTIFICATE-----
"""
NEAR_EXPIRY = datetime(2036, 12, 23, 17, 26, 44, tzinfo=timezone.utc)
# notAfter Sep 28 17:26:44 2081 GMT: from 2050 on the date is a GeneralizedTime.
FAR = """-----BEGIN CERTIFICATE-----
MIIBPDCB76ADAgECAhQ4YFV0+TVp2aNtOO6+7FJvHeBXBjAFBgMrZXAwEzERMA8G
A1UECgwIb3M6YWRtaW4wIBcNMjYxMjI2MTcyNjQ0WhgPMjA4MTA5MjgxNzI2NDRa
MBMxETAPBgNVBAoMCG9zOmFkbWluMCowBQYDK2VwAyEAiyzL7noRxtg7hgaZ8Zle
Z+OmP52ekDYSvVXgixB4Z86jUzBRMB0GA1UdDgQWBBSJUYyy1OEXwykc82hiT6jk
L7yYIDAfBgNVHSMEGDAWgBSJUYyy1OEXwykc82hiT6jkL7yYIDAPBgNVHRMBAf8E
BTADAQH/MAUGAytlcANBAH7NZb9Hbonse1njMQUubRr20Xa8N8HEDNX+AiBCcDq1
dsU10kj5GmAU+yYXwqfUSL2JwuMKfKt45PWUadS+ZQk=
-----END CERTIFICATE-----
"""
FAR_EXPIRY = datetime(2081, 9, 28, 17, 26, 44, tzinfo=timezone.utc)


def talosconfig(*certificates):
    contexts = "".join(
        f"    c{index}:\n        ca: {base64.b64encode(FAR.encode()).decode()}\n"
        f"        crt: {base64.b64encode(pem.encode()).decode()}\n"
        for index, pem in enumerate(certificates))
    return "context: c0\ncontexts:\n" + contexts


class Expiry(unittest.TestCase):
    def test_reads_not_after_in_both_date_forms(self):
        self.assertEqual(check.not_after(NEAR), NEAR_EXPIRY)
        self.assertEqual(check.not_after(FAR), FAR_EXPIRY)

    def test_the_client_certificate_counts_not_the_ca(self):
        # The ca in this file lasts until 2081; the client certificate does not.
        self.assertEqual(check.earliest_expiry(talosconfig(NEAR)), NEAR_EXPIRY)

    def test_the_first_context_to_expire_wins(self):
        self.assertEqual(check.earliest_expiry(talosconfig(FAR, NEAR)), NEAR_EXPIRY)

    def test_unreadable_input_is_an_error_not_a_date(self):
        for broken in ("", "context: c0\n", talosconfig("not a certificate")):
            with self.subTest(broken=broken[:20]), self.assertRaises(ValueError):
                check.earliest_expiry(broken)


if __name__ == "__main__":
    unittest.main()
