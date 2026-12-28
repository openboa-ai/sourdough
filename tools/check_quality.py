"""Check repository and product code with installed tools. Run from the Git root."""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

RULES = "E4,E7,E9,F,B,C901,PLR0912,PGH003,PGH004,S102,S301,S307,BLE001,SIM115,G,LOG,RSE,ISC"
SUPPORT = ("tools/", ".github/", "templates/", "docs/changes/", "evals/", ".agents/", ".claude/")
PYTHON = {".py", ".pyi", ".pyw"}
JAVASCRIPT = {".js", ".jsx", ".mjs", ".cjs"}
SCRIPT = JAVASCRIPT | {".ts", ".tsx", ".mts", ".cts"}
DATA = frozenset(
    ".md .txt .csv .json .jsonl .toml .ini .cfg .yaml .yml .lock "
    ".png .jpg .jpeg .webp .gif .ico .pdf .woff .woff2".split()
)
METADATA = frozenset(
    ".editorconfig .gitattributes .gitignore .gitkeep .swiftformat .swift-version "
    "CODEOWNERS LICENSE NOTICE py.typed".split()
)
PACKAGE = {"pyproject.toml", "setup.py", "setup.cfg", "py.typed", "mypy.ini", ".mypy.ini"}


def run(
    *command: str | Path, cwd: Path = Path("."), capture: bool = False, extra_env: dict[str, str] | None = None
) -> str:
    """Execute a fixed native command without a shell or package installer."""
    result = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        text=True,
        timeout=240,
        stdout=subprocess.PIPE if capture else None,
        env=dict(os.environ, CARGO_NET_OFFLINE="true", RUSTUP_AUTO_INSTALL="0") | (extra_env or {}),
    )
    if result.returncode:
        if result.stdout:
            print(result.stdout, end="")
        raise ValueError(f"{command[0]} failed in {cwd} (exit {result.returncode}).")
    return result.stdout or ""


def supported(path: Path) -> bool:
    """Require an explicit decision before accepting another source format."""
    if path.parent == Path(".claude/skills") and path.is_symlink() and not path.suffix:
        return path.resolve() == Path(".agents/skills", path.name).absolute()
    if not path.is_file() or path.resolve() != path.absolute():
        return False
    if path.suffix in PYTHON | SCRIPT | {".rs", ".swift"}:
        return True
    if path.stat().st_mode & 0o111:
        return False
    return (
        path.name in METADATA
        or path.suffix in DATA
        or (path.parent == Path("templates/workflows") and path.name.endswith(".yml.snippet"))
    )


def type_check(product: list[Path]) -> None:
    """Check the public stubs and their implementations without naming a module twice."""
    paired = {p.with_suffix(".py") for p in product if p.suffix == ".pyi"}
    primary = [p for p in product if p not in paired]
    implementations = [p for p in product if p in paired]
    for targets in (primary, implementations):
        if targets:
            run("mypy", "--strict", "--no-incremental", "--cache-dir", os.devnull, "--", *targets)


def python_checks(files: list[Path]) -> None:
    """Enforce core rules independently of project config and inline suppressions."""
    sources = [p for p in files if p.suffix in PYTHON]
    if not sources:
        raise ValueError("Missing repository Python checks.")
    if run("ruff", "--version", capture=True).strip() != "ruff 0.17.8":
        raise ValueError("Provision Ruff 0.17.8.")
    run(
        "ruff",
        "check",
        "--no-cache",
        "--isolated",
        "--ignore-noqa",
        "--select",
        RULES,
        "--",
        *(p.absolute() for p in sources),
    )
    product = [p.absolute() for p in sources if not p.as_posix().startswith(SUPPORT)]
    if product:
        run("ruff", "format", "--check", "--no-cache", "--no-force-exclude", "--", *product)
        run("ruff", "check", "--no-fix", "--no-cache", "--no-force-exclude", "--", *product)
        if any(p.name in PACKAGE or p.suffix == ".pyi" for p in files):
            type_check(product)


def packages(files: list[Path], suffixes: set[str], manifest: str) -> dict[Path, list[Path]]:
    """Find a native project for each source, including nested packages."""
    roots = {p.parent for p in files if p.name == manifest}
    groups: dict[Path, list[Path]] = {}
    for path in files:
        if path.suffix in suffixes:
            root = next((folder for folder in path.parents if folder in roots), None)
            if root is None:
                raise ValueError(f"{path} needs {manifest} or a project adapter.")
            groups.setdefault(root, []).append(path.absolute())
    return groups


def native_checks(files: list[Path]) -> None:
    """Use existing toolchains. Stop when the build layout needs project knowledge."""
    for root, scripts in packages(files, SCRIPT, "tsconfig.json").items():
        if root / "biome.json" not in files:
            raise ValueError(f"Add biome.json under {root}.")
        run("biome", "check", "--error-on-warnings", *scripts, cwd=root)
        javascript = (
            ("--allowJs", "--checkJs") if any(p.suffix in JAVASCRIPT for p in scripts) else ()
        )
        listed = run(
            "tsc",
            "--noEmit",
            "--strict",
            "--noCheck",
            "false",
            *javascript,
            "--listFiles",
            "--project",
            "tsconfig.json",
            cwd=root,
            capture=True,
        )
        missing = set(scripts) - {Path(line) for line in listed.splitlines()}
        if missing:
            raise ValueError(f"Include {min(missing)} in the type check.")
    for root, rust in packages(files, {".rs"}, "Cargo.toml").items():
        report = run("cargo", "fmt", "--all", "--", "--check", "--verbose", cwd=root, capture=True)
        visited = set(report.splitlines())
        for source in rust:
            if f"Formatting {source}" not in visited:
                raise ValueError(f"Include {source} in the Cargo module tree.")
        run(
            "cargo",
            "clippy",
            "--workspace",
            "--all-targets",
            "--all-features",
            "--frozen",
            "--",
            "-D",
            "warnings",
            cwd=root,
        )
    swift = [p.absolute() for p in files if p.suffix == ".swift"]
    if swift:
        if any(p.name == "Package.swift" for p in swift):
            raise ValueError("SwiftPM needs a target-aware project adapter.")
        run("swiftformat", "--lint", "--cache", "ignore", "--swift-version", "6", *swift)
        run("swiftlint", "lint", "--strict", "--no-cache", *swift)
        run("swiftc", "-typecheck", "-swift-version", "6", "-warnings-as-errors", *swift)


def pytest_suite(root: Path, tests: list[Path]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "tests.xml"
        plugin = Path(tmp) / "required_pytest.py"
        shutil.copyfile(Path(__file__).with_name(plugin.name), plugin)
        pythonpath = os.pathsep.join(filter(None, (tmp, os.environ.get("PYTHONPATH"))))
        run(
            "pytest", "-q", "-p", "no:cacheprovider", "-p", plugin.stem, f"--junitxml={report}", "--", *tests,
            cwd=root, extra_env={"PYTHONPATH": pythonpath},
        )
        if not plugin.with_suffix(".collected").exists() or plugin.with_suffix(".deselected").exists():
            raise ValueError(f"Require observed pytest collection without deselection in {root}.")
        results = list(ET.parse(report).iter("testcase"))
        if not results or any(case.find(tag) is not None for case in results for tag in ("skipped", "failure", "error")):
            raise ValueError(f"Require at least one passing pytest case and no omissions in {root}.")


def configures_pytest(config: Path) -> bool:
    if config.name == "pyproject.toml":
        data = tomllib.loads(config.read_text(encoding="utf-8"))
        return "pytest" in data.get("tool", {})
    if config.name in {"setup.cfg", "tox.ini"}:
        parser = configparser.ConfigParser(interpolation=None, strict=False, allow_no_value=True)
        parser.read_string(config.read_text(encoding="utf-8"), source=str(config))
        return parser.has_section("tool:pytest" if config.name == "setup.cfg" else "pytest")
    return config.name in {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}


def python_suites(files: list[Path]) -> None:
    roots = {p.parent for p in files if configures_pytest(p)}
    suites: dict[Path, list[Path]] = {root: [] for root in roots}
    for file in files:
        if not (file.match("test_*.py") or file.match("*_test.py")):
            continue
        root = next((p for p in file.parents if p in roots), None)
        if root is None:
            run(sys.executable, "-IB", ".github/scripts/run_required_tests.py", file)
        else:
            suites[root].append(file.absolute())
    for root, tests in suites.items():
        if not tests:
            raise ValueError(f"Missing test_*.py or *_test.py under {root}. Check the configured suite.")
        pytest_suite(root, tests)


def rust_suite(root: Path) -> None:
    report = run("cargo", "test", "--workspace", "--all-features", "--frozen", "--color", "never",
                 cwd=root, capture=True)
    rows = re.findall(r"^test result: ok\. (\d+) passed; (\d+) failed; (\d+) ignored; "
                      r"\d+ measured; (\d+) filtered out\b", report, re.M)
    if not sum(int(row[0]) for row in rows) or any(int(v) for row in rows for v in row[1:]):
        raise ValueError(f"Require Rust tests without ignored, failed or filtered cases in {root}.")


def project_suites(files: list[Path]) -> None:
    product = [p for p in files if not p.as_posix().startswith(SUPPORT)]
    python_suites(product)
    for root in packages(product, {".rs"}, "Cargo.toml"):
        rust_suite(root)
    for manifest in (p for p in product if p.name == "package.json"):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for name in ("test", "build"):
            if name in data.get("scripts", {}):
                if not data["scripts"][name].strip() or manifest.with_name("package-lock.json") not in product:
                    raise ValueError(f"Provide a locked npm project or an adapter for {name} in {manifest}.")
                run("npm", "--offline", "run", name, cwd=manifest.parent)


def main() -> None:
    """Check indexed paths, or preview working files without staging."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="Include new, non-ignored files.")
    preview = parser.parse_args().preview
    if run("git", "rev-parse", "--show-prefix", capture=True).strip():
        raise ValueError("Run from the repository root.")
    options = ["--cached", "--others", "--exclude-standard"] if preview else []
    names = run("git", "ls-files", "-z", *options, capture=True).split("\0")
    deleted: set[str] = set()
    if preview:
        deleted.update(run("git", "ls-files", "-z", "--deleted", capture=True).split("\0"))
    files = [Path(p) for p in names if p and p not in deleted]
    for path in files:
        if not supported(path):
            raise ValueError(f"Review {path} and add a project adapter for unsupported code.")
    python_checks(files)
    # Keep Cargo outputs off the candidate tree when the runner supplies no build root.
    with tempfile.TemporaryDirectory() as scratch:
        os.environ.setdefault("CARGO_TARGET_DIR", scratch)
        native_checks(files)
        if not preview:
            project_suites(files)
    if not preview and run("git", "diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv", capture=True):
        raise ValueError("Check a clean checkout or stage the intended changes first.")
    print("Working files checked. Submission remains unverified." if preview else "Native quality checks passed.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, configparser.Error, ET.ParseError, subprocess.TimeoutExpired) as error:
        sys.exit(f"Quality check failed: {error} See docs/quality.md.")
