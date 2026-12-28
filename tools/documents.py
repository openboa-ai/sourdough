"""Find the owning document or seed one draft from the catalog. No network."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_design

ROOT = Path(__file__).resolve().parents[1]
INDEX = Path("docs/README.md")
FORMS = Path("templates/docs")
SLUG = check_design.SLUG
KINDS = frozenset("""index whitepaper glossary product acceptance metric evaluation architecture deployment
component interface data security client investigation proposal decision change formal verification
record release runbook incident""".split())
ROW = re.compile(r"^\| \[([a-z]+)\]\(\1\.md\) \| `([^`]+)` \| ([^|]+) \|$", re.M)
HEADER = re.compile(r"^\*\*Status\*\* (.+?) · \*\*Owner\*\* (.+?) · \*\*Review\*\* (.+)$", re.M)
FIELD = re.compile(r"\{[^{}]+\}|\b(?:TBD|TODO|FIXME|REPLACE_ME)\b")
DRAFT_KINDS = {"glossary", "investigation", "proposal"}
DIRECTORY = "../templates/docs/README.md#project-records"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def catalog(root):
    text = (root / FORMS / "README.md").read_text(encoding="utf-8")
    rows = ROW.findall(text)
    kinds = {name for name, _, _ in rows}
    paths = {path for _, path, _ in rows}
    require(KINDS <= kinds and len(rows) == len(kinds) == len(paths),
            f"Missing or duplicate catalog routes. Check {sorted(KINDS - kinds)}.")
    for name, path, reason in rows:
        form = root / FORMS / f"{name}.md"
        require(form.is_file() and form.resolve() == form, f"Restore the form for {name}.")
        require(re.fullmatch(r"docs/(?:[\w-]+/|\{slug\}/)*(?:[\w-]+|\{slug\})\.md|WHITEPAPER\.md", path)
                and path.count("{slug}") <= 1 and reason.strip(), f"Invalid route for {name}.")
    return {name: (path, reason) for name, path, reason in rows}


def project_records(index):
    sections_found = [body for title, body in sections(check_design.visible(index)) if title == "Project records"]
    require(len(sections_found) == 1, "Restore the single Project records section in docs/README.md.")
    return sections_found[0]


def automatic(records):
    """One visible directory link opts an existing manual map into discovery."""
    links = re.findall(r"^ {0,3}- +\[(?=[^\]\n]*[^\]\s])[^\]\n]+\]\(([^)\n]+)\) *$", records, re.M)
    require(records.count(DIRECTORY) == links.count(DIRECTORY) <= 1,
            "Use one visible directory link under Project records.")
    return DIRECTORY in links


def repository_files(root):
    def names(*args):
        raw = subprocess.check_output(["git", "-C", root, "ls-files", "-z", *args])
        return set(raw.decode().split("\0")) - {""}

    # Include new files before staging and omit tracked files already removed.
    return names("--cached", "--others", "--exclude-standard") - names("--deleted")


def owned_records(root, routes, sources):
    """Use exactly the same destinations for discovery and submission checks."""
    result = {kind: [] for kind in routes}
    claimed = set()
    for kind, (pattern, _) in routes.items():
        if kind in {"index", "whitepaper"}:
            continue
        rule = re.escape(pattern).replace(re.escape("{slug}"), SLUG)
        for path in sorted(p for p in sources if re.fullmatch(rule, p)):
            require(path not in claimed, f"Ambiguous catalog routes for {path}.")
            require((root / path).resolve() == root / path, f"Expected a direct path for {path}.")
            result[kind].append(path)
            claimed.add(path)
    return result


def describe(root, name, path):
    require((root / path).resolve() == root / path, f"Expected a direct path for {path}.")
    text = (root / path).read_text(encoding="utf-8")
    title = text.partition("\n")[0].removeprefix("# ").strip()
    row = {"kind": name, "path": path, "title": title}
    if name == "change":
        try:
            plan = check_design.parse(text, path)
        except ValueError:
            row.update(state="incomplete", paths=[])
        else:
            row.update(state=plan.state, paths=sorted(plan.paths))
    return row


def records(root, kind=None):
    routes = catalog(root)
    require(kind is None or kind in routes, "Choose a kind from tools/documents.py list.")
    entries = owned_records(root, routes, repository_files(root))
    if kind in {"index", "whitepaper"}:
        entries[kind] = [routes[kind][0]]
    rows = [describe(root, name, path) for name, files in entries.items()
            if kind is None or name == kind for path in files]
    owners = Counter(target for row in rows for target in row.get("paths", []))
    for row in rows:
        if row["kind"] == "change":
            row["shared"] = [p for p in row["paths"] if owners[p] > 1]
    return rows


def browse_records(kind, as_json):
    rows = records(ROOT, kind)
    if as_json:
        print(json.dumps(rows, ensure_ascii=False))
        return
    for row in rows:
        print("{kind:16} {path}  {title}".format(**row))
        if row["kind"] == "change":
            targets = [p + (" (shared)" if p in row["shared"] else "") for p in row["paths"]]
            print(" " * 16, row["state"], *targets)


def create(root, kind, slug=None):
    routes = catalog(root)
    require(kind in routes, "Choose a kind from tools/documents.py list.")
    pattern, _ = routes[kind]
    require(("{slug}" in pattern) == bool(slug) and (not slug or re.fullmatch(SLUG, slug)),
            f"Follow {pattern} using a lowercase hyphenated slug only when shown.")
    target = root / pattern.format(slug=slug)
    index = root / INDEX
    require(kind not in ("index", "whitepaper"), f"Edit {pattern} in place. Preserve approval controls.")
    require(index.is_file() and index.resolve() == index and target.resolve() == target,
            "Use direct paths in the repository.")
    require(not target.exists(), f"Reuse {target.relative_to(root)}. No files changed.")
    require(check_design.has_purpose((root / "WHITEPAPER.md").read_text())
            or kind in DRAFT_KINDS,
            "The purpose is a draft. Present the owner with a concrete first proof and decision.")
    template = (root / FORMS / f"{kind}.md").read_text(encoding="utf-8")
    area = None
    if kind == "change":
        grants = check_design.load_areas(root) if (root / ".git").exists() else {}
        area = check_design.area_for(slug, grants)
        template = re.sub(r"^\*\*Basis\*\* .+$", "**Basis** [Purpose](../../../WHITEPAPER.md)", template, flags=re.M)
    if area:
        require(not grants[area].get("suspended"), f"{area} is suspended.")
        template = HEADER.sub(check_design.delegated_header(area), template, count=1)
        template = template.replace("[Purpose](../../../WHITEPAPER.md)",
                                    "[Purpose](../../../WHITEPAPER.md) · [Architecture](../../architecture.md)")
        template = template.replace("## Failure and recovery",
                                    "### Implementation notes\n\n{Internal choices within the grant.}\n\n## Failure and recovery")
    relative = target.relative_to(index.parent).as_posix()
    original = index.read_text(encoding="utf-8")
    links = project_records(original)
    discover = automatic(links)
    marker = list(re.finditer(r"^## Project records[ \t]*$", original, re.M))
    require(len(marker) == 1, "Use one Project records heading.")
    if (root / ".git").exists():
        ignored = subprocess.run(["git", "-C", root, "check-ignore", "-q", "--", target.relative_to(root)])
        require(ignored.returncode == 1, f"Check Git ignore rules before creating {target.relative_to(root)}.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as output:
        output.write(template)
    if not discover and not area and f"]({relative})" not in links:
        title = (slug or kind).replace("-", " ").capitalize()
        offset = marker[0].end()
        next_section = re.compile(r"^##? ", re.M).search(original, offset)
        end = next_section.start() if next_section else len(original)
        line = f"\n- [{title} ({kind})]({relative})\n"
        index.write_text(original[:end] + line + original[end:], encoding="utf-8")
    return target.relative_to(root)


def seed_cases(root, key):
    from seed_cases import seed_cases as generate

    return generate(root, key)


def sections(text):
    return re.findall(r"^## ([^\n]+)\n(.*?)(?=^##? |\Z)", text, re.M | re.S)


meaningful = check_design.recorded


def check_header(kind, prose, path):
    headers = HEADER.findall(prose)
    basis = re.findall(r"^\*\*Basis\*\* (.+(?:\n(?![ \t]*(?:$|#)).+)*)", prose, re.M)
    require(len(headers) == len(basis) == 1 and meaningful(basis[0]),
            f"{path} needs Status, Owner, Review and Basis as in {kind}.md.")
    status, owner, review = headers[0]
    allowed = {
        "change": {"Draft", "In review", "Accepted", "Delegated", "Superseded"},
        "release": {"Pending", "Eligible", "Blocked", "Inconclusive"},
        "incident": {"Draft", "Reviewed", "Closed"},
        "record": {"Draft", "Recorded", "Corrected"},
        "decision": {"Proposed", "Accepted", "Declined", "Superseded"},
        "proposal": {"Draft", "In review", "Accepted", "Declined", "Withdrawn"},
    }.get(kind, {"Draft", "In review", "Accepted", "Superseded"})
    if "Accepted" in allowed and kind not in {"change", "decision", "proposal", "whitepaper"}:
        allowed.add("Accepted in part")
    require(status in allowed,
            f"{path} has unknown status {status!r}. Choose from {', '.join(sorted(allowed))}. "
            f"Use the initial status in templates/docs/{kind}.md until a decision is recorded.")
    require(meaningful(owner) and review.strip(), f"{path} needs the accountable owner and review state.")
    if status in {"Accepted", "Recorded", "Corrected", "Closed", "Reviewed", "Eligible", "Superseded", "Declined"}:
        require(meaningful(review) and not re.search(r"\bpending\b", review, re.I),
                f"{path} needs a review reference for {status}.")
    if status == "Accepted in part" or "**Scope**" in owner + review:
        require(status == "Accepted in part" and check_design.approval(status, owner, review, prose),
                f"{path} needs reviewed change-id#section pairs with unique headings for partial review.")
    if kind == "change":
        require(re.search(r"\]\(\.\./\.\./\.\./WHITEPAPER\.md(?:#[^ )]+)?\)", check_design.visible(basis[0])),
                f"{path} must link the governing decision in Basis with [Purpose](../../../WHITEPAPER.md).")


def table_rows(section, path):
    """Read one four-column table. Positions carry meaning, header language is free."""
    lines = section.splitlines()
    def cells(line):
        return [v.strip() for v in re.split(r"(?<!\\)\|", line.strip().removeprefix("|").removesuffix("|"))]

    separators = [i for i, line in enumerate(lines) if i and "|" in line
                  and all(re.fullmatch(r":?-+:?", v) for v in cells(line))]
    require(len(separators) == 1, f"Keep one table in {path}.")
    start = separators[0]
    require(len(cells(lines[start - 1])) == len(cells(lines[start])) == 4,
            f"Keep all four columns in {path}.")
    rows = []
    for line in lines[start + 1:]:
        if not line.strip():
            break
        row = cells(line)
        require(len(row) == 4 and all(meaningful(value) for value in row),
                f"Fill all four cells in {path}. Escape literal pipes with \\|.")
        rows.append(row)
    require(rows, f"Add a row in {path}.")
    return rows


def product_links(bodies, path):
    def identifier(raw):
        value = raw.strip()
        if value.startswith("`") and value.endswith("`"):
            value = value[1:-1]
        require(meaningful(value) and re.fullmatch(r"\w[\w.-]*", value),
                f"Use a stable ID in {path}, found {raw!r}. Separate case IDs with commas.")
        return value

    def indexed(section):
        rows = table_rows(bodies[section], f"{path} under {section}")
        by_id = {identifier(row[0]): row for row in rows}
        require(len(rows) == len(by_id), f"Duplicate ID in {path} under {section}.")
        return by_id

    cases = indexed("Scenarios and unresolved decisions")
    linked = set()
    for key, row in indexed("Requirements").items():
        ids = [identifier(value) for value in row[-1].split(",")]
        require(len(ids) == len(set(ids)), f"Duplicate case reference for {key} in {path}.")
        missing = sorted(set(ids) - cases.keys())
        require(not missing, f"Define cases {missing} for {key} in {path}.")
        linked.update(ids)
    unused = sorted(cases.keys() - linked)
    require(not unused, f"Link cases {unused} from Requirements in {path}.")


def check_text(kind, template, text, path):
    # Code examples may contain JSON objects, formatting expressions and Markdown.
    prose = check_design.prose_only(text)
    require(re.match(r"^# \S", prose), f"{path} needs a title and completed prompts. Start with # and a title.")
    field = FIELD.search(check_design.visible(text))
    if field:
        raise ValueError(f"{path} needs completed prompts. Replace {field[0][:80]!r} or put literal syntax in code spans.")
    check_header(kind, prose, path)
    if kind == "change" and re.search(r'^state = "active"$', text, re.M):
        require(HEADER.search(prose)[1] in {"Accepted", "Delegated"},
                f"{path} needs an accepted plan on the base. Ask the owner to record review before activation.")
    pairs = sections(prose)
    bodies = dict(pairs)
    require(len(pairs) == len(bodies), f"Duplicate section in {path}.")
    for heading, _ in sections(template):
        require(meaningful(bodies.get(heading, "")), f"Complete '## {heading}' in {path}.")
    if kind == "product":
        product_links(bodies, path)


def bind(root, sources, tasks):
    routes = catalog(root)
    index = (root / INDEX).read_text(encoding="utf-8")
    paper = (root / "WHITEPAPER.md").read_text(encoding="utf-8")
    draft = check_design.DRAFT in paper
    require(draft or check_design.has_purpose(paper), "Complete the whitepaper before removing its draft marker.")
    require("](../templates/docs/README.md" in index, "Link the authoring catalog from docs/README.md.")
    for spec in (p for p in sources if p.startswith("docs/changes/") and p.endswith("/spec.md")):
        require(re.fullmatch(rf"docs/changes/{SLUG}/spec\.md", spec), f"Invalid change path {spec}.")
    architecture = root / check_design.ARCHITECTURE
    grants = check_design.areas(architecture.read_text()) if architecture.is_file() else {}
    entries = owned_records(root, routes, sources)
    links = project_records(index)
    discover = automatic(links)
    for name, paths in entries.items():
        form = f"{FORMS}/{name}.md"
        task = tasks.get(f"doc_{name}", {})
        require(form in task.get("sources", []), f"Register {form} in doc_{name}.")
        task["sources"].extend(["templates/docs/README.md", "tools/documents.py", "AGENTS.md"])
        template = (root / form).read_text(encoding="utf-8")
        require(HEADER.search(template) and sections(template) and "**Basis**" in template,
                f"{form} needs ownership, basis and a section.")
        for path in paths:
            require(not draft or name in DRAFT_KINDS, f"{path} needs the owner's product decision.")
            label = f"]({path.removeprefix('docs/')})"
            area = check_design.area_for(Path(path).parent.name, grants) if name == "change" else None
            count = links.count(label)
            require(count == 1 or (count == 0 and (discover or area)),
                    f"Link {path} from docs/README.md under Project records.")
            check_text(name, template, (root / path).read_text(encoding="utf-8"), path)
            if name != "change":
                task["sources"].append(path)


def find(term):
    for path in sorted((ROOT / "docs").rglob("*.md")):
        if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            continue
        path_match = term.casefold() in str(path.relative_to(ROOT)).casefold()
        for line, content in enumerate(path.read_text().splitlines(), 1):
            if term.casefold() in content.casefold() or (line == 1 and path_match):
                print(f"{path.relative_to(ROOT)}:{line} {content[:150]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    browse = commands.add_parser("records", help="List saved project records, including unstaged drafts.")
    browse.add_argument("kind", nargs="?")
    browse.add_argument("--json", action="store_true")
    commands.add_parser("find").add_argument("term")
    commands.add_parser("cases", help="Create unfinished tests from the saved case IDs.").add_argument("id")
    new = commands.add_parser("new")
    new.add_argument("kind")
    new.add_argument("slug", nargs="?")
    args = parser.parse_args()
    if args.action == "cases" or (args.action == "new" and args.kind not in DRAFT_KINDS):
        require(check_design.purpose(ROOT)["purpose"] == "ON_FILE",
                "Draft purpose. Present the owner with a concrete first proof and decision.")
    if args.action == "cases":
        print(seed_cases(ROOT, args.id))
        print("Replace every NotImplementedError with an observation and assertion before preview.")
        print(f"python3 -IB tools/verify.py --preview {args.id}")
        return
    if args.action == "new":
        path = create(ROOT, args.kind, args.slug)
        print(path)
        print("Complete the prompts and check the actual file:")
        print(f"python3 -IB tools/check_context.py --document {args.kind} {path}")
        if args.kind == "change":
            print("For a small closed set, include [domain] as shown in templates/design/README.md.")
            print(f"After defining [cases], run python3 -IB tools/documents.py cases {args.slug}")
            print("Finish test_*.py beside the plan. If no implementation exists, assert that the entry exists. "
                  "This assertion should fail now and pass after implementation. Do not add a stub.")
            print(f"python3 -IB tools/verify.py --preview {args.slug}")
        else:
            print("Then check all project links and evaluation coverage with python3 -IB tools/check_context.py.")
        return
    if args.action == "find":
        find(args.term)
        return
    if args.action == "records":
        browse_records(args.kind, args.json)
        return
    print("For a routing question, give only the route and reason. No document for a local label fix.")
    print("For new work, choose one primary record. Add another only for a separate decision or reader.")
    for kind, (pattern, reason) in catalog(ROOT).items():
        print(f"{kind:16} {pattern:38} {reason}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
