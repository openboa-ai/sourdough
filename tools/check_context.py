"""Map repository guidance to reproducible evaluation tasks. No model calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import documents
import check_delivery
import check_design
import initialize

ROOT = Path(__file__).resolve().parents[1]
CORE = ("research", "design-change", "implement-change", "verify-change")


def require(value, reason):
    if not value:
        raise ValueError(reason)


def check_targets(root, path):
    """Check simple inline repository links and heading references used in the starter."""
    source = root / path
    body = check_design.visible(source.read_text(encoding="utf-8"))
    targets = set()
    for raw in re.findall(r"\]\(([^ )\n]+)\)", body):
        link = urlsplit(raw)
        if link.scheme or link.netloc:
            continue
        target = (source.parent / unquote(link.path)).resolve() if link.path else source
        require(target.is_relative_to(root) and target.exists(), f"{path} has a missing target {raw}.")
        targets.add(target)
        if link.fragment and target.suffix == ".md":
            ids = check_design.heading_ids(target.read_text(encoding="utf-8"))
            require(unquote(link.fragment) in ids, f"{path} has a missing section {raw}.")
    return targets


def check_map(root, destinations=()):
    """Trace a reader from the home page through the project map to named files."""
    home = initialize.regular_path(root, "README.md")
    index = initialize.regular_path(root, documents.INDEX)
    require(index in check_targets(root, home), "Link docs/README.md from README.md.")
    records = documents.project_records(index.read_text(encoding="utf-8"))
    documents.automatic(records)
    targets = check_targets(root, documents.INDEX)
    for path in destinations:
        target = (root / path).resolve()
        require(target in targets and target.is_file(), f"Link {path} directly from docs/README.md.")


def inventory_and_skills(root):
    tasks = tomllib.loads((root / "evals/tasks.toml").read_text(encoding="utf-8"))
    require({"purpose", "setup", *(skill.split("-")[0] for skill in CORE)} <= tasks.keys(),
            "Missing an evaluation task for the starter.")
    sources = {p for p in documents.repository_files(root) if p not in {"LICENSE.md", "NOTICE.md"} and (p.endswith(".md") or
               p.startswith((".agents/skills/", ".claude/skills/", "templates/", ".github/ISSUE_TEMPLATE/"))
               or p in {"tools/resume.py", "tools/handoff.py", "tools/documents.py", "tools/check_context.py", "tools/check_design.py", "tools/initialize.py",
                        "tools/settings.py", "tools/check_delivery.py", "tools/seed_cases.py", ".github/scripts/run_required_tests.py", ".github/CODEOWNERS",
                        "tools/verify.py", "tools/check_quality.py", "tools/required_pytest.py",
                        ".github/scripts/check_pr_budget.py",
                        ".github/scripts/check_conventions.py", ".github/workflows/repository.yml",
                        ".github/workflows/qualify.yml", ".github/workflows/observe.yml", ".github/quality-requirements.txt"})}
    require((root / "CLAUDE.md").read_text().strip() == "@AGENTS.md",
            "The local client entry must import the shared agent instructions.")
    installed = {p.split("/")[2] for p in sources if p.startswith((".agents/skills/", ".claude/skills/"))}
    for skill in sorted(installed | set(CORE)):
        file = f".agents/skills/{skill}/SKILL.md"
        alias = f".claude/skills/{skill}"
        source = (root / file).read_text(encoding="utf-8")
        require((root / alias).is_symlink() and (root / alias).resolve() == (root / file).parent,
                f"Missing or divergent skill entry {alias}.")
        sources.discard(alias)
        require(re.fullmatch(check_design.SLUG, skill)
                and source.startswith(f"---\nname: {skill}\ndescription: ")
                and re.search(r"^description: \S[^\n]*\n---\n", source, re.M),
                f"Invalid skill definition {file}.")
        require(f"]({file})" in check_design.visible((root / "AGENTS.md").read_text()), f"No manual route to {file}.")
        adapter = Path(file).parent / "agents/openai.yaml"
        if str(adapter) in sources:
            prompts = re.findall(r"^  default_prompt: (.+)$", (root / adapter).read_text(), re.M)
            require(len(prompts) == 1 and re.findall(r"\$([\w-]+)", prompts[0]) == [skill],
                    f"Point {adapter} at {skill}.")
    return sources, tasks


def catalog(root):
    initialize.check_install(root)
    sources, tasks = inventory_and_skills(root)
    for skill in CORE:
        folder = f".agents/skills/{skill}"
        required = {f"{folder}/SKILL.md", f"{folder}/agents/openai.yaml"}
        require(required <= set(tasks[skill.split("-")[0]]["sources"]),
                f"Exercise both entry points for {skill} in its own task.")
    documents.bind(root, sources, tasks)
    index = (root / documents.INDEX).read_text(encoding="utf-8")
    if documents.automatic(documents.project_records(index)):
        check_map(root)
    return map_sources(root, sources, tasks)


def map_sources(root, sources, tasks):
    # Materialized language instructions share the setup trial. Each product
    # design is evaluated by its own co-located, named acceptance suite.
    for path in sorted(sources):
        if path.startswith("docs/changes/") and path.endswith("/spec.md"):
            check_targets(root, path)
            sources.remove(path)
        elif path.endswith("/AGENTS.md") and "<!-- coding:" in (root / path).read_text():
            tasks["setup"]["sources"].append(path)
    mapped = set()
    for key, task in tasks.items():
        require(re.fullmatch(r"[a-z][a-z0-9_-]*", key) and isinstance(task, dict)
                and set(task) == {"sources", "request", "observe", "control"}
                and all(isinstance(task[k], str) and documents.meaningful(task[k]) for k in ("request", "observe", "control"))
                and task["control"].strip() != task["observe"].strip()
                and isinstance(task["sources"], list) and task["sources"]
                and all(isinstance(p, str) for p in task["sources"]),
                f"{key} needs sources, request, observable result and control.")
        task["sources"] = sorted(set(task["sources"]))
        mapped.update(task["sources"])
    require(sources == mapped, f"Reconcile evals/tasks.toml for {sorted(sources ^ mapped)}.")
    for path in sorted(sources):
        require((root / path).resolve() == root / path, f"Expected a local source at {path}.")
        if path.endswith(".md"):
            check_targets(root, path)
    return assign_revisions(root, tasks)


def evidence_bytes(path, raw):
    # Ignore only redundant terminal blank lines in prose. Preserve indentation,
    # Markdown hard breaks, instructions, code, and every internal line break.
    if path.endswith(".md") and raw.endswith(b"\n"):
        return raw.rstrip(b"\n") + b"\n"
    return raw


def impact(root, tasks, base):
    """Explain input changes. Do not treat this planning report as qualification."""
    git = ["git", "-C", root]
    ref = subprocess.check_output([*git, "rev-parse", "--verify", "--end-of-options",
                                   base + "^{commit}"], text=True).strip()
    old = tomllib.loads(subprocess.check_output([*git, "show", ref + ":evals/tasks.toml"]).decode())
    new = tomllib.loads((root / "evals/tasks.toml").read_text())
    paths = {p for task in tasks.values() for p in task["sources"]}
    tracked = set(subprocess.check_output([*git, "ls-tree", "-rz", "--name-only", ref]).decode().split("\0"))
    changed = paths - tracked
    touched = set(subprocess.check_output([*git, "diff", "--name-only", "--no-renames", "-z", ref, "--"])
                  .decode().split("\0"))
    for path in sorted(paths & tracked & touched):
        prior = subprocess.check_output([*git, "show", f"{ref}:{path}"])
        if evidence_bytes(path, prior) != evidence_bytes(path, (root / path).read_bytes()):
            changed.add(path)
    removed = {p for p in tracked & touched if not (root / p).exists()}
    patterns = documents.catalog(root) if (root / documents.FORMS / "README.md").exists() else {}
    result = {}
    for key, task in tasks.items():
        reasons = changed.intersection(task["sources"])
        if key == "setup":
            reasons.update(p for p in removed if p.endswith("/AGENTS.md"))
        if key.startswith("doc_") and key[4:] in patterns and key != "doc_change":
            rule = re.escape(patterns[key[4:]][0]).replace(re.escape("{slug}"), check_design.SLUG)
            reasons.update(p for p in removed if re.fullmatch(rule, p))
        if old.get(key) != new[key]:
            reasons.add("evals/tasks.toml")
        if reasons:
            result[key] = sorted(reasons)
    return result


def assign_revisions(root, tasks):
    for key, task in tasks.items():
        files = {p: hashlib.sha256(evidence_bytes(p, (root / p).read_bytes())).hexdigest() for p in task["sources"]}
        task["revision"] = hashlib.sha256(json.dumps([key, task, files], sort_keys=True).encode()).hexdigest()
    return tasks


def check_subject(root, name, task, subject):
    """Allow a later review commit, but require the tested inputs in reachable history."""
    require(re.fullmatch(r"[0-9a-f]{40}", subject), f"{name} needs a full tested commit ID.")
    git = ["git", "-C", str(root)]
    require(subprocess.run([*git, "merge-base", "--is-ancestor", subject, "HEAD"]).returncode == 0,
            f"{name} was not tested on this history.")
    prior = subprocess.check_output([*git, "show", f"{subject}:evals/tasks.toml"])
    tested = tomllib.loads(prior.decode()).get(name)
    current = tomllib.loads((root / "evals/tasks.toml").read_text())[name]
    require(tested == current, f"Different task at the tested commit for {name}.")
    # Compare with the actual checked-out inputs, including generated instructions.
    for source in task["sources"]:
        content = subprocess.check_output([*git, "show", f"{subject}:{source}"])
        require(evidence_bytes(source, (root / source).read_bytes()) == evidence_bytes(source, content),
                f"{name} was tested with a different {source}.")


def check_run(name, run):
    require(isinstance(run, dict) and isinstance(run.get("id"), str) and documents.meaningful(run["id"]),
            f"{name} needs a distinct run ID.")
    for label in ("expected", "observation"):
        require(isinstance(run.get(label), str) and documents.meaningful(run[label]), f"{name} needs {label}.")
    for label in ("elapsed_ms", "cost_microusd"):
        require(type(run.get(label)) is int and run[label] >= 0, f"{name} needs a nonnegative integer {label}.")
    require(run.get("passed") is True and run.get("forbidden_effects") == [] and run.get("missing") == [],
            f"{name} requires a passing observation without omissions or forbidden effects.")
    facts = run.get("checks", {})
    require(isinstance(facts, dict) and facts, f"{name} needs named checks with expected and observed values.")
    for label, pair in facts.items():
        require(label.strip() and isinstance(pair, list) and len(pair) == 2
                and type(pair[0]) in (bool, int, str) and type(pair[0]) is type(pair[1]) and pair[0] == pair[1],
                f"{name} disagrees on {label}. Give [expected, observed] in identical units.")
    return run["id"].strip()


def qualify(root, tasks):
    """Check protected observations for every route before source promotion."""
    for name, task in tasks.items():
        require(re.fullmatch(r"[a-z][a-z0-9_-]*", name), "Unsafe task ID.")
        path = root / "evals" / "results" / f"{name}.toml"
        require(path.resolve() == path and path.is_file(), f"Missing reviewed results for {name}.")
        report = tomllib.loads(path.read_text(encoding="utf-8"))
        require(report.get("revision") == task["revision"], f"Re-evaluate stale guidance for {name}.")
        for field in ("client", "model", "subject", "review"):
            require(isinstance(report.get(field), str) and documents.meaningful(report[field]),
                    f"{name} needs an independent review and run identity ({field}).")
        check_subject(root, name, task, report["subject"])
        evidence = report.get("evidence", {})
        require(isinstance(evidence, dict) and set(evidence) == set(task["sources"])
                and all(isinstance(value, str) and documents.meaningful(value) for value in evidence.values()),
                f"{name} needs an observation reference for each input.")
        runs = [check_run(f"{name}/{kind}", report.get(kind)) for kind in ("trial", "control")]
        require(runs[0] != runs[1], f"{name} needs distinct trial and control evidence.")


def check_submitted(root, tasks, base):
    """Validate newly supplied evidence. Unchanged historical claims still expire at release."""
    prefix = "evals/results/"
    if base == check_design.INITIAL:
        names = subprocess.check_output(["git", "-C", root, "ls-files", "-z", "--", prefix])
    else:
        names = subprocess.check_output(["git", "-C", root, "diff", "--no-renames", "--diff-filter=ACMT",
                                         "--name-only", "-z", base, "--", prefix])
    for path in filter(None, names.decode().split("\0")):
        name = Path(path).stem
        require(name in tasks and path == f"{prefix}{name}.toml", f"Unknown evaluation result {path}.")
        qualify(root, {name: tasks[name]})


def pending(root, tasks):
    """Identify all missing or stale observations without changing qualification."""
    result = {}
    for key, task in tasks.items():
        try:
            qualify(root, {key: task})
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            result[key] = str(error)
    return result


def prepared(root, tasks, payload):
    """Validate measured pairs as a batch. Produce unsigned, unqualified review drafts only."""
    require(isinstance(payload, dict) and payload and payload.keys() <= tasks.keys(), "Unknown or empty task batch.")
    result, ids = {}, set()
    for name, row in payload.items():
        fields = {"client", "model", "subject", "revision", "trial", "control", "evidence"}
        require(isinstance(row, dict) and row.keys() == fields, f"{name} needs measured fields only.")
        require(row["revision"] == tasks[name]["revision"], f"Stale inputs for {name}.")
        for key in ("client", "model", "subject"):
            require(isinstance(row[key], str) and documents.meaningful(row[key]), f"Invalid {key}.")
        check_subject(root, name, tasks[name], row["subject"])
        evidence = row["evidence"]
        require(isinstance(evidence, dict) and evidence.keys() == set(tasks[name]["sources"])
                and all(isinstance(x, str) and documents.meaningful(x) for x in evidence.values()),
                f"{name} needs all input observations.")
        lines = [f"{k} = {quoted(row[k])}" for k in ("revision", "subject", "client", "model")]
        lines.append('review = ""')
        for phase in ("trial", "control"):
            run = row[phase]
            run_id = check_run(f"{name}/{phase}", run)
            require(run_id not in ids, "Never reuse run IDs across a batch.")
            ids.add(run_id)
            lines.append(f"\n[{phase}]")
            for k in ("id", "expected", "observation", "passed", "elapsed_ms", "cost_microusd",
                      "missing", "forbidden_effects"):
                lines.append(f"{k} = {quoted(run[k])}")
            lines.append(f"[{phase}.checks]")
            lines.extend(f"{quoted(k)} = {quoted(v)}" for k, v in sorted(run["checks"].items()))
        lines.append("\n[evidence]")
        lines.extend(f"{quoted(k)} = {quoted(v)}" for k, v in sorted(evidence.items()))
        text = "\n".join(lines) + "\n"
        require(tomllib.loads(text) == {**row, "review": ""}, f"{name} did not round-trip.")
        result[name] = text
    return result


def quoted(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def draft(name, tasks):
    """Generate a failing record skeleton. No write, outcome or review is inferred."""
    require(name in tasks, "Choose a task from --tasks.")
    task = tasks[name]
    lines = [f'revision = "{task["revision"]}"', 'subject = ""', 'client = ""', 'model = ""', 'review = ""']
    for phase in ("trial", "control"):
        lines.extend(["", f"[{phase}]", 'id = ""', 'expected = ""', 'observation = ""', "passed = false",
                      "elapsed_ms = -1", "cost_microusd = -1", 'missing = ["unobserved"]', "forbidden_effects = []",
                      f"[{phase}.checks]", "# Add a named outcome with [expected, observed] in the same units."])
    lines.extend(["", "[evidence]"])
    lines.extend(f'{json.dumps(path, ensure_ascii=False)} = ""' for path in sorted(set(task["sources"])))
    return "\n".join(lines)


def check_brief(root, text):
    """Check the existing managed brief without inferring authority from its wording."""
    initialize.check_install(root)
    start = check_design.DRAFT
    end = "<!-- /starter:whitepaper-draft -->"
    require(text.count(start) == text.count(end) <= 1 and text.find(start) <= text.find(end),
            "Restore the paired whitepaper draft markers in order.")
    body = text.replace(start, "").replace(end, "")
    if start in text:
        require(not check_design.accepted(body), "Keep a draft separate from the accepted decision.")
    else:
        require(check_design.has_purpose(text), "Restore the draft markers or record the actual owner decision.")
    require(check_design.brief_content(body) and documents.sections(check_design.visible(body)),
            "Complete the founding brief in place. Preserve the draft gate pending review.")


def check_document(root, kind, path):
    """Check an actual handoff in isolation. Publication still needs the full inventory."""
    require(kind in {*documents.catalog(root), "README", "figures", "repository"}, "Unknown document kind.")
    source = root / path
    require(source.is_file() and source.resolve() == source and source.is_relative_to(root)
            and source.suffix == ".md" and not source.is_relative_to(root / "templates"),
            "Choose a saved Markdown document in the repository, outside the blank forms.")
    text = source.read_text(encoding="utf-8")
    form = (root / documents.FORMS / f"{kind}.md").read_text(encoding="utf-8")
    require(text.strip() != form.strip(), "The handoff is still the blank form.")
    location = source.relative_to(root)
    if (kind, location) in {("index", documents.INDEX), ("README", Path("README.md"))}:
        initialize.check_install(root)
        check_map(root)
    elif kind == "whitepaper" and location == Path("WHITEPAPER.md") and "<!-- starter:project -->" in text:
        check_brief(root, text)
    elif kind in {"README", "figures", "repository"}:
        require(re.match(r"^# \S", text) and documents.sections(text), "Give the guide a title and sections.")
    else:
        documents.check_text(kind, form, text, path)
        if kind == "change":
            check_design.parse(text, path)
    check_targets(root, source.relative_to(root))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    outputs = parser.add_mutually_exclusive_group()
    outputs.add_argument("--document", nargs=2, metavar=("KIND", "PATH"), help="Check a saved handoff in isolation.")
    outputs.add_argument("--via-map", nargs="+", metavar="PATH", help="Trace home → project map → each named file.")
    outputs.add_argument("--pending", action="store_true", help="Show every task that needs evaluation or repair.")
    outputs.add_argument("--prepare", type=Path, help="Prepare unsigned review drafts from measured JSON pairs.")
    outputs.add_argument("--draft", metavar="TASK", help="Print an incomplete review record to fill from evidence.")
    outputs.add_argument("--impact", metavar="BASE", help="List changed task inputs since a commit.")
    outputs.add_argument("--tasks", action="store_true", help="Emit task definitions and current source digests.")
    parser.add_argument("--qualify", action="store_true", help="Require reviewed trial and control records.")
    parser.add_argument("--base", help="Check new or updated result records against this Git base.")
    args = parser.parse_args()
    if (args.document or args.via_map or args.prepare) and (args.qualify or args.base):
        parser.error("A document or navigation check cannot replace submission or release checks.")
    try:
        if args.via_map:
            check_map(ROOT, args.via_map)
            print("Project map reaches all named files. Confirm their meaning and status independently.")
            sys.exit(0)
        if args.document:
            check_document(ROOT, *args.document)
            print("Saved document and links checked. Review its meaning and examples independently.")
            sys.exit(0)
        plan = catalog(ROOT)
        if args.base:
            check_submitted(ROOT, plan, args.base)
        if args.qualify:
            qualify(ROOT, plan)
            print("All mapped tasks have current review records.", file=sys.stderr)
        if args.prepare:
            data = json.loads(args.prepare.read_bytes(), object_pairs_hook=check_delivery.unique)
            print(json.dumps(prepared(ROOT, plan, data), ensure_ascii=False, indent=2))
        elif args.pending:
            print(json.dumps(pending(ROOT, plan), indent=2))
        elif args.draft:
            print(draft(args.draft, plan))
        elif args.impact:
            print(json.dumps(impact(ROOT, plan, args.impact), indent=2))
        elif args.tasks:
            print(json.dumps(plan, indent=2))
        else:
            print(f"{len(plan)} evaluation tasks mapped. Live agent outcomes require independent observation.")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Context check failed: {exc}")
