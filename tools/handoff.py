"""Read-only change handoff. Never run a consumer, approve work or infer an installation."""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path

import check_context
import check_delivery
import check_design as design


def project(root, base):
    head = design.git("rev-parse", "HEAD").strip()
    if base is not None:
        design.require(re.fullmatch("[0-9a-f]{40}", base), "Supply a full protected base revision.")
        design.require(design.git("merge-base", base, head).strip() == base, "Reconcile the base first.")
    return {
        "revision": head, "base": base, "purpose": design.purpose(root)["purpose"],
        "source": "unchecked", "qualification": "unchecked", "destination": "unobserved",
        "authority": "unconfirmed", "review": ["Confirm the protected base and live review requests."],
    }


def summarize_review(row, plan, report):
    if not report:
        return
    text = report.read_text(encoding="utf-8")
    supplied = json.loads(text, object_pairs_hook=check_delivery.unique)
    review = design.observation(text, row["change"], plan)
    design.require(supplied.get("revision") == row["revision"], "Stale case report.")
    expected = "FAIL" if review["failures"] else "PASS"
    design.require(supplied.get("verdict") == expected, "Inconsistent case report.")
    row.update(source="reported_" + expected.lower(), failures=review["failures"])


def owner_conflicts(owners, paths):
    # An anchored rule must match the first component. A basename rule may
    # match at any depth. Leave deeper overlaps and other syntax to the provider.
    parts = [path.split("/") for path in paths]
    for line in owners.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        pattern = line.split()[0]
        first = pattern.removeprefix("/").split("/", 1)[0]
        candidates = (part for path in parts for part in (path[:1] if pattern.startswith("/") else path))
        if not re.fullmatch(r"[.0-9A-Za-z_*-]+", first) or any(fnmatchcase(p, first) for p in candidates):
            yield f"Check effective CODEOWNERS pattern {pattern}."


def scope(row, key, plan, entries, budget):
    """Compute a lower bound. A matching path cannot establish risk or review authority."""
    head, base = row["revision"], row["base"]
    path = row["plan"]
    floor = budget.design_floor(path, plan.paths)
    row["tier_floor"] = floor
    if base is None:
        return
    before = design.files(base)
    changes = {}
    budget.parse_numstat(Path.cwd(), base=base, head=head, staged=False, changes=changes)
    required = budget.changed_plans(changes) | {path}
    _, proposed = budget.review_inputs(Path.cwd(), head, changes, required)
    floor = max(floor, proposed, budget.prior_floor(Path.cwd(), base, required))
    row["tier_floor"] = floor
    reasons = grant_reasons(key, plan, base, before, floor)
    if any(before.get(p) != entries.get(p) for p in design.AUTHORITY):
        reasons.append("Review governing changes separately.")
    other = sorted(p for p in changes if p not in plan.paths and not p.startswith(f"{design.SPECS}{key}/"))
    if other:
        reasons.append("Outside this plan: " + ", ".join(other))
    if any(p not in entries or not entries[p].startswith("100") for p in changes):
        reasons.append("Review removals, renames and non-regular files separately.")
    row["authority"] = "review_required" if reasons else "candidate_only"
    row["review"] = reasons + ["Check actual effects, protected rules, registration and current reviews."]


def grant_reasons(key, plan, base, before, floor):
    grants = design.authority(base, before)
    area = design.area_for(key, grants)
    reasons = []
    if plan.state == "active":
        prior = design.read_designs(base, before).get(key)
        if not prior or design.activated_text(prior.text) != plan.text:
            reasons.append("Check the active plan against the reviewed contract on the base.")
    if floor >= 3:
        reasons.append("Tier 3 requires a maintainer decision.")
    if not area or grants[area].get("suspended"):
        reasons.append("No active grant for this prefix on the base.")
    elif not design.delegated(key, plan, grants):
        reasons.append("Plan does not inherit the grant.")
    if area:
        owners = design.git("show", f"{base}:{design.OWNERS}").split(design.GRANT_START)[0]
        reasons.extend(owner_conflicts(owners, plan.paths))
    return reasons


def inspect(root, key, base, report, budget):
    design.require(re.fullmatch(design.SLUG, key), "Expected a change ID.")
    row = project(root, base)
    head = row["revision"]
    row.update(change=key, plan=f"{design.SPECS}{key}/spec.md")
    if design.git("status", "--porcelain"):
        row.update(source="working_changes", next="Inspect git status and the diff before resuming.")
        return row
    if row["purpose"] != "ON_FILE":
        row["next"] = "Establish the product decision before proposing behavior."
        return row
    entries = design.files(head)
    plan = design.read_designs(head, entries).get(key)
    if plan is None:
        row.update(source="no_plan", next="python3 -IB tools/documents.py records change --json")
        return row
    row.update(state=plan.state, title=plan.text.splitlines()[0].removeprefix("# "),
               cases=plan.cases, paths=sorted(plan.paths),
               basis=[p + ("#" + section if section else "") for p, section in design.dependencies(key, plan)])
    scope(row, key, plan, entries, budget)
    row["destination_check"] = "Use docs/delivery.md with the target adapter and a separate recovery observation."
    progression(row, plan, key, base, head, report, root)
    design.require(design.git("rev-parse", "HEAD").strip() == head and not design.git("status", "--porcelain"),
                   "Inputs changed. Repeat the handoff.")
    return row


def progression(row, plan, key, base, head, report, root):
    if plan.state == "planned":
        design.require(not report, "A planned change has no active verdict.")
        row["next"] = f"python3 -IB tools/verify.py --preview {key}"
        row["source"] = "proposal"
        if base and design.git("rev-parse", f"{head}:{design.SPECS}{key}").strip() == tree_at(base, key):
            design.activation_inputs(key)
            row.update(source="plan_on_base", next=f"After confirming review, implement and run "
                       f"python3 -IB tools/verify.py --implement {key}")
    else:
        design.activation_inputs(key)
        summarize_review(row, plan, report)
        pending = check_context.pending(root, check_context.catalog(root))
        row.update(pending=sorted(pending), qualification="missing_reviews" if pending else "release_check_needed")
        row["next"] = f"python3 -IB tools/check_design.py --review {key}"
        if row["source"] == "reported_fail":
            row["next"] = "Repair the failed cases and rerun the committed review."
        if row["source"] == "reported_pass":
            row["next"] = ("python3 -IB tools/check_context.py --pending" if pending
                           else "python3 -IB tools/verify.py --release")


def tree_at(commit, key):
    path = f"{design.SPECS}{key}"
    if not design.git("ls-tree", commit, "--", path):
        return None
    return design.git("rev-parse", f"{commit}:{path}").strip()


def adoption(root):
    """Inspect Git objects with the starter's rules. Never import or invoke downstream tools."""
    root = root.resolve(strict=True)
    git = design.git
    design.require(Path(git("-C", root, "rev-parse", "--show-toplevel").strip()).resolve() == root,
                   "Choose the destination repository root.")
    head = git("-C", root, "rev-parse", "HEAD").strip()
    entries = design.files(head, root)

    def read(path):
        if path not in entries:
            return ""
        design.require(entries[path].startswith("100"), f"Check {path} separately.")
        return git("-C", root, "show", f"{head}:{path}")

    issues = []
    if not design.has_purpose(read("WHITEPAPER.md")):
        issues.append("Confirm the existing owner decision before adopting the whitepaper format.")
    if not design.accepted(read(design.ARCHITECTURE)):
        issues.append("Architecture missing or only partly accepted. Preserve the existing limits.")
    try:
        grants = design.authority(head, entries, root)
        if not grants:
            issues.append("No architecture grants recognized.")
    except ValueError as error:
        issues.append(str(error))
        grants = {}
    formal = sorted(p for p in entries if p.startswith("specs/formal/") and design.product(p))
    if formal:
        issues.append("Review formal inputs counted as product files. Preserve native checks.")
    ids = {p.split("/")[2] for p in entries if p.startswith(design.SPECS) and p.endswith("/spec.md")}
    prefixes = {key.split("-")[0] for key in ids if "-" in key}
    managed = set(check_context.inventory_and_skills(check_context.ROOT)[0])
    starter = design.files(git("rev-parse", "HEAD").strip())
    changed = sorted(p for p in managed if p in starter and starter[p] != entries.get(p))
    design.require(git("-C", root, "rev-parse", "HEAD").strip() == head, "Destination changed.")
    return dict(revision=head, issues=issues, existing_prefixes=sorted(prefixes),
                grants=sorted(grants), formal_inputs=formal, differing_sources=changed,
                review="Compare committed files and actual branch rules before an update. No grants inferred.")
