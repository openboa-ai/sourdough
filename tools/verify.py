"""Run the local submission checks and optionally prepare a PR from verified facts."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import check_design as design
import check_pr_budget as budget

ROOT = Path(__file__).resolve().parents[1]


def snapshot(staged):
    git = design.git
    if git("diff", "--name-only", "-z") or git("ls-files", "--others", "--exclude-standard", "-z"):
        raise ValueError("Unstaged or untracked files. Isolate the change and stage its complete inputs.")
    head = git("rev-parse", "HEAD").strip()
    tree = git("write-tree").strip()
    if not staged and tree != git("rev-parse", "HEAD^{tree}").strip():
        raise ValueError("Commit staged work or check it with --staged.")
    return head, tree


def run(*args):
    subprocess.run([sys.executable, "-IB", *args], check=True)


def references(changes, designs):
    paths = budget.changed_plans(changes)
    for key, spec in designs.items():
        if spec.paths.intersection(changes):
            paths.add(f"{design.SPECS}{key}/spec.md")
    return sorted(paths)


def draft(base, head, changes, designs, prior=1):
    paths = references(changes, designs)
    floor = max(prior, budget.minimum_tier(changes), 2 if paths else 1)
    planned = budget.changed_plans(changes)
    for key, spec in designs.items():
        name = f"{design.SPECS}{key}/spec.md"
        if name in planned:
            floor = max(floor, budget.design_floor(name, spec.paths))
    fields = {
        "Tier": str(floor),
        "Revision": head,
        "Command": f"`python3 -IB tools/verify.py --base {base}`",
        "Observed": f"exit 0, local checks on {head} covering {len(changes)} changed paths.",
    }
    if paths:
        fields["Design"] = ", ".join(f"`{path}`" for path in paths)
    template = (ROOT / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    for line in template.splitlines():
        label = line.removeprefix("- ").partition(":")[0]
        yield f"- {label}: {fields[label]}" if label in fields else line


def history(base, head="HEAD"):
    """Report committed inputs only. A restored path still needs an explanation."""
    def resolve(ref):
        return design.git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()

    def diff(left, right):
        raw = design.git("diff", "--no-renames", "--name-only", "-z", left, right, "--")
        return set(raw.split("\0")) - {""}

    start, end = resolve(base), resolve(head)
    if design.git("merge-base", start, end).strip() != start:
        raise ValueError("Use an ancestor as the history base.")
    net = diff(start, end)
    steps, touched = [], set()
    for entry in design.git("rev-list", "--reverse", "--topo-order", "--parents", f"{start}..{end}").splitlines():
        commit, *parents = entry.split()
        if not parents:
            raise ValueError("Separate unrelated root histories before review.")
        paths = diff(parents[0], commit)
        steps.append({"revision": commit, "parent": parents[0], "paths": sorted(paths)})
        touched.update(paths)
    owners = {}
    for label, tree in (("base", start), ("head", end)):
        contracts = design.read_designs(tree, design.files(tree))
        owners[label] = {path: references({path}, contracts) for path in sorted(touched) if design.product(path)}
    return {"base": start, "head": end, "commits": steps, "endpoint_designs": owners,
            "net_paths": sorted(net), "restored_paths": sorted(touched - net),
            "next": "Compare each case and a neighbor before and after. Inspect restored paths."
                    if net else "Hold submission. No net change remains."}


def report(base, head):
    branch = design.git("branch", "--show-current").strip()
    if not budget.conventions.valid_branch(branch):
        raise ValueError("Use a descriptive topic branch before preparing a PR. See CONTRIBUTING.md.")
    changes = {}
    budget.parse_numstat(ROOT, base=base, head=head, staged=False, changes=changes)
    if not changes:
        raise ValueError("No net change remains. Inspect --history BASE before drafting a PR.")
    designs = design.read_designs(head, design.files(head))
    print("\nReview the history and fill the remaining judgment fields.")
    print(design.git("log", "--reverse", "--format=%h %s", f"{base}..{head}", "--"))
    prior = budget.prior_floor(ROOT, base, budget.changed_plans(changes))
    print("\n".join(draft(base, head, changes, designs, prior)))


def preview_floor(key):
    name = f"{design.SPECS}{key}/spec.md"
    proposal = design.parse((ROOT / name).read_text(), key)
    return max(budget.prior_floor(ROOT, "HEAD", {name}), budget.design_floor(name, proposal.paths))


def implementation_inputs(key):
    approval = design.activation_inputs(key)
    head, plan, _, _, _ = approval
    changes = design.git("diff", "--no-renames", "--name-only", "-z", head)
    changes += design.git("ls-files", "--others", "--exclude-standard", "-z")
    edits = {p for p in changes.split("\0") if p and design.product(p)}
    design.require(not edits - plan.paths, f"Isolate edits outside {key}: {sorted(edits - plan.paths)}.")
    design.require(plan.state == "active" or edits, f"Implement {key} in its declared paths first.")
    inputs = {}
    for name in sorted(plan.paths):
        path = Path(name)
        design.require(path.resolve() == path.absolute(), f"Expected a regular product path at {name}.")
        if path.exists():
            design.require(path.is_file(), f"Expected a regular file at {name}.")
            with path.open("rb") as source:
                inputs[name] = (path.stat().st_mode, hashlib.file_digest(source, "sha256").digest())
        else:
            design.require(name in design.files(head), f"Missing declared product path {name}.")
    return approval, inputs


def implement(key):
    before = implementation_inputs(key)
    run("tools/check_context.py")
    result = design.preview(key, Path.cwd(), implementing=True)
    design.require(result.returncode == 0 and result.stdout.endswith(f"Implementation cases passed for {key}.\n"),
                   f"{key} did not complete its acceptance suite. Check the implementation.")
    print(result.stdout, end="")
    run("tools/check_quality.py", "--preview")
    design.require(implementation_inputs(key) == before, "Inputs changed during verification. Rerun after review.")
    (_, _, path, current, active), _ = before
    if current != active:
        design.replace_plan(path, current, active)
    print(f"{key} active locally. Review the product and {path} together. Submission remains unverified.")


def verify(args):
    if Path.cwd().resolve() != ROOT:
        raise ValueError("Run at the repository root.")
    if args.implement:
        implement(args.implement)
        return
    if args.preview:
        run("tools/check_context.py")
        design.activation(args.preview)
        print(f"Design review requires at least Tier {preview_floor(args.preview)}. "
              "Raise it for any additional risks in docs/sdlc.md.", flush=True)
        run("tools/check_design.py", "--preview", args.preview)
        run("tools/check_quality.py", "--preview")
        return
    head, tree = snapshot(args.staged)
    if args.release:
        options = ["--release"]
    else:
        base = design.git("rev-parse", "--verify", "--end-of-options", (args.base or "HEAD") + "^{commit}").strip()
        subprocess.run(["git", "merge-base", "--is-ancestor", base, head], check=True)
        options = ["--base", base, *(["--staged"] if args.staged else [])]
        run(".github/scripts/check_pr_budget.py", *options)
    run("tools/check_context.py", *(["--qualify"] if args.release else ["--base", base]))
    run("tools/check_quality.py")
    run("tools/check_design.py", *options)
    for suite in (".github/scripts", "tools"):
        run(".github/scripts/run_required_tests.py", suite)
    if snapshot(args.staged) != (head, tree):
        raise ValueError("Inputs changed during verification. Recheck the intended snapshot.")
    print(f"Local checks passed for {head} with tree {tree}.")
    if args.pr:
        report(base, head)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--history", metavar="BASE", help="Trace committed paths, reversals and endpoint designs.")
    group.add_argument("--status", metavar="ID", help="Inspect a change without running product code.")
    group.add_argument("--inspect", metavar="ROOT", type=Path, help="Preview migration against a local Git repository.")
    parser.add_argument("--against", metavar="SHA", help="Protected base for a change status comparison.")
    parser.add_argument("--case-report", type=Path, help="Saved --review output for this exact change and revision.")
    parser.add_argument("--json", action="store_true", help="Return status or migration details as JSON.")
    group.add_argument("--preview", metavar="ID", help="Check working files and one suite without Git writes.")
    group.add_argument("--implement", metavar="ID", help="Check one reviewed implementation and activate it locally.")
    group.add_argument("--staged", action="store_true", help="Check an isolated index against HEAD.")
    group.add_argument("--base", help="Check the committed branch against this ancestor.")
    group.add_argument("--release", action="store_true", help="Require reviewed evaluations and full coverage.")
    parser.add_argument("--pr", action="store_true", help="Print an editable draft after --base checks.")
    args = parser.parse_args()
    if args.pr and not args.base:
        parser.error("--pr requires --base")
    if (args.against is not None or args.case_report) and not args.status:
        parser.error("--against and --case-report require --status")
    if args.json and not (args.status or args.inspect or args.history):
        parser.error("--json requires --status, --history or --inspect")
    try:
        if args.history is not None:
            if Path.cwd().resolve() != ROOT:
                raise ValueError("Run at the repository root.")
            print(json.dumps(history(args.history), ensure_ascii=False, indent=None if args.json else 2))
            return
        if args.status is not None or args.inspect:
            import handoff
            if Path.cwd().resolve() != ROOT:
                raise ValueError("Run at the repository root.")
            row = (handoff.adoption(args.inspect) if args.inspect else
                   handoff.inspect(ROOT, args.status, args.against, args.case_report, budget))
            print(json.dumps(row, ensure_ascii=False, indent=None if args.json else 2))
            return
        verify(args)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Verification stopped: {exc}")


if __name__ == "__main__":
    main()
