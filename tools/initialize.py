"""Initialize destination-specific files in a local GitHub template checkout."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

SEED_NAME = "Repository starter"
SEED_DESCRIPTION = "A starting point for projects with pull-request checks, secret scanning and repeatable GitHub settings."
HELP = "https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability"
LEGACY_PATHS = ("/.github/", "/.gitattributes", "/.gitleaks*", "/SECURITY.md", "/tools/")
DESIGN_PATHS = LEGACY_PATHS + (
    "/WHITEPAPER.md", "AGENTS.md", "CLAUDE.md", "/docs/changes/",
    "/.agents/skills/", "/.claude/skills/", "/evals/",
    "/templates/design/", "/docs/README.md", "/PRINCIPLES.md", "/TASTE.md", "/docs/sdlc.md",
)
DOCUMENT_PATHS = DESIGN_PATHS + ("/templates/docs/", "/docs/")
OWNER_PATHS = DOCUMENT_PATHS + ("/templates/", "/CONTRIBUTING.md", "/.gitignore")
STATE = ".github/starter.json"
CODING_TEMPLATES_DIR = Path("templates/coding")
# Examples only. The component's installed toolchain and project runner own execution.
NATIVE_EXAMPLES = {
    "python": ["ruff format --check .", "ruff check .", "mypy --strict .", "python -m pytest"],
    "rust": ["cargo fmt --all -- --check", "cargo clippy --all-targets -- -D warnings", "cargo test"],
    "swift": ["swiftlint lint --strict", "swift build", "swift test"],
    "typescript": ["biome check .", "tsc --noEmit", "npm test"],
}
SCOPED_VERIFICATION_STUB = (
    "\n---\n\n"
    "## Scoped Verification (This Repository)\n\n"
    "Add this repository's concrete format, lint, typecheck, and architecture verification commands below.\n"
)


def regular_path(root, relative):
    path = root / relative
    if path.resolve() != path or (path.exists() and not path.is_file()):
        raise ValueError(f"Expected a regular project file: {relative}")
    return path


def blocks(meta):
    owner = meta["reviewer"] if meta else "@SonSangjoon"
    name = meta["repo"].split("/")[1] if meta else SEED_NAME
    description = meta["description"] if meta else SEED_DESCRIPTION
    # Preserve the exact managed heading of previously installed briefs.
    brief = f"# {name}" if meta and meta.get("brief_header") == "title" else f"# {name}\n\n{description}"
    url = f'https://github.com/{meta["repo"]}/security/advisories/new' if meta else HELP
    report = (f"Send a private report to the maintainers using [GitHub private vulnerability reporting]({url})."
              if meta else "Open this repository's **Security** tab and select **Report a vulnerability** to contact its maintainers privately.")
    return (
        ("README.md", "<!-- starter:project -->", "<!-- /starter:project -->", f"# {name}\n\n{description}"),
        ("AGENTS.md", "<!-- starter:project -->", "<!-- /starter:project -->", f"# {name}" if meta else f"# {name}\n\n{description}"),
        ("WHITEPAPER.md", "<!-- starter:project -->", "<!-- /starter:project -->", brief),
        ("SECURITY.md", "<!-- starter:report -->", "<!-- /starter:report -->", report),
        (".github/CODEOWNERS", "# starter:owners", "# /starter:owners", "\n".join(f"{p} {owner}" for p in OWNER_PATHS)),
        (".github/ISSUE_TEMPLATE/config.yml", "    # starter:report", "    # /starter:report", "    url: " + url),
    )


def managed_block(text, start, end, previous, wanted, filename, *, extra_allowed=()):
    lines = text.splitlines(keepends=True)
    for marker in (start, end):
        if sum(line.rstrip("\r\n") == marker for line in lines) != 1:
            raise ValueError(f"Missing or ambiguous marker in {filename}")
    begin, finish = (next(i for i, line in enumerate(lines) if line.rstrip("\r\n") == mark)
                     for mark in (start, end))
    allowed = {previous + "\n", wanted + "\n", *(value + "\n" for value in extra_allowed)}
    current = "".join(lines[begin + 1:finish]).replace("\r\n", "\n")
    if begin >= finish or current not in allowed:
        raise ValueError(f"Preserve local edits in {filename}. Reconcile its managed block before initializing.")
    if current == wanted + "\n":
        return text
    newline = "\r\n" if lines[begin].endswith("\r\n") else "\n"
    return "".join(lines[:begin + 1]) + (wanted + "\n").replace("\n", newline) + "".join(lines[finish:])


def parse_lang_spec(spec):
    lang, sep, raw_dir = spec.partition("=")
    lang = lang.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", lang):
        raise ValueError(f"Invalid language identifier: {spec!r}")
    if not sep:
        return lang, "src"
    cleaned = raw_dir.strip()
    if cleaned in ("", "."):
        return lang, "."
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        raise ValueError(f"Target directory must be a clean relative path inside the repository: {spec!r}")
    return lang, posix.as_posix()


def load_coding_contract(root, lang):
    templates_root = (root / CODING_TEMPLATES_DIR).resolve()
    template_path = (templates_root / f"{lang}.md").resolve()
    if template_path.parent != templates_root or not template_path.is_file():
        available = sorted(
            p.stem for p in templates_root.glob("*.md") if p.name != "README.md"
        ) if templates_root.is_dir() else []
        raise ValueError(f"Unknown language template {lang!r}. Available: {', '.join(available) or 'none'}")
    text = template_path.read_text(encoding="utf-8")
    start = f"<!-- coding:{lang}:managed:start -->"
    end = f"<!-- coding:{lang}:managed:end -->"
    lines = text.splitlines(keepends=True)
    if sum(line.rstrip("\r\n") == start for line in lines) != 1 or sum(line.rstrip("\r\n") == end for line in lines) != 1:
        raise ValueError(f"Coding template {template_path.relative_to(root)} must contain exactly one managed block.")
    begin = lines.index(start + "\n")
    finish = lines.index(end + "\n")
    if begin >= finish:
        raise ValueError(f"Malformed managed block markers in {template_path.relative_to(root)}")
    return start, end, "".join(lines[begin:finish + 1])


def block_id(text):
    return hashlib.sha256(text.rstrip("\r\n").encode("utf-8")).hexdigest()


def apply_coding_contract(existing_text, start, end, block_text, rel_filename, installed=None):
    if existing_text is None:
        return block_text + SCOPED_VERIFICATION_STUB
    lines = existing_text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == start]
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == end]
    if not starts and not ends:
        separator = "" if existing_text.endswith("\n\n") else "\n" if existing_text.endswith("\n") else "\n\n"
        return existing_text + separator + block_text
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        raise ValueError(f"Malformed managed coding block in {rel_filename}")
    current = "".join(lines[starts[0]:ends[0] + 1])
    normalized = current.replace("\r\n", "\n")
    if normalized == block_text:
        return existing_text
    if block_id(normalized) not in (installed, block_id(block_text)):
        raise ValueError(f"Reconcile edited coding guidance in {rel_filename} before updating.")
    return "".join(lines[:starts[0]]) + block_text + "".join(lines[ends[0] + 1:])


def _validate_destination(root, repo, description, reviewer, branch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("Run at the root of the generated checkout.")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII) or any(x in (".", "..") for x in repo.split("/")):
        raise ValueError("Supply the destination as OWNER/REPOSITORY.")
    remote = git("remote", "get-url", "origin").removesuffix(".git").lower()
    if remote not in {s + repo.lower() for s in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")}:
        raise ValueError("Destination differs from this checkout's GitHub origin.")
    if not re.fullmatch(r"@[a-zA-Z0-9-]+(?:/[a-zA-Z0-9_-]+)?", reviewer):
        raise ValueError("Use an existing @user or @organization/team with write access.")
    if not description.strip() or any(x in description for x in ("\n", "\r", "<!--", "-->")):
        raise ValueError("Provide a one-line description.")
    # A workflow branch filter is a glob. Accept a literal branch, never a glob.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", branch):
        raise ValueError("Use a literal default branch name.")
    git("check-ref-format", "--branch", branch)


def _language_targets(langs):
    targets = {}
    for spec in langs:
        lang, target_dir = parse_lang_spec(spec)
        if lang in targets:
            raise ValueError(f"Duplicate language specification for {lang!r}")
        targets[lang] = target_dir
    return targets


def _project_updates(root, previous, metadata):
    updates = {}
    for seed, old, new in zip(blocks(None), blocks(previous), blocks(metadata), strict=True):
        filename, start, end, wanted = new
        path = regular_path(root, filename)
        original = path.read_bytes().decode("utf-8")
        extra = (seed[3],) if previous and filename == "WHITEPAPER.md" else ()
        if previous and filename == "AGENTS.md":
            # Upgrade only the exact old generated heading, preserving local guidance.
            extra = (f'{old[3]}\n\n{previous["description"]}',)
        if filename == ".github/CODEOWNERS":
            extra = tuple("\n".join(old[3].splitlines()[:len(previous_paths)])
                          for previous_paths in (LEGACY_PATHS, DESIGN_PATHS, DOCUMENT_PATHS))
        updated = managed_block(original, start, end, old[3], wanted, filename, extra_allowed=extra)
        if updated != original:
            updates[path] = updated
    return updates


def _operation(current, updated, start):
    if current == updated:
        return "unchanged"
    if current is None:
        return "create"
    return "refresh" if start in current.splitlines() else "append"


def _plan_coding_contracts(root, targets, installed, updates, preview):
    for lang, target_dir in targets.items():
        start, end, block_text = load_coding_contract(root, lang)
        rel_target = "AGENTS.md" if target_dir == "." else f"{target_dir}/AGENTS.md"
        dest_path = regular_path(root, rel_target)
        if not str(dest_path).startswith(str(root) + os.sep):
            raise ValueError(f"Target path escapes repository root: {rel_target}")
        if dest_path.exists() and not dest_path.is_file():
            raise ValueError(f"Expected a regular project file: {rel_target}")
        original = dest_path.read_bytes().decode("utf-8") if dest_path.exists() else None
        # Multiple contracts and the project block can share one AGENTS.md.
        current = updates.get(dest_path, original)
        key = f"{lang}={target_dir}"
        updated = apply_coding_contract(current, start, end, block_text, rel_target, installed.get(key))
        if preview is not None:
            preview[key] = {
                "path": rel_target,
                "operation": _operation(current, updated, start),
                "native_check_examples": NATIVE_EXAMPLES.get(lang, []),
            }
        installed[key] = block_id(block_text)
        if updated != original:
            updates[dest_path] = updated
        else:
            updates.pop(dest_path, None)


def _preview_files(root, updates, preview):
    # Read the final projection once per file, even when several languages share it.
    snapshots = {}
    for target in preview.values():
        name = target["path"]
        if name in snapshots:
            continue
        path = root / name
        before = path.read_bytes() if path.exists() else None
        after = updates[path].encode("utf-8") if path in updates else before
        snapshots[name] = {
            "before_sha256": hashlib.sha256(before).hexdigest() if before is not None else None,
            "planned_sha256": hashlib.sha256(after).hexdigest(),
            "retains_original_prefix": after.startswith(before) if before is not None else None,
        }
    return snapshots


def _plan_branch_filters(root, previous, branch, updates):
    workflow = regular_path(root, ".github/workflows/repository.yml")
    original = workflow.read_text()
    old_branch = previous["default_branch"] if previous else "main"

    def branch_line(value, stacked):
        filters = [value, "codex/**"] if stacked else [value]
        return f"    branches: {json.dumps(filters)}  # starter-default-branch"

    lines = original.splitlines(keepends=True)
    markers = [i for i, line in enumerate(lines) if line.rstrip("\n").endswith("# starter-default-branch")]
    if len(markers) != 2:
        raise ValueError("Reconcile the two default-branch filters in the workflow.")
    for i, event in zip(markers, ("pull_request", "push"), strict=True):
        current = lines[i].rstrip("\n")
        # Preserve a legacy single-target PR filter. Push must always name only the default branch.
        stacked = event == "pull_request" and '"codex/**"' in current
        if not i or lines[i - 1] != f"  {event}:\n" or current not in (
            branch_line(old_branch, stacked), branch_line(branch, stacked)
        ):
            raise ValueError(f"Reconcile the {event} branch filter in the workflow.")
        lines[i] = lines[i].replace(current, branch_line(branch, stacked))
    updated = "".join(lines)
    if updated != original:
        updates[workflow] = updated


def installed_metadata(root):
    state = regular_path(root, STATE)
    if not state.exists():
        return None
    metadata = json.loads(state.read_text())
    if not isinstance(metadata, dict) or metadata.get("starter_version") != 1:
        raise ValueError("Reconcile the starter metadata version.")
    for key in ("repo", "description", "reviewer", "default_branch"):
        if not isinstance(metadata.get(key), str) or not metadata[key].strip():
            raise ValueError(f"Missing starter setting {key}.")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", metadata["repo"], re.ASCII):
        raise ValueError("Invalid starter repository identity.")
    return metadata


def check_install(root):
    """Check managed bytes without a remote, credentials, or an initialization write."""
    metadata = installed_metadata(root)
    for filename, start, end, expected in blocks(metadata):
        path = regular_path(root, filename)
        text = path.read_text(encoding="utf-8")
        if not metadata and filename == "WHITEPAPER.md" and start not in text and end not in text:
            continue
        managed_block(text, start, end, expected, expected, filename)
    _plan_branch_filters(root, metadata, metadata["default_branch"] if metadata else "main", {})
    if metadata is None:
        return
    installed = metadata.get("coding_blocks", {})
    if not isinstance(installed, dict) or not set(metadata.get("languages", ())) <= installed.keys():
        raise ValueError("Missing managed language installation. Rerun the initializer with --lang.")
    for name, digest in installed.items():
        lang, directory = parse_lang_spec(name)
        target = regular_path(root, Path(directory) / "AGENTS.md")
        start, end, wanted = load_coding_contract(root, lang)
        original = target.read_text(encoding="utf-8")
        updated = apply_coding_contract(original, start, end, wanted, target, digest)
        if block_id(wanted) != digest or original != updated:
            raise ValueError(f"Refresh the managed language contract with --lang {name}.")


def initialize(root, repo, description, reviewer, branch, *, langs=(), dry_run=False, preview=None):
    """Validate and plan every managed file before replacing any of them."""
    root = root.resolve()
    _validate_destination(root, repo, description, reviewer, branch)
    targets = _language_targets(langs)
    metadata = {"repo": repo, "description": description, "reviewer": reviewer, "default_branch": branch, "starter_version": 1}
    state = regular_path(root, STATE)
    previous = json.loads(state.read_text()) if state.exists() else None
    if previous and (previous["repo"].lower() != repo.lower() or previous.get("starter_version") != 1):
        raise ValueError("Existing starter metadata belongs to another repository or version.")
    if not previous or previous.get("brief_header") == "title":
        metadata["brief_header"] = "title"
    if targets:
        metadata["languages"] = sorted(f"{lang}={target}" for lang, target in targets.items())
    elif previous and "languages" in previous:
        metadata["languages"] = previous["languages"]
    installed = dict((previous or {}).get("coding_blocks", {}))

    updates = _project_updates(root, previous, metadata)
    contracts = {} if dry_run and preview is not None else None
    _plan_coding_contracts(root, targets, installed, updates, contracts)
    if contracts is not None:
        preview.update(contracts=contracts, files=_preview_files(root, updates, contracts), checks_run=False)
    if installed:
        metadata["coding_blocks"] = installed
    _plan_branch_filters(root, previous, branch, updates)
    if previous != metadata:
        updates[state] = json.dumps(metadata, indent=2, ensure_ascii=False) + "\n"
    if not dry_run:
        for path, updated in updates.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False) as tmp:
                tmp.write(updated)
            mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
            os.chmod(tmp.name, mode)
            os.replace(tmp.name, path)
    return [str(path.relative_to(root)) for path in updates]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--description", required=True)
    parser.add_argument("--reviewer", required=True)
    parser.add_argument("--default-branch", default="main")
    parser.add_argument(
        "--lang",
        action="append",
        default=[],
        help="Language coding contract to materialize as '<lang>' (default dir: src) or '<lang>=<target-dir>' (use '.' for root AGENTS.md). Repeatable.",
    )
    parser.add_argument("--path", type=Path, default=Path.cwd())
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        preview = {}
        files = initialize(
            args.path,
            args.repo,
            args.description,
            args.reviewer,
            args.default_branch,
            langs=args.lang,
            dry_run=args.dry_run,
            preview=preview,
        )
        print(json.dumps({"changed_files": files, "dry_run": args.dry_run, **preview}, indent=2))
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
