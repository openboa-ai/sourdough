"""Cross-language PR batch budget and PR contract gate (stdlib-only).

Language-level static analysis (suppression bans, skipped tests, complexity,
layer DAGs, and SAST) belongs strictly in native language floor tools (Ruff,
Biome, SwiftLint, OSV-Scanner, Zizmor, Actionlint, Gitleaks). This gate checks
only the cross-language Git/PR invariants those tools cannot observe:
  1. Small-batch PR budgets (with maintainer-only `allow-large-batch` waiver).
  2. Substantive PR description contract (rejecting empty/template placeholders).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

MAX_PROD_ADDED_LINES = 1000
MAX_TOTAL_ADDED_LINES = 2500
MAX_PROD_FILES = 25
LARGE_BATCH_LABEL = "allow-large-batch"

PROD_CODE_EXTENSIONS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".swift", ".go", ".rs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp",
})
LOCKFILE_BASENAMES = frozenset({
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb",
    "uv.lock", "poetry.lock", "pdm.lock", "pipfile.lock", "requirements.lock",
    "requirements-dev.lock", "cargo.lock", "go.sum", "package.resolved",
    "podfile.lock", "gemfile.lock", "composer.lock",
})
GENERATED_SUFFIXES = (
    ".generated.ts", ".generated.py", ".generated.swift",
    ".pb.go", "_pb2.py", "_pb2.pyi", ".snap",
)
GENERATED_BASENAMES = frozenset({"schema.d.ts", "openapi.json"})
TEST_DIR_PARTS = frozenset({"tests", "test", "__tests__", "__mocks__", "fixtures", "e2e"})
TEST_FILE_RE = re.compile(r"(?:^test_.*|_test\.(?:py|go|rs)|\.(?:test|spec)\.[cm]?[jt]sx?|Tests\.swift)$")
PLACEHOLDER_SUBSTRINGS = (
    "Describe the problem, affected authoritative state or trust boundaries",
    "List exact local checks and test commands run, observed pass/fail counts",
)


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout


def _is_excluded_from_budget(rel_path: str) -> bool:
    name = Path(rel_path).name.lower()
    if name in LOCKFILE_BASENAMES or name in GENERATED_BASENAMES:
        return True
    return any(name.endswith(s) for s in GENERATED_SUFFIXES)


def _is_prod_code_path(rel_path: str) -> bool:
    p = Path(rel_path)
    if p.suffix.lower() not in PROD_CODE_EXTENSIONS or _is_excluded_from_budget(rel_path):
        return False
    if any(part.lower() in TEST_DIR_PARTS for part in p.parts[:-1]):
        return False
    return TEST_FILE_RE.search(p.name) is None


def _cat_blob(repo: Path, ref: str, rel_path: str) -> bytes | None:
    spec = f":{rel_path}" if ref == "INDEX" else f"{ref}:{rel_path}"
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-p", spec],
        capture_output=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def _is_binary_blob(repo: Path, head_ref: str, rel_path: str) -> bool:
    """Detect binary files directly from blob NUL bytes, immune to .gitattributes overrides."""
    blob = _cat_blob(repo, head_ref, rel_path)
    return blob is not None and b"\x00" in blob[:8192]


def _resolve_merge_base(repo: Path, base: str, head: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", base, head],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else base


def _count_hidden_text_added_lines(repo: Path, base_ref: str, head_ref: str, rel_path: str) -> int | None:
    """Count added lines when `.gitattributes` (`binary`/`-diff`) suppresses git numstat on text."""
    head_blob = _cat_blob(repo, head_ref, rel_path)
    if head_blob is None or b"\x00" in head_blob[:8192]:
        return None
    head_lines = head_blob.splitlines()
    base_blob = _cat_blob(repo, base_ref, rel_path)
    if base_blob is None or b"\x00" in base_blob[:8192]:
        return len(head_lines)
    base_lines = base_blob.splitlines()
    matcher = difflib.SequenceMatcher(None, base_lines, head_lines, autojunk=False)
    return sum(j2 - j1 for tag, _i1, _i2, j1, j2 in matcher.get_opcodes() if tag in ("replace", "insert"))


def _diff_args(base: str, head: str | None, staged: bool) -> list[str]:
    common = ["diff", "--text", "--no-ext-diff", "--no-textconv", "--no-renames", "--numstat", "-z"]
    if staged:
        return [*common, "--cached"]
    assert head is not None
    return [*common, f"{base}...{head}"]


def parse_numstat(repo: Path, *, base: str, head: str | None, staged: bool) -> list[tuple[int, str]]:
    """Return `(added_lines, rel_path)` for non-binary changed files."""
    raw = _git(repo, *_diff_args(base, head, staged))
    head_ref = "INDEX" if staged else (head or "HEAD")
    base_ref = "HEAD" if staged else _resolve_merge_base(repo, base, head_ref)
    entries: list[tuple[int, str]] = []
    for token in raw.split(b"\x00"):
        if not token:
            continue
        parts = token.split(b"\t", 2)
        if len(parts) != 3:
            continue
        added_b, _deleted_b, path_b = parts
        rel = path_b.decode("utf-8", errors="surrogateescape")
        if added_b == b"-":
            hidden_added = _count_hidden_text_added_lines(repo, base_ref, head_ref, rel)
            if hidden_added is not None:
                entries.append((hidden_added, rel))
            continue
        if _is_binary_blob(repo, head_ref, rel):
            continue
        entries.append((int(added_b), rel))
    return entries


def check_budget(
    entries: list[tuple[int, str]],
    *,
    allow_large_batch: bool = False,
) -> list[str]:
    """Validate PR small-batch ceilings across non-lockfile added lines and prod files."""
    if allow_large_batch:
        return []
    prod_added = 0
    total_added = 0
    prod_files: set[str] = set()
    for added, rel in entries:
        if added <= 0 or _is_excluded_from_budget(rel):
            continue
        total_added += added
        if _is_prod_code_path(rel):
            prod_added += added
            prod_files.add(rel)

    errors: list[str] = []
    if prod_added > MAX_PROD_ADDED_LINES:
        errors.append(
            f"[PR Budget] Added production code lines ({prod_added}) exceed {MAX_PROD_ADDED_LINES} "
            f"-> HOW TO FIX: split into smaller stacked vertical slices (or apply maintainer label '{LARGE_BATCH_LABEL}')."
        )
    if total_added > MAX_TOTAL_ADDED_LINES:
        errors.append(
            f"[PR Budget] Total added non-lockfile lines ({total_added}) exceed {MAX_TOTAL_ADDED_LINES} "
            f"-> HOW TO FIX: split into smaller stacked vertical slices (or apply maintainer label '{LARGE_BATCH_LABEL}')."
        )
    if len(prod_files) > MAX_PROD_FILES:
        errors.append(
            f"[PR Budget] Added/modified production code files ({len(prod_files)}) exceed {MAX_PROD_FILES} "
            f"-> HOW TO FIX: reduce PR blast radius to <= {MAX_PROD_FILES} production files per slice."
        )
    return errors


def check_pr_event_contract(event_path: Path | None) -> tuple[bool, list[str]]:
    """Read GitHub pull_request event metadata; return `(allow_large_batch, errors)`."""
    if event_path is None or not event_path.is_file():
        return False, []
    payload = json.loads(event_path.read_text(encoding="utf-8"))
    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        return False, []

    labels = {
        str(lbl.get("name", ""))
        for lbl in pr.get("labels", [])
        if isinstance(lbl, dict)
    }
    allow_large = LARGE_BATCH_LABEL in labels

    user = pr.get("user")
    login = str(user.get("login", "")) if isinstance(user, dict) else ""
    if login == "dependabot[bot]":
        return allow_large, []

    body = str(pr.get("body") or "").strip()
    errors: list[str] = []
    if not body:
        errors.append(
            "[PR Contract] Pull request description is empty "
            "-> HOW TO FIX: document Risk Tier, change summary, and observed verification evidence."
        )
    elif any(marker in body for marker in PLACEHOLDER_SUBSTRINGS):
        errors.append(
            "[PR Contract] Pull request description still contains unmodified template placeholders "
            "-> HOW TO FIX: replace the template prompts with concrete scope and verification evidence."
        )
    return allow_large, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."), help="Target git repository path.")
    parser.add_argument("--base", default="origin/main", help="Base ref for range comparison.")
    parser.add_argument("--head", default="HEAD", help="Head ref for range comparison.")
    parser.add_argument("--staged", action="store_true", help="Inspect staged index changes instead of base...head.")
    parser.add_argument("--event-path", type=Path, default=None, help="Optional GitHub event JSON path.")
    args = parser.parse_args(argv)

    event_path = args.event_path
    if event_path is None and os.environ.get("GITHUB_EVENT_PATH"):
        event_path = Path(os.environ["GITHUB_EVENT_PATH"])

    allow_large, errors = check_pr_event_contract(event_path)
    entries = parse_numstat(args.repo.resolve(), base=args.base, head=args.head, staged=args.staged)
    errors.extend(check_budget(entries, allow_large_batch=allow_large))

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print("PR budget and contract checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
