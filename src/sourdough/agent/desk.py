"""Isolated 3-tier Private Desk hygiene, DeskHandle, default skills loader, and post-commit projection."""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from ..errors import DomainRefused

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "default_skills"
_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_MAX_DRAFT_BYTES = 256 * 1024


def validate_safe_name(name: str, label: str = "name") -> str:
    if not isinstance(name, str) or _SAFE_NAME_RE.fullmatch(name) is None:
        raise DomainRefused(f"Invalid {label}: {name!r}")
    if name in (".", "..") or ".." in name:
        raise DomainRefused(f"Invalid {label}: {name!r}")
    return name


def _ensure_private_dir(path: Path) -> Path:
    resolved = path.absolute()
    resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(resolved)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DomainRefused(f"Desk path must be a non-symlink directory: {resolved}")
    os.chmod(resolved, 0o700)
    return resolved


def _write_private_file(path: Path, text: str) -> None:
    if path.is_symlink():
        raise DomainRefused(f"Refused to write through symlink: {path}")
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    if tmp.is_symlink():
        tmp.unlink()
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | _O_NOFOLLOW, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _read_private_file(path: Path, *, max_bytes: int = _MAX_DRAFT_BYTES) -> str:
    if not path.exists():
        raise DomainRefused(f"File not found: {path.name}")
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise DomainRefused(
            f"Desk file must be a regular non-symlink file: {path.name}"
        )
    if info.st_nlink != 1:
        raise DomainRefused(f"Desk file cannot be hard-linked: {path.name}")
    if info.st_size > max_bytes:
        raise DomainRefused(f"Desk file exceeds {max_bytes}-byte limit: {path.name}")
    fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    try:
        raw = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise DomainRefused(f"Desk file exceeds {max_bytes}-byte limit: {path.name}")
    return raw.decode("utf-8")


def load_core_default_skills() -> dict[str, str]:
    """Load all built-in Core workplace skills (audience_scope='company')."""
    skills: dict[str, str] = {}
    if not _DEFAULT_SKILLS_DIR.is_dir():
        return skills
    for path in sorted(_DEFAULT_SKILLS_DIR.glob("*.md")):
        slug = validate_safe_name(path.stem, "skill_name")
        skills[slug] = path.read_text(encoding="utf-8")
    return skills


def _extract_skill_summary(markdown: str) -> str:
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("description:"):
            return stripped.split(":", 1)[1].strip()
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith(("#", "---")):
            return stripped[:140]
    return "Workplace procedure"


def render_agents_markdown(
    *,
    company_name: str,
    agent_id: str,
    display_name: str,
    title: str,
    role_names: Sequence[str],
    installed_domains: Sequence[str],
    skill_summaries: Mapping[str, str],
    company_charter: str = "",
) -> str:
    """Render deterministic AGENTS.md projected strictly post-commit into an employee Desk."""
    roles_text = ", ".join(sorted(role_names)) if role_names else "(no assigned roles)"
    domains_text = ", ".join(sorted(installed_domains)) if installed_domains else "core"
    lines = [
        f"# {display_name} — {title or 'Employee'} ({company_name})",
        "",
        f"- **Principal ID:** `{agent_id}`",
        f"- **Active Roles:** {roles_text}",
        f"- **Active Domains:** {domains_text}",
        "",
    ]
    clean_charter = (company_charter or "").strip()
    if clean_charter:
        lines.extend(
            [
                "## Company Charter",
                clean_charter,
                "",
            ]
        )
    lines.extend(
        [
            "## Workplace Operating Rules",
            "1. Operate proactively toward the Company Charter within your Roles and Grants without waiting for manual Board nudges; escalate to the Board only when an action exceeds your authority or risk/budget bounds.",
            "2. Every internal and external action flows strictly through `CompanyGateway`.",
            "3. Never attempt to access company databases, raw secrets, or external endpoints directly.",
            "4. If an action returns `policy_denied` with `requestable: true`, submit a formal `permission` approval via `approval.create`.",
            "5. Every wake arrives in your single `Inbox` as one or more batched `Event`s (`timer:due` from a `follow_up` or `schedule` Timer, direct/mentioned `message:posted`, `approval:*`, or subscribed broadcast): treat every Event as a level-triggered hint, read authoritative live state before acting, and default to staying quiet when no Board or teammate message is genuinely needed.",
            "",
            "## Available Skills (`skills/<name>/SKILL.md`)",
        ]
    )
    for slug in sorted(skill_summaries):
        lines.append(f"- `{slug}` (`skills/{slug}/SKILL.md`): {skill_summaries[slug]}")
    lines.append("")
    return "\n".join(lines)


def project_desk_files(
    desk_root: Path,
    *,
    company_name: str,
    agent_id: str,
    display_name: str,
    title: str,
    role_names: Sequence[str],
    installed_domains: Sequence[str],
    domain_skills: Mapping[str, str] | None = None,
    company_charter: str = "",
) -> Path:
    """Materialize 3-tier Private Desk directories, AGENTS.md, and skills/ post-commit."""
    root = _ensure_private_dir(desk_root)
    skills_dir = _ensure_private_dir(root / "skills")
    dot_desk = _ensure_private_dir(root / ".desk")
    _ensure_private_dir(dot_desk / "drafts")
    _ensure_private_dir(dot_desk / "scratch")

    merged_skills = load_core_default_skills()
    if domain_skills:
        for raw_slug, body in domain_skills.items():
            slug = validate_safe_name(raw_slug, "skill_name")
            merged_skills[slug] = body

    # Remove stale projected skill directories cleanly.
    for existing in sorted(skills_dir.iterdir()):
        if existing.name not in merged_skills:
            if existing.is_symlink() or existing.is_file():
                existing.unlink()
            elif existing.is_dir():
                shutil.rmtree(existing)

    summaries: dict[str, str] = {}
    for slug, body in sorted(merged_skills.items()):
        sdir = _ensure_private_dir(skills_dir / slug)
        _write_private_file(sdir / "SKILL.md", body)
        summaries[slug] = _extract_skill_summary(body)

    agents_md = render_agents_markdown(
        company_name=company_name,
        agent_id=agent_id,
        display_name=display_name,
        title=title,
        role_names=role_names,
        installed_domains=installed_domains,
        skill_summaries=summaries,
        company_charter=company_charter,
    )
    _write_private_file(root / "AGENTS.md", agents_md)
    return root


def read_desk_draft(desk_root: Path, draft_name: str) -> str:
    """Read one private draft under .desk/drafts/ (invoked strictly via CompanyGateway)."""
    clean = validate_safe_name(draft_name, "draft_name")
    drafts_dir = _ensure_private_dir(desk_root / ".desk" / "drafts")
    return _read_private_file(drafts_dir / clean)


def write_desk_draft(
    desk_root: Path, draft_name: str, content: str
) -> dict[str, object]:
    """Write one private draft under .desk/drafts/ (invoked strictly via CompanyGateway)."""
    clean = validate_safe_name(draft_name, "draft_name")
    if not isinstance(content, str):
        raise DomainRefused("Draft content must be a string")
    encoded = content.encode("utf-8")
    if len(encoded) > _MAX_DRAFT_BYTES:
        raise DomainRefused(f"Draft content exceeds {_MAX_DRAFT_BYTES}-byte limit")
    drafts_dir = _ensure_private_dir(desk_root / ".desk" / "drafts")
    _write_private_file(drafts_dir / clean, content)
    digest = sha256(encoded).hexdigest()
    return {"draft_name": clean, "bytes": len(encoded), "sha256": digest}


def list_desk_drafts(desk_root: Path) -> list[str]:
    drafts_dir = _ensure_private_dir(desk_root / ".desk" / "drafts")
    out: list[str] = []
    for item in sorted(drafts_dir.iterdir()):
        if item.name.startswith("."):
            continue
        info = os.lstat(item)
        if stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            out.append(item.name)
    return out


@dataclass(frozen=True)
class LocalDeskHandle:
    """Sandboxed DeskHandle exposing read-only AGENTS.md, skills/, and run scratch."""

    desk_root: Path
    scratch_dir: Path

    @classmethod
    def open_for_run(cls, desk_root: Path, run_id: str) -> LocalDeskHandle:
        clean_run = validate_safe_name(run_id, "run_id")
        root = _ensure_private_dir(desk_root)
        _ensure_private_dir(root / "skills")
        scratch_base = _ensure_private_dir(root / ".desk" / "scratch")
        scratch = _ensure_private_dir(scratch_base / clean_run)
        return cls(desk_root=root, scratch_dir=scratch)

    def read_skill(self, skill_name: str) -> str:
        slug = validate_safe_name(skill_name, "skill_name")
        skill_file = self.desk_root / "skills" / slug / "SKILL.md"
        return _read_private_file(skill_file)

    def list_skills(self) -> tuple[str, ...]:
        skills_dir = self.desk_root / "skills"
        if not skills_dir.is_dir():
            return ()
        return tuple(
            sorted(
                p.name
                for p in skills_dir.iterdir()
                if p.is_dir() and not p.is_symlink() and (p / "SKILL.md").is_file()
            )
        )

    def materialize_prefix(self) -> tuple[str, str]:
        agents_path = self.desk_root / "AGENTS.md"
        prefix = (
            _read_private_file(agents_path)
            if agents_path.exists()
            else "# Sourdough Employee\n"
        )
        digest = sha256(prefix.encode("utf-8")).hexdigest()
        return prefix, digest

    def cleanup_scratch(self) -> None:
        if self.scratch_dir.exists() and not self.scratch_dir.is_symlink():
            shutil.rmtree(self.scratch_dir, ignore_errors=True)


__all__ = [
    "LocalDeskHandle",
    "list_desk_drafts",
    "load_core_default_skills",
    "project_desk_files",
    "read_desk_draft",
    "render_agents_markdown",
    "validate_safe_name",
    "write_desk_draft",
]
