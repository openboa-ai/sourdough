"""Run from the suite's temporary folder. JUnit omits deselected items."""

from pathlib import Path


def pytest_deselected(items):
    if items:
        Path(__file__).with_suffix(".deselected").touch()


def pytest_collection_finish():
    Path(__file__).with_suffix(".collected").touch()
