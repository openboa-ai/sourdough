"""Smoke test verifying package version metadata."""

import unittest

import sourdough


class BootstrapPackageTest(unittest.TestCase):
    def test_package_exposes_version(self) -> None:
        self.assertEqual(sourdough.__version__, "0.1.0")
