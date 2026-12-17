"""Unconditional evergreen wiki, link, RFC lifecycle, glossary, and schema parity gate."""

from __future__ import annotations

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
    "deploy/README.md",
)

REQUIRED_CANONICAL_DOCS: tuple[str, ...] = (
    "TASTE.md",
    "WHITEPAPER.md",
    "PRINCIPLES.md",
    "docs/README.md",
    "docs/architecture/system.md",
    "docs/architecture/glossary.md",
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
    (
        "vertical-fixture-leak",
        re.compile(
            r"\b(?:paper_broker|Sharpe\s+Ratio|sharpe_ratio|brokerage)\b",
            re.IGNORECASE,
        ),
    ),
)

FORBIDDEN_DRIFT_FK_RE = re.compile(
    r"`(org_id|tenant_id|employee_id|work_item_id|approval_id|decision_id"
    r"|task_id|session_id|sourdough_spawn_task|waiting_children|blocked_proposal|is_oci)`"
)

RETIRED_CONCEPT_DRIFT_RE = re.compile(r"\b(?:Merge\s+Gate|workspace\.git)\b")

STALE_PORT_DRIFT_RE = re.compile(
    r"\b(?:AuthProvider|HarnessProvider|StateStore|EventBus|SessionRunner"
    r"|(?:4|Four|5|Five|6|Six|7|Seven|8|Eight|9|Nine)\s+Swappable\s+(?:Infrastructure\s+)?Ports?)\b",
    re.IGNORECASE,
)

STALE_SQL_OR_COMMERCIAL_DRIFT_RE = re.compile(
    r"(?:\binterval\s+'[^']+'|\btenant-editable\b|\bplan-configurable\b|\bsourdough\s+dev\b)",
    re.IGNORECASE,
)

CLOUD_VENDOR_RE = re.compile(
    r"\b(?:Cloudflare|Durable\s+Objects|Amazon\s+Web\s+Services"
    r"|Google\s+Cloud|Microsoft\s+Azure)\b",
    re.IGNORECASE,
)

TRANSIENT_PIN_RE = re.compile(
    r"(?:\bbetas\s*=\s*\[|\.beta\.messages\b"
    r"|\bcompact[-_]20\d{2}(?:-\d{2}-\d{2}|\d{4})\b"
    r"|@[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*@(?:next|beta|alpha|canary|rc)\b)",
    re.IGNORECASE,
)

CODE_OR_LINK_RE = re.compile(r"`[^`\n]+`|(?<!!)\[(?:[^\[\]`]|`[^`\n]+`)+\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
FENCE_RE = re.compile(r"```[\s\S]*?```")
RFC_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.md$")
RFC_PROPOSED_RE = re.compile(r"^\s*-\s*\*\*Status:\*\*\s*Proposed\s*$", re.MULTILINE)

STORAGE_TOTAL_RE = re.compile(
    r"^##\s+3\.\s+Canonical Relational Schema\s+\((\d+)\s+Tables\)\s*$",
    re.MULTILINE,
)
STORAGE_SUBSECTION_RE = re.compile(r"^###\s+3\.[12]\s+.*?\(`(\d+)`", re.MULTILINE)
STORAGE_TABLE_ROW_RE = re.compile(r"^\|\s*\*\*`([a-z][a-z0-9_]*)`\*\*\s*\|", re.MULTILINE)

PORTS_SECTION_RE = re.compile(
    r"^##\s+4\.\s+Open-Core Boundary\s+&\s+"
    r"(One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten|\d+)"
    r"\s+Swappable Infrastructure Ports\s*$",
    re.MULTILINE,
)
PORT_ROW_RE = re.compile(r"^\|\s*\*\*`([A-Z][A-Za-z0-9]+)`\*\*\s*\|", re.MULTILINE)

WORD_TO_INT: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}


def _slugify_heading(text: str) -> str:
    """Match GitHub-Flavored Markdown heading anchor generation."""
    cleaned = re.sub(r"`([^`]*)`", r"\1", text)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = cleaned.strip().lower()
    cleaned = re.sub(r"[^\w\s-]", "", cleaned)
    return cleaned.replace(" ", "-")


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
    files = [candidate for rel in DOC_GLOBS if (candidate := repo_root / rel).is_file()]
    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        files.extend(sorted(docs_dir.rglob("*.md")))
    return files


def _is_rfc_file(rel: str) -> bool:
    return rel.startswith("docs/rfcs/") and rel != "docs/rfcs/README.md"


def _find_pattern_matches(
    rel: str,
    text: str,
    pattern: re.Pattern[str],
    message_template: str,
) -> list[str]:
    issues: list[str] = []
    for match in pattern.finditer(text):
        line_no = text.count("\n", 0, match.start()) + 1
        token = match.group(0)
        issues.append(
            f"{rel}:{line_no}: {message_template.format(token=token, repr_token=repr(token))}"
        )
    return issues


def _check_storage_table_parity(storage_path: Path) -> list[str]:
    """Ensure declared table counts in docs/platform/storage.md match actual schema rows."""
    text = storage_path.read_text(encoding="utf-8")
    total_match = STORAGE_TOTAL_RE.search(text)
    if not total_match:
        return [
            (
                "docs/platform/storage.md: missing required "
                "'## 3. Canonical Relational Schema (<N> Tables)' heading."
            )
        ]

    declared_total = int(total_match.group(1))
    section_start = total_match.start()
    next_h2 = re.search(r"^##\s+4\.", text[total_match.end() :], re.MULTILINE)
    section_end = total_match.end() + next_h2.start() if next_h2 else len(text)
    section_text = text[section_start:section_end]

    sub_counts = [int(m.group(1)) for m in STORAGE_SUBSECTION_RE.finditer(section_text)]
    actual_rows = STORAGE_TABLE_ROW_RE.findall(section_text)
    problems: list[str] = []

    if len(sub_counts) < 2:
        problems.append(
            "docs/platform/storage.md: expected both 3.1 and 3.2 subsection "
            "table counts in backticks (`<N>`)."
        )
    elif sum(sub_counts) != declared_total:
        joined = " + ".join(map(str, sub_counts))
        problems.append(
            f"docs/platform/storage.md: subsection table counts "
            f"({joined} = {sum(sub_counts)}) do not match declared total ({declared_total})."
        )
    if len(actual_rows) != declared_total:
        problems.append(
            f"docs/platform/storage.md: actual schema table row count ({len(actual_rows)}) "
            f"does not match declared total ({declared_total})."
        )

    seen: set[str] = set()
    for table_name in actual_rows:
        if table_name in seen:
            problems.append(
                f"docs/platform/storage.md: duplicate schema table entry '{table_name}'."
            )
        seen.add(table_name)
    return problems


def _check_port_table_parity(system_path: Path) -> list[str]:
    """Ensure declared port count in docs/architecture/system.md matches actual rows."""
    text = system_path.read_text(encoding="utf-8")
    match = PORTS_SECTION_RE.search(text)
    if not match:
        return [
            (
                "docs/architecture/system.md: missing required "
                "'## 4. Open-Core Boundary & <Count> Swappable Infrastructure Ports' heading."
            )
        ]

    raw_count = match.group(1).lower()
    declared_count = WORD_TO_INT[raw_count] if raw_count in WORD_TO_INT else int(raw_count)
    next_h2 = re.search(r"^##\s+5\.", text[match.end() :], re.MULTILINE)
    section_end = match.end() + next_h2.start() if next_h2 else len(text)
    actual_ports = PORT_ROW_RE.findall(text[match.end() : section_end])
    problems: list[str] = []

    if len(actual_ports) != declared_count:
        problems.append(
            f"docs/architecture/system.md: actual Swappable Infrastructure Port row count "
            f"({len(actual_ports)}) does not match declared count ({declared_count})."
        )
    seen: set[str] = set()
    for port_name in actual_ports:
        if port_name in seen:
            problems.append(
                f"docs/architecture/system.md: duplicate Infrastructure Port entry '{port_name}'."
            )
        seen.add(port_name)
    return problems


def _check_orphan_docs(repo_root: Path, doc_files: list[Path]) -> list[str]:
    """Ensure every non-RFC evergreen page under docs/ is linked from docs/README.md."""
    readme_path = repo_root / "docs" / "README.md"
    if not readme_path.is_file():
        return []
    readme_text = FENCE_RE.sub("", readme_path.read_text(encoding="utf-8"))
    linked_paths: set[Path] = set()
    for match in CODE_OR_LINK_RE.finditer(readme_text):
        if match.group(1) is None:
            continue
        raw_target = match.group(1).strip().split()[0]
        if not raw_target or raw_target.startswith(("http://", "https://", "mailto:", "tel:")):
            continue
        target_path_str, _, _ = raw_target.partition("#")
        if target_path_str:
            linked_paths.add((readme_path.parent / target_path_str).resolve())

    readme_resolved = readme_path.resolve()
    problems: list[str] = []
    for path in doc_files:
        rel = path.relative_to(repo_root).as_posix()
        if not rel.startswith("docs/") or path.resolve() == readme_resolved or _is_rfc_file(rel):
            continue
        if path.resolve() not in linked_paths:
            problems.append(f"{rel}: orphan documentation file not linked from docs/README.md.")
    return problems


def _check_rfc_rules(path: Path, rel: str, text: str) -> list[str]:
    problems: list[str] = []
    if not RFC_FILENAME_RE.match(path.name):
        problems.append(
            f"{rel}: RFC filenames under docs/rfcs/ MUST use lowercase kebab-case "
            "('^[a-z0-9][a-z0-9-]*\\.md$')."
        )
    if not RFC_PROPOSED_RE.search(text):
        problems.append(
            f"{rel}: RFC files under docs/rfcs/ MUST declare '- **Status:** Proposed' "
            "(fold merged RFCs into owning wiki pages and delete the RFC file)."
        )
    return problems


def _check_doc_content(path: Path, rel: str, text: str) -> list[str]:
    problems: list[str] = []
    for label, pattern in BANNED_PATTERNS:
        problems.extend(
            _find_pattern_matches(rel, text, pattern, f"banned token ({label}): {{repr_token}}")
        )

    if _is_rfc_file(rel):
        problems.extend(_check_rfc_rules(path, rel, text))

    if rel.startswith("docs/") and rel != "docs/architecture/glossary.md":
        problems.extend(
            _find_pattern_matches(
                rel,
                text,
                FORBIDDEN_DRIFT_FK_RE,
                "forbidden drift identifier {token} "
                "(use canonical names from docs/architecture/glossary.md).",
            )
        )
        problems.extend(
            _find_pattern_matches(
                rel,
                text,
                RETIRED_CONCEPT_DRIFT_RE,
                "retired stale concept {repr_token} "
                "(use Verification Gate / company.git from docs/architecture/glossary.md).",
            )
        )

    problems.extend(
        _find_pattern_matches(
            rel,
            text,
            CLOUD_VENDOR_RE,
            "cloud vendor name {repr_token} in Core documentation "
            "(keep open-source Core docs 100% vendor-neutral).",
        )
    )

    problems.extend(
        _find_pattern_matches(
            rel,
            text,
            STALE_PORT_DRIFT_RE,
            "stale infrastructure port reference {repr_token} "
            "(Core defines Three Swappable Infrastructure Ports on embedded SQLite WAL "
            "and a harness-native Company OS).",
        )
    )
    problems.extend(
        _find_pattern_matches(
            rel,
            text,
            STALE_SQL_OR_COMMERCIAL_DRIFT_RE,
            "stale SQL/commercial drift token {repr_token} in Core documentation "
            "(keep Core docs SQLite-native and free of commercial/tenant phrasing).",
        )
    )
    problems.extend(
        _find_pattern_matches(
            rel,
            text,
            TRANSIENT_PIN_RE,
            "transient beta/preview pin {repr_token} in evergreen documentation "
            "(keep ephemeral provider beta headers and preview dist-tags "
            "strictly in adapter code or package manifests).",
        )
    )
    return problems


def _check_doc_links(
    path: Path,
    rel: str,
    text: str,
    anchor_cache: dict[Path, set[str]],
) -> list[str]:
    problems: list[str] = []
    stripped = FENCE_RE.sub("", text)
    for match in CODE_OR_LINK_RE.finditer(stripped):
        if match.group(1) is None:
            continue
        raw_target = match.group(1).strip().split()[0]
        if not raw_target or raw_target.startswith(("http://", "https://", "mailto:", "tel:")):
            continue
        target_path_str, _, fragment = raw_target.partition("#")
        target_path = (
            (path.parent / target_path_str).resolve() if target_path_str else path.resolve()
        )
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
    return problems


def check_repository_docs(repo_root: Path = ROOT) -> list[str]:
    """Validate evergreen wiki links, RFC lifecycle, hygiene, and schema/port parity."""
    doc_files = _collect_doc_files(repo_root)
    doc_texts: dict[Path, tuple[str, str]] = {}
    anchor_cache: dict[Path, set[str]] = {}
    problems: list[str] = []

    for path in doc_files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(repo_root).as_posix()
        doc_texts[path] = (rel, text)
        anchor_cache[path.resolve()] = _extract_anchors(text)
        problems.extend(_check_doc_content(path, rel, text))

    for path, (rel, text) in doc_texts.items():
        problems.extend(_check_doc_links(path, rel, text, anchor_cache))

    problems.extend(
        f"{rel}: missing required canonical documentation file."
        for rel in REQUIRED_CANONICAL_DOCS
        if not (repo_root / rel).is_file()
    )

    storage_doc = repo_root / "docs" / "platform" / "storage.md"
    if storage_doc.is_file():
        problems.extend(_check_storage_table_parity(storage_doc))
    system_doc = repo_root / "docs" / "architecture" / "system.md"
    if system_doc.is_file():
        problems.extend(_check_port_table_parity(system_doc))

    problems.extend(_check_orphan_docs(repo_root, doc_files))
    return problems


if __name__ == "__main__":
    issues = check_repository_docs(ROOT)
    for issue in issues:
        sys.stderr.write(f"{issue}\n")
    if issues:
        sys.exit(1)
    sys.stdout.write("Evergreen documentation checks passed.\n")
