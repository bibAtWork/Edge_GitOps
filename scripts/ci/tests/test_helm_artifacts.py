import hashlib
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from scripts.ci import helm_artifacts


class HelmArtifactsTests(unittest.TestCase):
    @patch.object(helm_artifacts.time, "sleep")
    @patch.object(helm_artifacts, "urlopen")
    def test_expired_release_redirect_retries_with_a_fresh_url(self, urlopen, sleep):
        asset = "https://github.com/org/repo/releases/download/v1/chart.tgz"
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = "https://release-assets.githubusercontent.com/chart.tgz"
        response.read.return_value = b"chart"
        urlopen.side_effect = [HTTPError(asset, 618, "jwt:expired", {}, None), response]
        self.assertEqual(helm_artifacts.download(asset), b"chart")
        targets = [call.args[0].full_url for call in urlopen.call_args_list]
        self.assertTrue(all(target.startswith(asset + "?ci_download=") for target in targets))
        self.assertNotEqual(*targets)
        sleep.assert_called_once()

    @patch.object(helm_artifacts, "download")
    def test_chart_package_must_match_the_index_digest(self, download):
        payload = b"the exact chart archive"
        digest = hashlib.sha256(payload).hexdigest()
        index = f'entries:\n  longhorn:\n    - version: 1.13.0\n      urls: [charts/longhorn.tgz]\n      digest: {digest}'
        destination = MagicMock(spec=Path)
        download.side_effect = [index.encode(), payload]
        helm_artifacts.fetch_chart("https://charts.example/repo", "longhorn", "1.13.0", destination)
        download.assert_called_with("https://charts.example/repo/charts/longhorn.tgz")
        destination.write_bytes.assert_called_once_with(payload)

        destination.reset_mock()
        download.side_effect = [index.encode(), b"modified archive"]
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            helm_artifacts.fetch_chart("https://charts.example/repo", "longhorn", "1.13.0", destination)
        destination.write_bytes.assert_not_called()
