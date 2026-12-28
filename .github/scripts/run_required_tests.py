"""Run one mandatory unittest suite. Empty or skipped tests fail CI."""

import sys
import unittest
from pathlib import Path


def main(directory):
    source = Path(directory)
    if source.is_file():
        root = Path.cwd().resolve()
        sys.path.insert(0, str(root))
        start = source.resolve().parent
        top = start
        while top != root and top != top.parent and (top / "__init__.py").is_file():
            top = top.parent
        suite = unittest.TestLoader().discover(str(start), pattern=source.name, top_level_dir=str(top))
    else:
        suite = unittest.TestLoader().discover(directory, pattern="test_*.py")
    expected = suite.countTestCases()
    result = unittest.TextTestRunner().run(suite)
    if result.skipped:
        for case, reason in result.skipped:
            print(f"Required test skipped: {case} ({reason})", file=sys.stderr)
        return 1
    if not result.testsRun:
        print(f"No required tests ran in {directory}.", file=sys.stderr)
        return 1
    if result.testsRun != expected or result.expectedFailures or result.unexpectedSuccesses:
        print(f"Require {expected} ordinary test outcomes, including every expected failure.", file=sys.stderr)
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: run_required_tests.py TEST_DIRECTORY")
    sys.exit(main(sys.argv[1]))
