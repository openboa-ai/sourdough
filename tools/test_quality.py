"""Exercise native tool dispatch and failure propagation in disposable Git projects."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECK = Path(__file__).with_name("check_quality.py").resolve()
TOOL = (
    f"#!{sys.executable} -I\n"
    """
import os
import sys
from pathlib import Path

tool = Path(sys.argv[0]).name
with Path(os.environ["LOG"]).open("a", encoding="utf-8") as log:
    print(tool, *sys.argv[1:], file=log)
if sys.argv[1:] == ["--version"]:
    print("ruff", os.getenv("VERSION", "0.17.8"))
elif tool == os.getenv("FAIL"):
    sys.exit(2)
elif tool == "cargo":
    print("Formatting", Path("src/lib.rs").absolute())
    if sys.argv[1] == "test":
        print("test result: ok. 1 passed; 0 failed;", os.getenv("IGNORED", "0"), "ignored; 0 measured; 0 filtered out")
elif tool == "pytest":
    import runpy
    folder = Path(os.environ["PYTHONPATH"].split(os.pathsep)[0])
    hooks = runpy.run_path(str(folder / "required_pytest.py"))
    if os.getenv("FILTER"):
        hooks["pytest_deselected"]([1])
    if not os.getenv("MISSING_PLUGIN"):
        hooks["pytest_collection_finish"]()
    report = next(v.split("=", 1)[1] for v in sys.argv if v.startswith("--junitxml="))
    Path(report).write_text("<testsuite><testcase>" + os.getenv("OMIT", "") + "</testcase></testsuite>")
elif tool == "tsc":
    print(Path("src/main.ts").absolute())
"""
)


class QualityTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.root = folder / "repo"
        self.root.mkdir()
        self.log = folder / "calls"
        self.env = {"PATH": str(folder), "HOME": temp.name, "LOG": str(self.log)}
        (folder / "git").symlink_to(shutil.which("git") or self.fail("Git required"))
        for name in ("ruff", "mypy", "tsc", "biome", "cargo", "swiftformat", "swiftlint", "swiftc", "npm", "pytest"):
            binary = folder / name
            binary.write_text(TOOL, encoding="utf-8")
            binary.chmod(0o700)
        self.git("init", "-q")
        self.add("tools/report.py", ".github/scripts/build.py", "docs/changes/demo/test_demo.py")

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True, timeout=10)

    def add(self, *paths: str) -> None:
        for name in paths:
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
        self.git("add", "--", *paths)

    def check(self, failure: str = "", *options: str, **env: str) -> list[str]:
        self.log.write_text("", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-IB", CHECK, *options],
            cwd=self.root,
            env=self.env | env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, int(bool(failure)), result.stderr)
        self.assertIn(failure, result.stderr)
        return self.log.read_text(encoding="utf-8").splitlines()

    def test_core_checks_apply_even_without_product_code(self) -> None:
        version, lint = self.check()
        self.assertEqual(version, "ruff --version")
        for item in (
            "--isolated",
            "--ignore-noqa",
            "C901",
            "report.py",
            "build.py",
            "test_demo.py",
        ):
            self.assertIn(item, lint)
        self.check("ruff failed", FAIL="ruff")
        self.check("Ruff 0.17.8", VERSION="0.1")

    def test_simple_script_and_typed_package(self) -> None:
        self.add("src/a file.py")
        _, _, formatting, lint = self.check()
        self.assertIn("ruff format --check", formatting)
        self.assertIn("a file.py", lint)
        self.assertNotIn("test_demo.py", lint)
        self.add("pyproject.toml")
        self.assertIn("mypy --strict", self.check("mypy failed", FAIL="mypy")[-1])
        (self.log.parent / "mypy").unlink()
        self.check("mypy")

    def test_paired_stubs_and_implementations_both_reach_mypy(self) -> None:
        self.add("src/example.py", "src/example.pyi", "client.py", "external.pyi")
        public, implementation = [line for line in self.check() if line.startswith("mypy --strict ")]
        self.assertEqual(
            public.split(" -- ")[1],
            " ".join(str(self.root.resolve() / p) for p in ("client.py", "external.pyi", "src/example.pyi")),
        )
        self.assertEqual(implementation.split(" -- ")[1], str((self.root / "src/example.py").resolve()))

    def test_typescript_files_must_reach_compiler(self) -> None:
        self.add("web/src/main.ts")
        self.check("tsconfig.json")
        self.add("web/tsconfig.json", "web/biome.json")
        self.assertIn("--strict", self.check()[-1])
        self.add("web/src/other.ts")
        self.check("other.ts")

    def test_rust_and_swift_adapters(self) -> None:
        self.add("core/src/lib.rs", "core/Cargo.toml", "app/main.swift")
        commands = self.check()
        for flag in (
            "--frozen",
            "swiftformat --lint",
            "swiftlint lint --strict",
            "swiftc -typecheck",
        ):
            self.assertIn(flag, "\n".join(commands))
        self.add("app/Package.swift")
        self.check("SwiftPM")
        self.add("core/src/orphan.rs")
        self.check("orphan.rs")

    def test_declared_project_suites_run_and_omissions_block(self) -> None:
        self.add("tests/test_smoke.py", "pytest.ini", "core/src/lib.rs", "core/Cargo.toml", "app/package.json")
        (self.root / "app/package.json").write_text('{"scripts":{"test":"node --test","build":"tsc"}}')
        self.git("add", "app/package.json")
        self.check("locked npm")
        self.add("app/package-lock.json")
        log = "\n".join(self.check())
        for flag in ("cargo test", "pytest -q", "npm --offline run test", "npm --offline run build"):
            self.assertIn(flag, log)
        self.check("ignored", IGNORED="1")
        self.check("omissions", OMIT="<skipped />")
        self.check("npm failed", FAIL="npm")
        self.check("pytest failed", FAIL="pytest")

    def test_passing_report_requires_observed_collection_without_deselection(self) -> None:
        self.add("pytest.ini", "test_filter.py")
        self.assertIn("-p required_pytest", self.check()[-1])
        self.check("deselection", FILTER="1")
        self.check("observed pytest collection", MISSING_PLUGIN="1")

    def test_pytest_sections_select_their_own_subprojects(self) -> None:
        self.add("a/setup.cfg", "a/test_one.py", "b/tox.ini", "b/two_test.py")
        (self.root / "a/setup.cfg").write_text("[tool:pytest]\naddopts = -q\n")
        (self.root / "b/tox.ini").write_text("[pytest]\naddopts = -q\n")
        self.git("add", ".")
        runs = [line for line in self.check() if line.startswith("pytest ")]
        self.assertCountEqual([Path(line.split(" -- ")[1]).name for line in runs], ["test_one.py", "two_test.py"])

    def test_unittest_preserves_package_imports_with_unrelated_config(self) -> None:
        runner = ".github/scripts/run_required_tests.py"
        self.add(runner, "setup.cfg", "tox.ini", "tests/__init__.py", "tests/helpers.py", "tests/test_item.py")
        shutil.copyfile(CHECK.parents[1] / runner, self.root / runner)
        (self.root / "setup.cfg").write_text("[metadata]\nname = project\n")
        (self.root / "tox.ini").write_text("[tox]\nenvlist = py\n")
        (self.root / "tests/helpers.py").write_text("EXPECTED = 3\n")
        (self.root / "tests/test_item.py").write_text(
            "import unittest\nfrom .helpers import EXPECTED\n"
            "class Suite(unittest.TestCase):\n    def test_item(self): self.assertEqual(EXPECTED, 3)\n"
        )
        self.git("add", ".")
        self.assertFalse(any(line.startswith("pytest ") for line in self.check()))
        (self.root / "tests/helpers.py").write_text("EXPECTED = 4\n")
        self.git("add", ".")
        self.check("failed in")

    def test_unconfigured_product_test_cannot_go_unobserved(self) -> None:
        runner = ".github/scripts/run_required_tests.py"
        self.add(runner, "tests/test_example.py")
        shutil.copyfile(CHECK.parents[1] / runner, self.root / runner)
        target = self.root / "tests/test_example.py"
        self.git("add", ".")
        self.check("failed in")
        target.write_text("import unittest\nclass Suite(unittest.TestCase):\n    def test_it(self): self.fail()\n")
        self.git("add", ".")
        self.check("failed in")
        target.write_text(target.read_text().replace("self.fail()", "self.assertEqual(2, 2)"))
        self.git("add", ".")
        self.check()

    def test_preview_checks_untracked_files(self) -> None:
        (self.root / "new.py").write_text("pass\n")
        self.assertIn("new.py", " ".join(self.check("", "--preview")))
        self.assertNotIn("new.py", " ".join(self.check()))

    def test_preview_omits_deleted_path_but_submission_still_blocks(self) -> None:
        (self.root / "tools/report.py").unlink()
        _, lint = self.check("", "--preview")
        self.assertNotIn("report.py", lint)
        self.assertIn("build.py", lint)
        self.check("report.py")

    def test_preview_checks_renamed_source_at_its_new_path(self) -> None:
        destination = self.root / "renamed.py"
        (self.root / "tools/report.py").rename(destination)
        _, core, formatting, lint = self.check("", "--preview")
        for command in (core, formatting, lint):
            self.assertIn("renamed.py", command)
            self.assertNotIn("report.py", command)
        destination.rename(self.root / "renamed.go")
        self.check("renamed.go", "--preview")

    def test_unknown_code_and_unstaged_changes_block_success(self) -> None:
        (self.root / "tools/report.py").write_text("pass\n", encoding="utf-8")
        self.check("stage the intended changes")
        self.add("main.go")
        self.check("main.go")
