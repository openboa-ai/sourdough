"""Unconditional evergreen wiki, link, RFC lifecycle, and AST parity gate."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

DOC_GLOBS: tuple[str, ...] = (
    "TASTE.md",
    "WHITEPAPER.md",
    "PRINCIPLES.md",
    "README.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "src/AGENTS.md",
    "apps/client/AGENTS.md",
    "apps/client/README.md",
    "apps/desktop/README.md",
)

REQUIRED_CANONICAL_DOCS: tuple[str, ...] = (
    "TASTE.md",
    "WHITEPAPER.md",
    "PRINCIPLES.md",
    "docs/README.md",
)

BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("milestone-wave", re.compile(r"\bwave[-_\s]?\d+", re.IGNORECASE)),
    ("milestone-phase", re.compile(r"\bphase[-_\s]?\d+[a-z]?\b", re.IGNORECASE)),
    ("milestone-slice", re.compile(r"\bslice[-_\s]?\d+[a-z]?\b", re.IGNORECASE)),
    ("milestone-track", re.compile(r"\btrack[-_\s]?[a-d]\b", re.IGNORECASE)),
    ("zero-base-scaffold", re.compile(r"\bzero[-_\s]base\b", re.IGNORECASE)),
    ("requirement-tag", re.compile(r"\bREQ-[A-Z0-9]+-\d+\b")),
    ("chronological-adr", re.compile(r"\bADR-\d+\b")),
    ("pr-diary", re.compile(r"\bPR\s*#\d+\b")),
    ("hillclimb-jargon", re.compile(r"\bhill[-_\s]?climb(?:ing)?\b", re.IGNORECASE)),
    ("vertical-fixture-leak", re.compile(r"\b(?:paper_broker|Sharpe\s+Ratio)\b", re.IGNORECASE)),
)

LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
FENCE_RE = re.compile(r"```[\s\S]*?```")
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


def _slugify_heading(text: str) -> str:
    cleaned = re.sub(r"`([^`]*)`", r"\1", text)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = cleaned.strip().lower()
    cleaned = re.sub(r"[^\w\s-]", "", cleaned)
    cleaned = re.sub(r"\s+", "-", cleaned)
    return cleaned


def _extract_anchors(markdown: str) -> set[str]:
    stripped = FENCE_RE.sub("", markdown)
    counts: dict[str, int] = {}
    anchors: set[str] = set()
    for match in HEADING_RE.finditer(stripped):
        base = _slugify_heading(match.group(1))
        if not base:
            continue
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        anchors.add(base if seen == 0 else f"{base}-{seen}")
    return anchors


def _collect_doc_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in DOC_GLOBS:
        candidate = repo_root / rel
        if candidate.is_file():
            files.append(candidate)
    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        files.extend(sorted(docs_dir.rglob("*.md")))
    return files


def _count_core_tables(repo_root: Path) -> int:
    storage_dir = repo_root / "src" / "sourdough" / "foundation" / "storage"
    total = 0
    for name in ("schema.py", "schema_work.py", "schema_ledger.py"):
        path = storage_dir / name
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "Table"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                total += 1
    return total


def _count_builtin_actions(repo_root: Path) -> int:
    names: set[str] = set()
    handlers_dir = repo_root / "src" / "sourdough" / "company" / "handlers"
    sources: list[Path] = []
    if handlers_dir.is_dir():
        sources.extend(sorted(handlers_dir.glob("*.py")))
    catalog = repo_root / "src" / "sourdough" / "company" / "connectors" / "catalog.py"
    if catalog.is_file():
        sources.append(catalog)
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else ""
            )
            if func_name not in {"ActionDescriptor", "_desc"}:
                continue
            name_val: str | None = None
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                name_val = node.args[0].value
            else:
                for kw in node.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        name_val = kw.value.value
                        break
            if name_val and "." in name_val and "<" not in name_val:
                names.add(name_val)
    return len(names)


def check_repository_docs(repo_root: Path = ROOT) -> list[str]:
    problems: list[str] = []
    doc_files = _collect_doc_files(repo_root)
    anchor_cache: dict[Path, set[str]] = {}

    for path in doc_files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(repo_root).as_posix()
        anchor_cache[path.resolve()] = _extract_anchors(text)

        # 1. Banned chronological/scaffold/leak tokens
        for label, pattern in BANNED_PATTERNS:
            for m in pattern.finditer(text):
                line_no = text.count("\n", 0, m.start()) + 1
                problems.append(f"{rel}:{line_no}: banned token ({label}): {m.group(0)!r}")

        # 2. RFC lifecycle enforcement
        if rel.startswith("docs/engineering/rfcs/") and rel != "docs/engineering/rfcs/README.md":
            if not re.search(r"^\s*-\s*\*\*Status:\*\*\s*Proposed\s*$", text, re.MULTILINE):
                problems.append(
                    f"{rel}: RFC files under docs/engineering/rfcs/ MUST declare '- **Status:** Proposed' "
                    "(fold merged RFCs into owning wiki pages and delete the RFC file)."
                )

    # 3. Internal Markdown link and anchor validation
    for path in doc_files:
        text = INLINE_CODE_RE.sub("", FENCE_RE.sub("", path.read_text(encoding="utf-8")))
        rel = path.relative_to(repo_root).as_posix()
        for m in LINK_RE.finditer(text):
            raw_target = m.group(1).strip().split()[0]
            if not raw_target or raw_target.startswith(("http://", "https://", "mailto:", "tel:")):
                continue
            target_path_str, _, fragment = raw_target.partition("#")
            target_path = (path.parent / target_path_str).resolve() if target_path_str else path.resolve()
            if not target_path.exists():
                problems.append(f"{rel}: broken link target '{raw_target}'")
                continue
            if fragment and target_path.suffix == ".md":
                anchors = anchor_cache.get(target_path)
                if anchors is None:
                    anchors = _extract_anchors(target_path.read_text(encoding="utf-8"))
                    anchor_cache[target_path] = anchors
                if fragment not in anchors:
                    problems.append(f"{rel}: broken anchor '#{fragment}' in '{raw_target}'")

    # 4. Required canonical anchor documents
    for rel in REQUIRED_CANONICAL_DOCS:
        if not (repo_root / rel).is_file():
            problems.append(f"{rel}: missing required canonical documentation file.")

    # 5. Single-owner AST parity checks against live src/sourdough/
    schema_ref = repo_root / "docs" / "reference" / "schema-and-config.md"
    if schema_ref.is_file():
        actual_tables = _count_core_tables(repo_root)
        schema_text = schema_ref.read_text(encoding="utf-8")
        if f"## 1. Core Database Tables ({actual_tables} Tables in `CORE_METADATA`)" not in schema_text:
            problems.append(
                f"docs/reference/schema-and-config.md: expected live Core table count ({actual_tables}) "
                "in '## 1. Core Database Tables (...)' heading."
            )

    actions_ref = repo_root / "docs" / "reference" / "cli-and-actions.md"
    if actions_ref.is_file():
        actual_actions = _count_builtin_actions(repo_root)
        actions_text = actions_ref.read_text(encoding="utf-8")
        if f"## 3. Built-In Action Catalog ({actual_actions} Total)" not in actions_text:
            problems.append(
                f"docs/reference/cli-and-actions.md: expected live built-in action count ({actual_actions}) "
                "in '## 3. Built-In Action Catalog (...)' heading."
            )

    return problems


if __name__ == "__main__":
    issues = check_repository_docs(ROOT)
    for issue in issues:
        print(issue, file=sys.stderr)
    if issues:
        sys.exit(1)
    print("Evergreen documentation checks passed.")
