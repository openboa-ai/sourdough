"""Cross-language PR batch budget and PR contract gate (stdlib-only).

Language-level static analysis (suppression bans, skipped tests, complexity,
layer DAGs, and SAST) belongs strictly in native language floor tools (Ruff,
Biome, SwiftLint, OSV-Scanner, Zizmor, Actionlint, Gitleaks). This gate checks
only the cross-language Git/PR invariants those tools cannot observe:
  1. Small-batch PR budgets (with maintainer-only `allow-large-batch` waiver).
  2. Risk routing, PR evidence and published commit subjects.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

# In isolated mode the script directory is absent. Load the trusted sibling,
# never an implementation from --repo or the current working directory.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_conventions as conventions

MAX_PROD_ADDED_LINES = 1000
MAX_TOTAL_ADDED_LINES = 2500
MAX_PROD_FILES = 25
LARGE_BATCH_LABEL = "allow-large-batch"
CHANGE = r"docs/changes/[a-z][a-z0-9]*(?:-[a-z0-9]+)*/"
CHANGE_FILE = re.compile(rf"{CHANGE}(?:spec\.md|test_[a-z0-9_]+\.py)")
REFERENCE = re.compile(rf"(?<![\w./-]){CHANGE}spec\.md(?=$|[\s`,)#\]]|\.(?:\s|$))")

PROD_CODE_EXTENSIONS = frozenset({
    ".py", ".pyw", ".pyi", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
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
PROTECTED = (
    ".github/", ".gitleaks", ".agents/skills/", ".claude/skills/", "tools/", "evals/", "templates/",
    "specs/formal/", "schemas/", "docs/security/", "docs/data/",
)
GOVERNANCE = frozenset({
    ".gitattributes", "AGENTS.md", "CLAUDE.md", "WHITEPAPER.md", "PRINCIPLES.md", "TASTE.md",
    "SECURITY.md", "CONTRIBUTING.md", "CODEOWNERS", "pyproject.toml", "package.json", "Cargo.toml",
    "Package.swift", "go.mod", "requirements.txt", "requirements.in", "setup.cfg", "setup.py",
    "biome.json", "tsconfig.json", "mypy.ini", ".gitignore",
})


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


def parse_numstat(
    repo: Path, *, base: str, head: str | None, staged: bool, changes: dict[str, int | None] | None = None,
) -> list[tuple[int, str]]:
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
        added_b, deleted_b, path_b = parts
        rel = path_b.decode("utf-8", errors="surrogateescape")
        # Risk includes deletions, binary files and lockfiles even when the line budget excludes them.
        if changes is not None:
            changes[rel] = None if added_b == b"-" else int(added_b) + int(deleted_b)
        if added_b == b"-":
            hidden_added = _count_hidden_text_added_lines(repo, base_ref, head_ref, rel)
            if hidden_added is not None:
                entries.append((hidden_added, rel))
            continue
        if _is_binary_blob(repo, head_ref, rel):
            if changes is not None:
                changes[rel] = None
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


SENSITIVE = frozenset({
    "auth", "security", "secret", "secrets", "credentials", "access", "permission", "permissions",
    "policy", "rls", "migration", "migrations", "schema", "schemas", "payment", "payments", "billing",
    "ledger", "crypto", "release", "deploy", "infra",
})


def minimum_tier(changes: dict[str, int | None]) -> int:
    for path in changes:
        name = Path(path).name
        if (path.startswith(PROTECTED) or name in GOVERNANCE or name.lower() in LOCKFILE_BASENAMES
                or not SENSITIVE.isdisjoint(re.split("[./_-]", path.lower()))
                or path in {"docs/sdlc.md", "docs/architecture.md"} or path.endswith(".schema.json")):
            return 3
    if any(CHANGE_FILE.fullmatch(path) or path.startswith("docs/interfaces/") for path in changes):
        return 2
    counts = [n for n in changes.values() if n is not None]
    return 1 if len(counts) == len(changes) <= 3 and sum(counts) <= 80 else 2


def valid_command(value: str) -> bool:
    match = re.fullmatch(r"`([^`]+)`", value)
    if not match or not conventions.substantive(match[1]):
        return False
    try:
        argv = shlex.split(match[1])
    except ValueError:
        return False
    if not argv or Path(argv[0]).name in {"true", "false", "echo", "printf", ":", "tests", "checks"}:
        return False
    return len(argv) > 1 or Path(argv[0]).name not in {"git", "python", "python3", "npm", "cargo", "go"}


def valid_observation(value: str) -> bool:
    observed = re.fullmatch(r"exit ([0-9]{1,3}), (.+)", value)
    if not observed or int(observed[1]) > 255:
        return False
    if re.fullmatch(r"(?:all )?(?:checks|tests) (?:passed|failed)[.!]?", observed[2], re.I):
        return False
    return conventions.substantive(observed[2]) or bool(re.fullmatch(r"\d+ (?:passed|failed|통과|실패)", observed[2]))


def read_fields(body: str) -> dict[str, str]:
    visible = re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.S)
    visible = re.sub(r"^ {0,3}(```+|~~~+).*?(?:^ {0,3}\1[ \t]*$|\Z)", "", visible, flags=re.M | re.S)
    names = ("Tier", "Scope", "Design", "Alternative", "Risk", "Recovery", "Revision", "Command", "Observed")
    fields: dict[str, str] = {}
    for line in visible.splitlines():
        key, _, value = line.removeprefix("- ").partition(":")
        if key in names:
            if key in fields:
                raise ValueError(f"Keep exactly one {key} field.")
            fields[key] = value.strip()
    return fields


def body_errors(body: str, minimum: int) -> list[str]:
    try:
        fields = read_fields(body)
    except ValueError as exc:
        return [str(exc)]
    tier = fields.get("Tier")
    if tier not in ("1", "2", "3") or int(tier) < minimum:
        return [f"Choose a single Tier (1, 2 or 3). This diff requires at least Tier {minimum}."]
    errors = []
    required = ["Scope", "Design", "Risk", "Recovery"]
    if tier != "1" or fields.get("Alternative"):
        required.append("Alternative")
    for key in required:
        value = fields.get(key, "")
        issue = key == "Design" and re.fullmatch(r"#[1-9][0-9]*", value)
        if not issue and not conventions.substantive(value):
            errors.append(f"Give concrete {key} details. See CONTRIBUTING.md.")
    if not valid_command(fields.get("Command", "")):
        errors.append("Put a reproducible Command in backticks.")
    if not re.fullmatch("[0-9a-f]{40}", fields.get("Revision", "")):
        errors.append("Give the full verified head in Revision. Regenerate facts with tools/verify.py --base BASE --pr.")
    if not valid_observation(fields.get("Observed", "")):
        errors.append("Give Observed output including exit status, e.g. exit 0, 8 passed and 0 skipped.")
    return errors


def design_floor(spec, paths):
    """A proposal and its tests inherit the risk of the component they intend to change."""
    return minimum_tier(dict.fromkeys([spec, *paths], 0))


def changed_plans(changes):
    return {p.rsplit("/", 1)[0] + "/spec.md" for p in changes if CHANGE_FILE.fullmatch(p)}


def declaration(repo, tree, spec):
    text = _git(repo, "cat-file", "blob", f"{tree}:{spec}").decode()
    block, = re.findall(r"^```toml\n(.*?)^```$", text, re.M | re.S)
    return tomllib.loads(block)


def prior_floor(repo, base, required):
    """Keep the original risk when a proposal is withdrawn, renamed or narrowed."""
    if not required:
        return 1
    paths = _git(repo, "ls-tree", "-rz", "--name-only", base, "--", "docs/changes/").decode().split("\0")
    return max((design_floor(p, declaration(repo, base, p)["paths"]) for p in required.intersection(paths)), default=1)


def review_inputs(repo, head, changes, required):
    """Read committed declarations. The design job validates the complete contracts."""
    owners: dict[str, set[str]] = {}
    floor = minimum_tier(changes)
    paths = _git(repo, "ls-tree", "-rz", "--name-only", head, "--", "docs/changes/").decode().split("\0")
    for spec in paths:
        if not re.fullmatch(rf"{CHANGE}spec\.md", spec):
            continue
        data = declaration(repo, head, spec)
        if spec in required:
            floor = max(floor, design_floor(spec, data["paths"]))
        if data["state"] == "active":
            for path in changes.keys() & set(data["paths"]):
                owners.setdefault(path, set()).add(spec)
    return owners, floor


def design_errors(body: str, changes: dict[str, int | None], repo: Path, head: str) -> list[str]:
    cited = set(REFERENCE.findall(read_fields(body)["Design"]))
    # Withdrawing a plan still requires naming it even though its file is gone from the head.
    required = changed_plans(changes)
    owners, floor = review_inputs(repo, head, changes, required)
    errors = [f"Include {spec} in Design for its changed plan or tests." for spec in sorted(required - cited)]
    if int(read_fields(body)["Tier"]) < floor:
        errors.append(f"The proposed component needs at least Tier {floor}. Check its declared paths.")
    for path, options in sorted(owners.items()):
        if not options & cited:
            errors.append(f"Include an active design for {path!r} in Design. Choose from {sorted(options)}.")
    return errors


def submission_errors(body, changes, repo, head, base):
    prior = prior_floor(repo, base, changed_plans(changes))
    errors = body_errors(body, max(prior, minimum_tier(changes)))
    if errors:
        return errors
    fields = read_fields(body)
    if fields["Revision"] != head:
        errors.append("Revision differs from the PR head. Verify the new revision and refresh the evidence.")
    generated = re.search(r"local checks on ([0-9a-f]+) covering (\d+) changed paths", fields["Observed"])
    if generated and (generated[1] != head or int(generated[2]) != len(changes)):
        errors.append("Observed revision or path count is stale. Regenerate the checked draft.")
    return errors + design_errors(body, changes, repo, head)


def check_pr_event_contract(
    event_path: Path | None, changes: dict[str, int | None], repo: Path, head: str, base: str,
) -> tuple[bool, list[str]]:
    """Apply the size exception independently of the contribution requirements."""
    if event_path is None and os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return False, []
    if event_path is None or not event_path.is_file():
        return False, ["Missing PR event."]
    event = json.loads(event_path.read_text(encoding="utf-8"))
    pr = event.get("pull_request")
    if not isinstance(pr, dict):
        return False, ["Expected pull_request metadata."]
    allow_large = any(label.get("name") == LARGE_BATCH_LABEL for label in pr.get("labels", []))
    errors = conventions.errors("pull_request", event)
    if not conventions.dependabot(event):
        errors.extend(submission_errors(pr.get("body") or "", changes, repo, head, base))
    return allow_large, errors


def commit_errors(repo: Path, base: str, head: str) -> list[str]:
    """Use actual parentage to exempt merges. Read the first physical line, never Git's folded subject."""
    if _git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
        return ["Fetch full history before checking published commits."]
    raw = _git(repo, "log", "-z", "--no-merges", "--format=%H%x00%B", f"{base}..{head}", "--")
    if not raw:
        return ["Expected at least one non-merge commit in the proposed range."]
    parts = raw.removesuffix(b"\0").split(b"\0")
    errors = []
    for oid, message in zip(parts[::2], parts[1::2], strict=True):
        subject = message.partition(b"\n")[0].decode("utf-8", "replace")
        if not conventions.valid_subject(subject):
            errors.append(f"Commit {oid[:12].decode()} needs a concrete conventional subject up to 100 characters.")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."), help="Target git repository path.")
    parser.add_argument("--base", default="origin/main", help="Base ref for range comparison.")
    parser.add_argument("--head", default="HEAD", help="Head ref for range comparison.")
    parser.add_argument("--staged", action="store_true", help="Inspect staged index changes instead of base...head.")
    parser.add_argument("--event-path", type=Path, default=None, help="Optional GitHub event JSON path.")
    parser.add_argument("--body", type=Path, help="Validate a local PR body against the committed head.")
    args = parser.parse_args(argv)

    event_path = args.event_path
    if event_path is None and os.environ.get("GITHUB_EVENT_PATH") and os.environ.get("GITHUB_EVENT_NAME") != "push":
        event_path = Path(os.environ["GITHUB_EVENT_PATH"])

    repo = args.repo.resolve()
    changes: dict[str, int | None] = {}
    try:
        entries = parse_numstat(repo, base=args.base, head=args.head, staged=args.staged, changes=changes)
        history = [] if args.staged else commit_errors(repo, args.base, args.head)
        base = args.base if args.staged else _resolve_merge_base(repo, args.base, args.head)
        allow_large, errors = check_pr_event_contract(event_path, changes, repo, args.head, base)
        if args.body:
            if args.staged:
                raise ValueError("A PR needs a committed head.")
            sha = _git(repo, "rev-parse", "--verify", "--end-of-options", args.head + "^{commit}").decode().strip()
            errors.extend(submission_errors(args.body.read_text(encoding="utf-8"), changes, repo, sha, base))
        errors.extend(history)
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        print(f"Cannot verify PR history or metadata: {exc}", file=sys.stderr)
        return 1
    errors.extend(check_budget(entries, allow_large_batch=allow_large))

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print("PR budget and contract checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
