# Check code before handoff

Use Python 3.11+ and Ruff 0.17.8. Stage the intended files, including new
sources. Run from the repository root with the native tools on PATH.

```sh
python3 -IB tools/check_quality.py
```

For a starter with Ruff cached locally, run the complete staged checks with
`uvx --offline --no-config --from ruff==0.17.8 python3 -IB tools/verify.py --staged`.
For a focused check, use
`uvx --offline --no-config --from ruff==0.17.8 python3 -IB tools/check_quality.py`.
The [checker](../tools/check_quality.py) reads the working files named in the
Git index. It rejects unstaged changes to tracked files. Untracked files
are outside the submission check. Use `python3 -IB tools/check_quality.py --preview`
to inspect working files including untracked sources before staging. Use a clean checkout to verify a committed revision.

## What runs

Every Python file, including tools, CI helpers and acceptance tests,
gets the same isolated Ruff checks for defects, unsafe constructs and
complexity. Inline `noqa` directives cannot disable these checks. Keep product
sources outside the [reserved paths](README.md#what-can-block-a-change).

| Product source | Additional requirements |
|---|---|
| Python | Ruff formatting and project lint. A Python project or mypy config, `setup.py`, `py.typed` or stub also requires strict mypy on product files. A paired `.pyi` and `.py` are checked in separate runs. Single scripts need no package setup. |
| TypeScript or JavaScript | Place `biome.json` beside the nearest `tsconfig.json`. Run Biome and strict `tsc` including every source. Check excluded paths if a file is missing. |
| Rust | Each source needs an enclosing Cargo package. Preload the locked dependencies for offline formatting and Clippy. Every source must appear in the formatter’s module list. Review platform-specific build targets separately. |
| Swift | For one module, select a macOS runner with SwiftFormat, SwiftLint and a Swift 6 compiler. SwiftPM and Xcode require a project check for their actual targets and SDKs. |

## Product tests

Submission and release also run discovered project tests. Keep fixtures
outside the reserved starter paths. Preview is a focused check. Use pytest
filters only during development. Required checks reject deselected tests,
including cases that never appear in the JUnit report.

| Project | Required observation |
|---|---|
| Python | Each `test_*.py` or `*_test.py` file runs with unittest, preserving package imports. A dedicated pytest config, `[tool.pytest]` in `pyproject.toml`, `[tool:pytest]` in `setup.cfg` or `[pytest]` in `tox.ini` selects installed pytest for that directory. It must report executed cases without skips or failures. |
| Rust | Each enclosing Cargo package runs frozen workspace tests with all features. Empty, filtered or ignored results fail. |
| npm | Declared test and build scripts run offline with a package lock and prepared dependencies. Add framework-specific assertions for skipped cases. |

Use a project adapter for another test layout, workspace package manager
or platform. Keep acceptance checks on the public interface even when
native suites cover private components.

## Add a stack

Provision reviewed tool versions and locked dependencies in the PR and release
jobs before the check. Use disposable runners without production credentials.
Build scripts and compiler plugins can run project code. Restrict network
access on the runner. The checker does not provision packages or isolate tools.

Missing tools, unsupported files and unfamiliar layouts block the check. Add
a reviewed native command with a passing example and a failing control. Only
classify an unfamiliar format as data after confirming its role. Recheck the
[language contract](../templates/coding/README.md), architecture rules,
dependency scans, native tests and [acceptance cases](README.md) separately.
A green lint run cannot establish that the shipped behavior is correct.
