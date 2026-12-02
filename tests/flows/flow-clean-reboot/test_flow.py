import importlib.metadata
import unittest

import sourdough


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        self.assertEqual(importlib.metadata.version("sourdough"), sourdough.__version__)
