"""Check the specimen label command through its public byte streams."""

from __future__ import annotations

import subprocess
import sys
import unittest


def _scan(batch: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "src/labels.py"],
        input=batch,
        capture_output=True,
        timeout=5,
        check=False,
    )


class LabelTests(unittest.TestCase):
    """Observe exactly what the printer and technician would receive."""

    def _expect_labels(self, batch: bytes, expected: bytes) -> None:
        result = _scan(batch)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected)
        self.assertEqual(result.stderr, b"")

    def test_first_seen(self) -> None:
        """Catch sorting and removal of adjacent duplicates only."""
        self._expect_labels(b"Z3\nA1\nZ3\nB2\nA1\n", b"Z3\nA1\nB2\n")

    def test_distinct_codes(self) -> None:
        """Preserve distinctions even on an unterminated last line."""
        self._expect_labels(b"A1\na1\nA01", b"A1\na1\nA01\n")

    def test_empty_batch(self) -> None:
        """Allow an empty tray without producing a blank label."""
        self._expect_labels(b"", b"")

    def test_retry_batch(self) -> None:
        """Reject the first bad line before emitting any valid prefix."""
        for batch in (b"Z3\nA12345678\n", b"Z3\n\n", b"Z3\n A1\n?\n"):
            rejected = _scan(batch)
            self.assertEqual(rejected.returncode, 2)
            self.assertEqual(rejected.stdout, b"")
            self.assertEqual(rejected.stderr, b"invalid line 2\n")
        self._expect_labels(b"Z3\nA1234567\n", b"Z3\nA1234567\n")


if __name__ == "__main__":
    unittest.main()
