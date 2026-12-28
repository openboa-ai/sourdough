"""Check a proposed design or an implementation against a Git base. Python 3.11+."""

from __future__ import annotations

import argparse
import functools
import inspect
import itertools
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

SPECS = "docs/changes/"
# Keep this checker runnable from a single protected Git blob in CI.
SLUG = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"
DRAFT = "<!-- starter:whitepaper-draft -->"
INITIAL = "0" * 40
SECTIONS = ("Outcome", "Design", "Failure and recovery", "Decision")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args, **options):
    return subprocess.check_output(["git", *args], **options).decode("utf-8")


def files(tree, root="."):
    if tree == INITIAL:
        return {}
    entries = git("-C", root, "ls-tree", "-rz", tree).split("\0")
    return {path: meta for entry in entries if entry for meta, path in [entry.split("\t", 1)]}


def product(path):
    """Only the starter's own infrastructure and documented control paths are exempt."""
    if path.startswith((".github/", ".agents/skills/", ".claude/skills/", "tools/", "templates/", "evals/", SPECS)):
        return False
    if path in {".editorconfig", ".gitattributes", ".gitignore", "WHITEPAPER.md",
                "LICENSE", "LICENSE.md", "LICENSE.txt", "NOTICE", "NOTICE.md", "NOTICE.txt",
                "README.md", "PRINCIPLES.md", "TASTE.md", "CONTRIBUTING.md", "SECURITY.md"}:
        return False
    if PurePosixPath(path).name in {"AGENTS.md", "CLAUDE.md"}:
        return False
    return not (path.startswith("docs/") and path.endswith(".md"))


def relative_file(path):
    return (isinstance(path, str) and bool(path.strip()) and path != "."
            and str(PurePosixPath(path)) == path and not path.startswith("/")
            and ".." not in path.split("/") and not re.search(r"[\x00-\x1f\\*?\[\]]", path))


@dataclass(frozen=True)
class Design:
    state: str
    paths: frozenset[str]
    cases: dict[str, str]
    text: str
    inputs: dict[str, list]


def interval(pair):
    require(isinstance(pair, list) and len(pair) == 2 and all(type(v) is int for v in pair)
            and pair[0] <= pair[1], "Use inclusive integer ranges [first, last].")
    return range(pair[0], pair[1] + 1)


def partition(domain, cases):
    """Check a finite partition without expanding the intervals into a list."""
    require(isinstance(domain, dict) and set(domain) in ({"bounds", "inputs"}, {"values", "inputs"}),
            "A domain needs bounds or values and an inputs table.")
    groups = domain["inputs"]
    require(isinstance(groups, dict) and groups and groups.keys() <= cases.keys()
            and all(isinstance(v, list) and v for v in groups.values()), "Assign inputs to registered cases.")
    if "values" in domain:
        values = domain["values"]
        items = list(itertools.chain.from_iterable(groups.values()))
        require(isinstance(values, list) and all(isinstance(v, str) for v in values + items)
                and len(set(values)) == len(values) and sorted(values) == sorted(items),
                "Cover each declared string exactly once.")
        return {name: [items] for name, items in groups.items()}
    bounds = interval(domain["bounds"])
    intervals = {name: [interval(pair) for pair in pairs] for name, pairs in groups.items()}
    cursor = bounds.start
    for current in sorted(itertools.chain.from_iterable(intervals.values()), key=lambda r: r.start):
        require(current.start == cursor and current.stop <= bounds.stop,
                f"Gap, overlap or out-of-domain input at {cursor}.")
        cursor = current.stop
    require(cursor == bounds.stop, f"Missing domain input {cursor}.")
    return intervals


def parse(text, name):
    blocks = re.findall(r"^```toml\n(.*?)^```$", text, re.M | re.S)
    require(len(blocks) == 1, f"{name} needs one toml block. See templates/docs/change.md.")
    data = tomllib.loads(blocks[0])
    require(set(data) - {"domain"} == {"state", "paths", "cases"}, f"{name} requires state, paths, cases.")
    state, paths, cases = data["state"], data["paths"], data["cases"]
    require(state in ("planned", "active") and blocks[0].startswith(f'state = "{state}"\n'),
            f'{name} must begin its block with state = "planned" or state = "active".')
    require(isinstance(paths, list) and paths and all(relative_file(p) and product(p) for p in paths)
            and len(set(paths)) == len(paths), f"{name} needs distinct, exact product file paths.")
    require(isinstance(cases, dict) and cases, f"{name} needs executable cases.")
    for key, result in cases.items():
        require(re.fullmatch("[a-z][a-z0-9_]*", key) and isinstance(result, str) and result.strip(),
                f"{name} needs a lower_snake_case ID and observable result for {key!r}.")
    prose = re.sub(r"^```.*?^```$", "", text, flags=re.M | re.S)
    require(not re.search(r"\b(TODO|TBD|FIXME|REPLACE_ME)\b|<[^>]*placeholder", text, re.I),
            f"{name} still has unresolved placeholders.")
    for heading in SECTIONS:
        bodies = re.findall(rf"^## {re.escape(heading)}\n(.*?)(?=^##? |\Z)", prose, re.M | re.S)
        require(len(bodies) == 1 and bodies[0].strip(), f"{name} needs one populated '## {heading}'.")
    return Design(state, frozenset(paths), cases, text, partition(data["domain"], cases) if "domain" in data else {})


def read_designs(tree, entries):
    result, suites = {}, set()
    for path, meta in entries.items():
        if not path.startswith(SPECS):
            continue
        require(meta.startswith("100"), f"Expected a regular file at {path}.")
        key, _, leaf = path[len(SPECS):].partition("/")
        require(re.fullmatch(SLUG, key) and leaf, f"Invalid change path {path}.")
        if leaf == "spec.md":
            result[key] = parse(git("show", f"{tree}:{path}"), path)
        else:
            require(re.fullmatch(r"test_[a-z0-9_]+\.py", leaf),
                    f"Use only spec.md and test_*.py in {SPECS}{key}/.")
            suites.add(key)
    require(suites == result.keys(), f"Missing design or acceptance suite for {sorted(suites ^ result.keys())}.")
    return result


def activated_text(text):
    return text.replace('```toml\nstate = "planned"\n', '```toml\nstate = "active"\n', 1)


def adds_legacy_header(previous, design, changed):
    """A separate review may insert one header in the original active format."""
    if previous.state != "active" or any(p != "docs/README.md" and not re.fullmatch(
            rf"{SPECS}{SLUG}/spec[.]md", p) for p in changed):
        return False
    title, separator, body = previous.text.partition("\n\n")
    if not separator or not body.startswith("```toml\n") or not design.text.startswith(title + separator):
        return False
    header, _, remaining = design.text[len(title + separator):].partition("\n\n```toml\n")
    match = re.fullmatch(r"\*\*Status\*\* Accepted · \*\*Owner\*\* ([^\n]+?) · \*\*Review\*\* ([^\n]+)"
                         r"\n\n\*\*Basis\*\* \[[^\]\n]+\]\(\.\./\.\./\.\./WHITEPAPER\.md\)", header)
    empty = {"", "-", "...", "unknown", "none", "n/a", "tbd", "draft", "placeholder"}
    return bool(match and all(field.strip(" \t`").casefold() not in empty for field in match.groups())
                and not re.search(r"\bpending\b|\{[^}]*\}", header, re.I)
                and body == "```toml\n" + remaining)


ARCHITECTURE = "docs/architecture.md"
OWNERS = ".github/CODEOWNERS"
AUTHORITY = {ARCHITECTURE, OWNERS, "WHITEPAPER.md"}
GRANT_START = "# starter:delegated-changes"
GRANT_END = "# /starter:delegated-changes"


def areas(text):
    """An accepted architecture may grant responsibility for named components."""
    blocks = re.findall(r"^```delegation\n(.*?)^```$", text, re.M | re.S)
    if not blocks:
        return {}
    require(len(blocks) == 1 and accepted(text), "Use one delegation block in the accepted architecture.")
    grants = tomllib.loads(blocks[0])
    require(grants, "Name at least one delegated area.")
    roots = []
    for area, rule in grants.items():
        require(re.fullmatch(r"[a-z][a-z0-9]*", area) and isinstance(rule, dict)
                and set(rule) - {"suspended"} == {"roots", "outcome", "preserve", "escalate"},
                "Each area needs roots, outcome, preserve and escalate.")
        require(type(rule.get("suspended", False)) is bool, "Use a boolean suspension flag.")
        for field in ("outcome", "preserve", "escalate"):
            require(isinstance(rule[field], str) and recorded(rule[field]), f"{area} needs {field}.")
        require(isinstance(rule["roots"], list) and rule["roots"], f"{area} needs component directories.")
        for prefix in rule["roots"]:
            require(isinstance(prefix, str) and re.fullmatch(r"(?:[a-zA-Z0-9_-]+/){2,}", prefix)
                    and not prefix.startswith(("tools/", "templates/", "evals/", "docs/", "specs/", "schemas/"))
                    and not any(p.startswith(prefix) or prefix.startswith(p) for p in roots),
                    f"Use disjoint component directories such as src/cart/ for {area}.")
            roots.append(prefix)
    return grants


def ownership(grants):
    if not grants:
        return ""
    rules = [f"/{SPECS}{area}-*/{leaf}" for area in sorted(grants) if not grants[area].get("suspended")
             for leaf in ("spec.md", "test_*.py")]
    return "\n".join([GRANT_START, *rules, GRANT_END])


def authority(tree, entries, root="."):
    def read(path):
        if path not in entries:
            return ""
        require(entries[path].startswith("100"), f"Expected regular authority file {path}.")
        return git("-C", root, "show", f"{tree}:{path}")

    grants = areas(read(ARCHITECTURE))
    owners = read(OWNERS)
    if grants or GRANT_START in owners or GRANT_END in owners:
        require(grants and has_purpose(read("WHITEPAPER.md")), "Delegation requires a whitepaper and architecture.")
        require(owners.count(GRANT_START) == owners.count(GRANT_END) == 1
                and owners.rstrip().endswith("\n" + ownership(grants))
                and all(re.search(rf"^{re.escape(path)}[ \t]+@\S+", owners, re.M)
                        for path in ("/.github/", "/docs/", "/WHITEPAPER.md", "/tools/")),
                "Review scoped CODEOWNERS entries with the architecture. See --owner-plan.")
    return grants


def area_for(key, grants):
    prefix, dash, _ = key.partition("-")
    return prefix if dash and prefix in grants else None


def check_prefixes(prior, grants, before):
    """A new owner exception cannot claim a pre-existing change."""
    added = grants.keys() - prior.keys()
    for path in before:
        if added and path.startswith(SPECS):
            key = path[len(SPECS):].partition("/")[0]
            require(not area_for(key, added), f"{key} already exists. Choose a new delegation prefix.")


def delegated_header(area):
    return f"**Status** Delegated · **Owner** {area} maintainers · **Review** architecture grant {area}"


def delegated(key, design, grants):
    area = area_for(key, grants)
    headers = re.findall(r"^\*\*Status\*\* .+$", prose_only(design.text), re.M)
    if not area:
        require(not any(s.startswith("**Status** Delegated") for s in headers),
                f"{key} has no matching architecture grant.")
        return False
    require(headers == [delegated_header(area)] and
            {"WHITEPAPER.md", ARCHITECTURE} <= {p for p, _ in dependencies(key, design)},
            f"{key} must inherit the whitepaper and architecture without claiming owner acceptance.")
    for path in design.paths:
        require(path.startswith(tuple(grants[area]["roots"])) and not path.endswith(".schema.json")
                and not any(part.startswith(".") for part in path.split("/")),
                f"{key} exceeds its delegated component at {path}.")
    return True


def load_areas(root):
    tree = git("-C", root, "rev-parse", "HEAD").strip()
    entries = files(tree, root)
    grants = authority(tree, entries, root)
    if grants:
        for path in AUTHORITY:
            require((root / path).read_bytes() == git("-C", root, "show", f"{tree}:{path}").encode(),
                    f"Review changes to {path} before using delegated authority.")
    return grants


def check_delegation(base, tree, before, after, new, changed, implementation):
    grants = authority(tree, after)
    prior = authority(base, before) if base != INITIAL else {}
    check_prefixes(prior, grants, before)
    scoped = {key for key, design in new.items() if delegated(key, design, grants)}
    if not prior and not grants:
        return set()
    if changed & AUTHORITY:
        require(not implementation and not any(p.startswith(SPECS) for p in changed),
                "Approve the authority separately from the work that uses it.")
    for key in scoped:
        design = new[key]
        if not (design.paths & implementation or any(p.startswith(f"{SPECS}{key}/") for p in changed)):
            continue
        area = area_for(key, grants)
        require(not grants[area].get("suspended"), f"{area} is suspended. Review reopening separately before work resumes.")
        require(area in prior and prior[area] == grants[area], "Use the protected base grant.")
        require(all(after.get(p, before.get(p, "")).startswith("100")
                    for p in design.paths if p in before or p in after), f"{key} needs regular product files.")
        require(all(p.startswith(tuple(grants[area]["roots"])) for p in implementation),
                f"Split implementation outside {area} into a separate review.")
        if design.state == "active":
            require(f"{SPECS}{key}/spec.md" in before, f"Land the delegated plan for {key} first.")
    return scoped


def same_obligation(previous, current):
    """Only an explicitly bounded implementation note may change in an active design."""
    def split(text):
        prefix, marker, rest = text.partition("\n### Implementation notes\n")
        notes, boundary, tail = rest.partition("\n## Failure and recovery\n")
        if (marker and boundary and "\n## Design\n" in prefix
                and notes.strip() and not re.search(r"^#|^```", notes, re.M)):
            return prefix, tail
        return None

    parts = split(previous)
    return parts is not None and parts == split(current)


def check_transition(old, new, changed, implementation, before, scoped=()):
    for key in old.keys() - new.keys():
        require(old[key].state == "planned" and not implementation,
                f"{key} cannot be removed. Only withdraw an unimplemented plan in a separate review.")
    for key, design in new.items():
        previous = old.get(key)
        suite_changed = any(p.startswith(f"{SPECS}{key}/test_") for p in changed)
        if design.state == "planned":
            require(not previous or previous.state == "planned", f"{key} cannot deactivate a live contract.")
            require(not (design.paths & implementation),
                    f"{key} is still planned. For a reviewed implementation run "
                    f"python3 -IB tools/verify.py --implement {key} and include the active plan.")
            require(not implementation or (previous == design and not suite_changed),
                    f"{key} must be proposed separately, without product edits.")
            continue
        if previous is None and not implementation and design.paths <= before.keys():
            print(f"{key} records existing behavior. Confirm every case on the unchanged product.")
            continue
        require(previous and not suite_changed, f"{key} needs its unchanged tests on the base first.")
        if previous.state == "planned":
            require(design.paths & implementation, f"{key} needs an implementation in its declared scope.")
            expected = activated_text(previous.text)
        else:
            expected = previous.text
        note = (key in scoped and previous.state == "active" and not implementation
                and previous.paths == design.paths and previous.cases == design.cases
                and previous.inputs == design.inputs and same_obligation(expected, design.text))
        require(design.text == expected or note or adds_legacy_header(previous, design, changed),
                f"{key} changed the approved design. Submit a new proposal first.")
    covered = {p for d in new.values() if d.state == "active" for p in d.paths}
    require(not implementation - covered,
            f"No active design covers {sorted(implementation - covered)}. Start at docs/README.md.")


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def checked_case(test, name):
    """Ordinary unittest can silently accept return values and unawaited bodies."""
    method = getattr(test, "test_" + name)

    def observed(value):
        if value is not None:
            if inspect.iscoroutine(value) or inspect.isgenerator(value):
                value.close()
            raise TypeError(f"{name} must run and assert the result without returning a value.")

    @functools.wraps(method)
    def sync_case():
        observed(method())

    @functools.wraps(method)
    async def async_case():
        observed(await method())

    asynchronous = inspect.iscoroutinefunction(method)
    require(not asynchronous or isinstance(test, unittest.IsolatedAsyncioTestCase),
            f"Use IsolatedAsyncioTestCase or a synchronous adapter for {name}.")
    setattr(test, "test_" + name, async_case if asynchronous else sync_case)


def expand(test, name, groups, counts, deadline):
    method = getattr(test, "test_" + name)
    require(not inspect.iscoroutinefunction(method), f"Use a synchronous adapter for {name}.")

    @functools.wraps(method)
    def each_input():
        for value in itertools.chain.from_iterable(groups):
            if time.monotonic() >= deadline:
                raise TimeoutError("Domain check exceeded the suite deadline.")
            with test.subTest(value=value):
                if method(value) is not None:
                    raise TypeError(f"{name} must assert the result, not return it.")
            counts[name] += 1

    setattr(test, "test_" + name, each_input)


def run_cases(key, design):
    """Run in a fresh interpreter and snapshot so suites cannot share imports."""
    with redirect_stdout(sys.stderr):
        suite = unittest.TestLoader().discover(f"{SPECS}{key}", pattern="test_*.py")
    actual = [test.id().split(".")[-1] for test in flatten(suite)]
    expected = sorted("test_" + case for case in design.cases)
    require(sorted(actual) == expected,
            f"{key} case mismatch. Expected {expected}, discovered {sorted(actual)}. "
            f"Design includes writing unittest methods in {SPECS}{key}/test_*.py. "
            "Rerun the preview with the product unchanged.")
    counts = dict.fromkeys(design.inputs, 0)
    deadline = time.monotonic() + 120
    for test, method in zip(flatten(suite), actual, strict=True):
        name = method.removeprefix("test_")
        if name in design.inputs:
            expand(test, name, design.inputs[name], counts, deadline)
        else:
            checked_case(test, name)
    with redirect_stdout(sys.stderr):
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    require(result.testsRun == len(expected) and not (result.errors or result.skipped
            or result.expectedFailures or result.unexpectedSuccesses),
            f"{key} has errors, missing or skipped observations. Repair the suite.")
    for name, groups in design.inputs.items():
        require(counts[name] == sum(len(group) for group in groups), f"Incomplete domain coverage for {name}.")
    return result, counts


def exercise(key, *, implementing=False):
    design = parse(Path(f"{SPECS}{key}/spec.md").read_text(encoding="utf-8"), key)
    result, counts = run_cases(key, design)
    if implementing:
        require(result.wasSuccessful(), f"{key} violates its contract. Repair the implementation.")
        print(f"Implementation cases passed for {key}.", flush=True)
        return
    if design.state == "planned":
        require(result.failures, f"{key} is planned and already passes. If implementing the reviewed plan, "
                f"run python3 -IB tools/verify.py --implement {key}. "
                "For a new proposal, reproduce the missing behavior before proceeding.")
        print(f"Baseline failure observed for {key}. Review the reason before accepting the plan.")
    else:
        failed = {getattr(test, "test_case", test).id().rsplit(".", 1)[-1].removeprefix("test_")
                  for test, _ in result.failures}
        require(failed <= design.cases.keys(), f"{key} has unregistered failures.")
        print(json.dumps({"change": key, "cases": sorted(design.cases), "failures": sorted(failed),
                          "inputs": counts}), flush=True)
        require(result.wasSuccessful(), f"{key} violates its contract. Repair the implementation.")
    print(f"Checked {key} ({design.state})", flush=True)


def preview(key, root, *, implementing=False):
    mode = "--check-implementation" if implementing else "--preview"
    cmd = [sys.executable, "-IB", str(Path(__file__).resolve()), mode, key]
    return subprocess.run(cmd, cwd=root, stdout=subprocess.PIPE, text=True, timeout=120)


def run_suite(tree, key, design):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "subject"
        root.mkdir()
        env = dict(os.environ, GIT_INDEX_FILE=str(root.parent / "index"))
        git("read-tree", tree, env=env)
        git("checkout-index", "--all", f"--prefix={root}/", env=env)
        result = preview(key, root)
        print(result.stdout, end="")
        require(result.returncode == 0 and result.stdout.endswith(f"Checked {key} ({design.state})\n"),
                f"{key} did not complete. Inspect {SPECS}{key} and the first failed observation.")


def dependencies(key, design):
    """Only direct Basis links declare governing inputs. Other links are references."""
    for line in re.findall(r"^\*\*Basis\*\* (.+(?:\n(?![ \t]*(?:$|```|#)).+)*)", visible(design.text), re.M):
        for raw in re.findall(r"\]\(([^ )\n]+)\)", line):
            link = urlsplit(raw)
            if not link.scheme and not link.netloc and link.path:
                path = posixpath.normpath(posixpath.join(SPECS, key, unquote(link.path)))
                yield path, unquote(link.fragment)


def prose_only(text):
    body = re.sub(r"^```.*?^```[ \t]*$", "", text, flags=re.M | re.S)
    return re.sub(r"<!--.*?-->", "", body, flags=re.S)


def visible(text):
    return re.sub(r"`[^`\n]*`", "", prose_only(text))


def recorded(value):
    return value.strip(" \t`").casefold() not in {
        "", "-", "...", "none", "n/a", "unknown", "pending", "tbd", "todo", "draft", "placeholder",
    }


def heading_ids(text):
    # Inline code contributes to headings. Fenced examples do not.
    headings = re.findall(r"^#{1,6} (.+)$", prose_only(text), re.M)
    return [re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in headings]


def approval(status, owner, review, text):
    """Return a set of reviewed pairs, an empty set for full review or None when unapproved."""
    record, marker, scope = review.partition(" · **Scope** ")
    if (not recorded(owner) or not recorded(record) or re.search(r"[{}]", owner + record)
            or re.search(r"\bpending\b", record, re.I) or "**Scope**" in owner + record):
        return None
    if status == "Accepted" and not marker:
        return set()
    if status != "Accepted in part" or not marker:
        return None
    headings = heading_ids(text)
    grants = set()
    for pair in scope.split(", "):
        if not re.fullmatch(f"{SLUG}#{SLUG}", pair):
            return None
        key, section = pair.split("#")
        if headings.count(section) != 1 or (key, section) in grants:
            return None
        grants.add((key, section))
    return grants


def accepted(text, key=None, section=None):
    headers = re.findall(r"^\*\*Status\*\* (.+?) · \*\*Owner\*\* (.+?) · \*\*Review\*\* (.+)$",
                         prose_only(text), re.M)
    if len(headers) != 1:
        return False
    grants = approval(*headers[0], text)
    return grants is not None and (not grants or (key, section) in grants)


def brief_content(body):
    """A generated project title, a status line and empty headings convey no decision."""
    if any(prompt in body for prompt in ("FOUNDER GATE — REPLACE BEFORE DESIGNING",
           "*What broken reality, structural seam", "*Describe the concrete human breakthrough moment",
           "**Law 1:** *...*", "{Product name}")):
        return False
    if "<!-- /starter:project -->" in body:
        body = body.partition("<!-- /starter:project -->")[2]
    return any(recorded(line) for line in visible(body).splitlines()
               if not line.lstrip().startswith(("#", "**Status**", "**Basis**", "---")))


def has_purpose(body):
    if DRAFT in body or "<!-- /starter:whitepaper-draft -->" in body:
        return False
    # A partial review can govern another record's section, never product direction.
    header = re.split(r"^##+ ", prose_only(body), maxsplit=1, flags=re.M)[0]
    return accepted(header) and accepted(body) and brief_content(body)


def purpose(root):
    """Describe the committed document. Owner authority still comes from its actual decision."""
    head = git("-C", root, "rev-parse", "HEAD").strip()
    paper = root / "WHITEPAPER.md"
    body = git("-C", root, "show", f"{head}:WHITEPAPER.md")
    require(paper.is_file() and paper.resolve() == paper and paper.read_bytes() == body.encode(),
            "WHITEPAPER.md differs from the committed decision. Review it separately.")
    status = "ON_FILE" if has_purpose(body) else "DRAFT"
    entries = files(head, root)
    count = sum(product(p) for p in entries)
    result = {"revision": head, "purpose": status, "document": "WHITEPAPER.md", "product_files": count}
    if status == "DRAFT":
        result["next_decision"] = ("Quote the operation from the current user request. For that operation give "
                                   "specific sample values, the exact observable result, a false success and "
                                   "one owner decision. Label the example as proposed. "
                                   "If it conflicts with the project description, surface the conflict. "
                                   "Hold product design and code until approval.")
        return result
    plans = sorted(p[len(SPECS):-len("/spec.md")] for p in entries
                   if re.fullmatch(rf"{SPECS}{SLUG}/spec\.md", p))
    if plans:
        result["base_plans"] = plans
        result["implementation"] = ("Read the matching base plan and confirm its authority. "
                                    "After implementing a reviewed plan run python3 -IB tools/verify.py "
                                    "--implement " + (plans[0] if len(plans) == 1 else "ID"))
    elif not count:
        result["first_design"] = ("If authorized to propose, run python3 -IB tools/documents.py new change ID. "
                                  "Write the cases before measuring the baseline. A missing entry point "
                                  "can be the first failing assertion. No product stub is needed.")
    return result


def approved_input(tree, path, key, section):
    body = git("show", f"{tree}:{path}")
    if path == "WHITEPAPER.md":
        require(has_purpose(body), "Establish the owner-approved whitepaper on the base.")
    else:
        require(accepted(body, key, section),
                f"{key} needs an accepted governing document at {path}. "
                f"Check review scope for {key}#{section} or obtain a full decision.")
    return body.encode()


def check_inputs(tree, after, new, changed, implementation):
    grants = authority(tree, after)
    for key, design in new.items():
        if design.state == "active":
            require((delegated(key, design, grants) or accepted(design.text))
                    and any(p == "WHITEPAPER.md" for p, _ in dependencies(key, design)),
                    f"{key} needs an accepted plan with the governing whitepaper in Basis.")
        for path, section in dependencies(key, design):
            require(after.get(path, "").startswith("100") and path.endswith(".md"),
                    f"Missing governing document {path} for {key}.")
            if design.state != "active" and not area_for(key, grants):
                continue
            require(not (path in changed and (design.paths & implementation or f"{SPECS}{key}/spec.md" in changed)),
                    f"Review {path} separately before implementing {key}.")
            if path != "WHITEPAPER.md":
                approved_input(tree, path, key, section)


def verify(args):
    if not args.staged and not args.release:
        require(not git("status", "--porcelain"),
                "Committed checks need a clean tree. Preview one design with --preview ID "
                "or stage the intended changes and add --staged.")
    tree = git("write-tree").strip() if args.staged else git("rev-parse", "HEAD").strip()
    base = tree if args.release else args.base
    if base != INITIAL:
        base = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
    before, after = files(base), files(tree)
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    require(after.get("WHITEPAPER.md", "").startswith("100"), "Missing WHITEPAPER.md.")
    old, new = read_designs(base, before), read_designs(tree, after)
    implementation = {p for p in changed if product(p)}
    if new or implementation or args.release:
        paper = git("show", f"{tree}:WHITEPAPER.md")
        changing_contract = implementation or any(p.startswith(SPECS) for p in changed)
        require(has_purpose(paper)
                and not ("WHITEPAPER.md" in changed and changing_contract),
                "Establish the owner-approved whitepaper on the base before product work.")
    if args.release:
        require(any(d.state == "active" for d in new.values()), "No active design to qualify.")
        require(not git("status", "--porcelain"), "Use a clean checkout for release checks.")
        coverage = {p for d in new.values() if d.state == "active" for p in d.paths}
        missing = sorted(p for p in after if product(p) and p not in coverage)
        require(not missing, f"Release paths without active coverage: {missing}")
    scoped = check_delegation(base, tree, before, after, new, changed, implementation)
    check_transition(old, new, changed, implementation, before, scoped)
    check_inputs(tree, after, new, changed, implementation)
    print(f"Design basis {base} / candidate {tree} / {len(new)} designs.", flush=True)
    for key, design in new.items():
        print(f"{key} {design.state}: {', '.join(sorted(design.cases))}", flush=True)
        if design.state == "active" and key in old and old[key].state == "planned":
            missing = design.paths - before.keys() - after.keys()
            require(not missing, f"{key} is missing declared paths: {sorted(missing)}.")
            print(f"Replaying the approved baseline for {key} on {base}.", flush=True)
            run_suite(base, key, old[key])
        if design.state == "active" or (not args.release and any(
            p.startswith(f"{SPECS}{key}/") for p in changed
        )):
            run_suite(tree, key, design)
    print("Design checks passed.")


def check_working_inputs(key, plan, head, entries):
    for name, section in {("WHITEPAPER.md", ""), *dependencies(key, plan)}:
        path = Path(name)
        require(entries.get(name, "").startswith("100") and name.endswith(".md")
                and path.is_file() and path.resolve() == path.absolute(),
                f"Missing governing document {name} for {key}.")
        require(path.read_bytes() == approved_input(head, name, key, section),
                f"Review {name} separately before implementing {key}.")


def proposal_baseline(head, key, body):
    # A supporting draft can be proposed together with a non-delegated
    # plan. Its path still has to be eligible as a governing document.
    for name, _ in dependencies(key, parse(body.decode(), key)):
        path = Path(name)
        require(path.suffix == ".md" and not path.is_absolute() and ".." not in path.parts
                and path.is_file() and path.resolve() == path.absolute(),
                f"Missing governing document {name} for {key}. "
                "Keep background evidence outside Basis.")
    changed = git("diff", "--name-only", "-z", head) + git("ls-files", "--others", "--exclude-standard", "-z")
    edits = sorted(p for p in changed.split("\0") if p and product(p))
    require(not edits, f"Preview the proposal on the unchanged product. Isolate {edits}. "
            f"For a reviewed implementation run python3 -IB tools/verify.py --implement {key}.")
    require(Path("WHITEPAPER.md").read_bytes() == approved_input(head, "WHITEPAPER.md", "proposal", ""),
            "Review the governing whitepaper before proposing a product change.")


def replace_plan(path, original, active):
    # A stopped writer can leave a scratch copy, never a truncated design.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".activation-", suffix="~") as folder:
        copy = Path(folder) / path.name
        copy.write_bytes(active)
        copy.chmod(path.stat().st_mode & 0o777)
        require(copy.read_bytes() == active, f"Incomplete activation of {path}. Retry the command.")
        require(path.resolve() == path.absolute() and path.read_bytes() == original,
                f"{path} changed during activation. Reconcile it before retrying.")
        copy.replace(path)


def activation_inputs(key, *, proposal=False):
    """Validate the working design against the committed authority without writing."""
    require(re.fullmatch(SLUG, key), "Expected a change ID.")
    folder = f"{SPECS}{key}/"
    path = Path(folder + "spec.md")
    require(path.resolve() == path.absolute(), "Use a regular design path.")
    current = path.read_bytes()
    head = git("rev-parse", "HEAD").strip()
    entries = files(head)
    if str(path) not in entries:
        require(proposal, f"{key} needs an accepted plan on the base.")
        proposal_baseline(head, key, current)
        return  # Adoption of existing behavior still requires the complete base check.
    require(entries[str(path)].startswith("100"), "Use a regular design on the base.")
    original = git("show", f"{head}:{path}").encode()
    plan = parse(original.decode(), key)
    if proposal and parse(current.decode(), key).state == "planned":
        require(plan.state == "planned", f"{key} cannot deactivate a live contract.")
        proposal_baseline(head, key, current)
        return
    grants = authority(head, entries)
    delegated_plan = delegated(key, plan, grants)
    if delegated_plan:
        require(not grants[area_for(key, grants)].get("suspended"), f"{key} is suspended.")
    require(delegated_plan or accepted(plan.text),
            f"{key} needs an accepted plan on the base.")
    check_working_inputs(key, plan, head, entries)
    require(not git("diff", "--name-only", head, "--", folder, f":(exclude){path}") and
            not git("ls-files", "--others", "--exclude-standard", "--", folder),
            f"{key} has changes to its accepted suite. Preserve the tests.")
    active = activated_text(plan.text).encode() if plan.state == "planned" else original
    require(current == active or (not proposal and current == original),
            f"{key} differs from its accepted contract. Preserve the design and use "
            f"python3 -IB tools/verify.py --implement {key}.")
    return head, plan, path, current, active


def activation(key, *, write=False):
    if write:
        # The legacy entry point must use the same checks and the same writer.
        if __name__ == "__main__":
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import verify
        verify.verify(argparse.Namespace(implement=key))
    else:
        activation_inputs(key, proposal=True)


def active_key(designs, key):
    choices = sorted(name for name, item in designs.items() if item.state == "active")
    if key is None and len(choices) == 1:
        return choices[0]
    require(key in choices, f"Choose one active change ID from {choices}.")
    return key


def observation(line, key, design):
    observed = json.loads(line)
    require(isinstance(observed, dict) and observed.get("change") == key
            and observed.get("cases") == sorted(design.cases)
            and isinstance(observed.get("failures"), list)
            and all(isinstance(name, str) and name in design.cases for name in observed["failures"]),
            "Incomplete case evidence.")
    counts = {name: sum(group.stop - group.start if isinstance(group, range) else len(group)
                        for group in groups) for name, groups in design.inputs.items()}
    require(observed.get("inputs") == counts and all(type(v) is int for v in observed["inputs"].values()),
            "Incomplete input evidence.")
    return observed


def review(key):
    """Report one committed obligation. A failed probe cannot stand in for a failed assertion."""
    row = {"revision": None, "change": key, "verdict": "UNKNOWN"}
    try:
        head = row["revision"] = git("rev-parse", "HEAD").strip()
        require(not git("status", "--porcelain"), "Review requires a clean checkout.")
        entries = files(head)
        designs = read_designs(head, entries)
        key = row["change"] = active_key(designs, key)
        check_inputs(head, entries, {key: designs[key]}, set(), set())
        check_working_inputs(key, designs[key], head, entries)
        result = preview(key, Path.cwd())
        require(git("rev-parse", "HEAD").strip() == head and not git("status", "--porcelain"),
                "Review inputs changed during execution.")
        lines = result.stdout.splitlines()
        require(lines, "No complete case observations. See the test diagnostics.")
        observed = observation(lines[0], key, designs[key])
        failed = bool(observed["failures"])
        require((failed and result.returncode == 1 and len(lines) == 1)
                or (not failed and result.returncode == 0 and lines[1:] == [f"Checked {key} (active)"]),
                "Inconsistent test result.")
        row.update(cases=observed["cases"], failures=observed["failures"], inputs=observed["inputs"],
                   verdict="FAIL" if failed else "PASS")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        row["reason"] = str(error)
    print(json.dumps(row, sort_keys=True))
    return {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}[row["verdict"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--owner-plan", action="store_true", help="Print the proposed ownership block. No writes.")
    mode.add_argument("--delegations", action="store_true", help="List committed architecture grants and their limits.")
    mode.add_argument("--purpose", action="store_true", help="Check the committed whitepaper and working copy.")
    mode.add_argument("--base", help="Protected base commit. Compare with HEAD by default.")
    mode.add_argument("--release", action="store_true", help="Verify coverage of a clean committed tree.")
    mode.add_argument("--activate", metavar="ID", help="Alias for verify.py --implement ID.")
    mode.add_argument("--preview", metavar="ID", help="Run one working-copy suite without staging or approval.")
    mode.add_argument("--check-implementation", metavar="ID", help="Require passing cases without changing state.")
    mode.add_argument("--review", nargs="?", const="", metavar="ID", help="Print the committed case verdict as JSON.")
    parser.add_argument("--staged", action="store_true", help="Use the Git index as the candidate.")
    args = parser.parse_args()
    if args.staged and not args.base:
        parser.error("--staged requires --base")
    try:
        if args.owner_plan:
            grants = areas(Path(ARCHITECTURE).read_text())
            before = files("HEAD")
            check_prefixes(authority("HEAD", before), grants, before)
            print(ownership(grants))
            return
        if args.delegations:
            print(json.dumps(load_areas(Path.cwd()), ensure_ascii=False))
            return
        if args.purpose:
            decision = purpose(Path.cwd())
            print(json.dumps(decision))
            sys.exit(0 if decision["purpose"] == "ON_FILE" else 1)
        if args.review is not None:
            sys.exit(review(args.review or None))
        if args.activate:
            activation(args.activate, write=True)
        elif args.preview or args.check_implementation:
            key = args.preview or args.check_implementation
            require(re.fullmatch(SLUG, key), "Expected a change ID.")
            # The isolated suite runs in the submitted snapshot, which can differ from the checker's directory.
            sys.path.insert(0, str(Path.cwd()))
            exercise(key, implementing=bool(args.check_implementation))
        else:
            verify(args)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"Design check failed: {error}")


if __name__ == "__main__":
    main()
