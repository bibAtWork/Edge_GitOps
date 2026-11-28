"""CAO transcript retention must preserve recent diagnostic output."""

import importlib.util
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / 'cluster/base/applications/cao-sre/runtime/terminal_log_retention.py'
SPEC = importlib.util.spec_from_file_location('cao_terminal_log_retention', SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class TerminalLogRetentionTests(unittest.TestCase):
    def test_bounds_only_oversized_terminal_logs_and_keeps_latest_output(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            directory = Path(tmp)
            oversized = directory / 'run.log'
            oversized.write_bytes(b'A' * 100 + b'latest-diagnostic')
            small = directory / 'other.log'
            small.write_bytes(b'keep-me')
            record = directory / 'record.json'
            record.write_bytes(b'untouched')

            self.assertEqual(MODULE.prune(directory, max_bytes=100, keep_bytes=20), 1)
            self.assertEqual(oversized.read_bytes(), b'A' * 3 + b'latest-diagnostic')
            self.assertEqual(small.read_bytes(), b'keep-me')
            self.assertEqual(record.read_bytes(), b'untouched')
            self.assertEqual(MODULE.prune(directory, max_bytes=100, keep_bytes=20), 0)


if __name__ == '__main__':
    unittest.main()
