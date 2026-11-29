"""Own private draft custody physically isolated under each Agent's Desk directory."""

import json
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection

from ..storage.db import scoped_reader
from .paths import (
    EMPTY_DESK_DIGEST as EMPTY_DESK_DIGEST,
    LEGACY_DESK_LIMITS as LEGACY_DESK_LIMITS,
    PRODUCTION_DESK_LIMITS as PRODUCTION_DESK_LIMITS,
    DeskLimits as DeskLimits,
    Draft as Draft,
    _AGENT_ID as _AGENT_ID,
    _HOST_MANAGED_ROOTS as _HOST_MANAGED_ROOTS,
    _MAX_CONTENT_BYTES as _MAX_CONTENT_BYTES,
    _MAX_DRAFTS as _MAX_DRAFTS,
    _NAME as _NAME,
    _O_NOFOLLOW as _O_NOFOLLOW,
    _RUN_ID as _RUN_ID,
    _active_scratch_run_ids as _active_scratch_run_ids,
    _check_no_symlinks as _check_no_symlinks,
    _dir_bytes as _dir_bytes,
    _dir_usage as _dir_usage,
    _drafts_directory as _drafts_directory,
    _ensure_private_dir as _ensure_private_dir,
    _fsync_dir as _fsync_dir,
    _read_draft_file as _read_draft_file,
    _remove_path_no_symlinks as _remove_path_no_symlinks,
    _safe_unlink_tree_no_follow as _safe_unlink_tree_no_follow,
    _validate_agent_id as _validate_agent_id,
    _write_file_atomic as _write_file_atomic,
    allocate_run_scratch as allocate_run_scratch,
    assert_writable_desk_relative_path as assert_writable_desk_relative_path,
    check_no_symlinks as check_no_symlinks,
    cleanup_run_scratch as cleanup_run_scratch,
    compute_agent_desk_digest as compute_agent_desk_digest,
    desk_directory as desk_directory,
    desks_root as desks_root,
    draft_at_revision as draft_at_revision,
    drafts_directory as drafts_directory,
    ensure_private_desk as ensure_private_desk,
    logs_directory as logs_directory,
    scratch_directory as scratch_directory,
    write_desk_harness_files as write_desk_harness_files,
)
from ..work.claims import DutyRefused, ExecutionClaim, employment_cutoff, resolve_run
from ..storage.company_identity import read_company_identity as _identity
from ..storage.db import open_reader, read_tx
from ..storage.lease import WriterLease


def require_desk(database: Connection, claim: ExecutionClaim, purpose: str) -> str:
    authority = resolve_run(database, claim)
    authority.require_current(purpose)
    if authority.duty_state != "running":
        raise DutyRefused("Scoped workflow requires the current running duty")
    row = database.execute(
        "SELECT manifest_revision FROM private_desk WHERE agent_id=?",
        (claim.founder_id,),
    ).fetchone()
    if not row:
        raise DutyRefused("The current Agent has no private Desk")
    return row[0]


def resolve_desk(
    writer: WriterLease,
    claim: ExecutionClaim,
    purpose: str,
    *,
    include_drafts: bool = False,
    limits: DeskLimits = LEGACY_DESK_LIMITS,
) -> tuple[str, tuple[Draft, ...]]:
    writer.verify_for(writer.store, claim.company_id)
    with scoped_reader(writer.store) as database:
        revision = require_desk(database, claim, purpose)
    drafts: tuple[Draft, ...] = ()
    if include_drafts:
        root = writer.store.resolve(strict=False).parent
        drafts_dir = _drafts_directory(writer.store, claim.founder_id)
        if _check_no_symlinks(drafts_dir, root):
            loaded: list[Draft] = []
            for entry in sorted(drafts_dir.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".") or entry.suffix != ".json":
                    continue
                draft = _read_draft_file(entry, limits=limits)
                if draft is not None:
                    loaded.append(draft)
                if len(loaded) > limits.max_drafts:
                    raise DutyRefused(
                        "Private Desk snapshot exceeds its admitted bounds"
                    )
            drafts = tuple(sorted(loaded, key=lambda item: item.name))
    return revision, drafts


def save_draft(
    writer: WriterLease,
    claim: ExecutionClaim,
    purpose: str,
    *,
    name: str,
    content: str,
    expected_revision: str | None,
    limits: DeskLimits = LEGACY_DESK_LIMITS,
) -> Draft:
    """Persist an authorized private draft on disk outside company.sqlite."""
    if (
        not isinstance(name, str)
        or not _NAME.fullmatch(name)
        or not isinstance(content, str)
        or not 0 < len(content.encode("utf-8")) <= limits.max_content_bytes
    ):
        raise DutyRefused("Invalid private draft name or content")
    assert_writable_desk_relative_path(name)
    writer.verify_for(writer.store, claim.company_id)
    with scoped_reader(writer.store) as database:
        desk = require_desk(database, claim, purpose)
    root = writer.store.resolve(strict=False).parent
    drafts_dir = _drafts_directory(writer.store, claim.founder_id)
    _ensure_private_dir(drafts_dir, root)
    revision = sha256(
        json.dumps(
            (desk, name, expected_revision, content), separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    draft = Draft(name, revision, content)
    draft_path = drafts_dir / f"{name}.json"
    previous = (
        _read_draft_file(draft_path, limits=limits)
        if os.path.lexists(draft_path)
        else None
    )
    if (
        previous is not None
        and previous.content == content
        and expected_revision in (None, previous.revision)
    ):
        return previous
    if (previous.revision if previous is not None else None) != expected_revision:
        raise DutyRefused("Private draft revision changed")
    existing_count = sum(
        1
        for entry in drafts_dir.iterdir()
        if not entry.name.startswith(".") and entry.suffix == ".json"
    )
    if previous is None and existing_count >= limits.max_drafts:
        raise DutyRefused("Private Desk draft capacity is exhausted")
    encoded = json.dumps(
        {"name": name, "revision": revision, "content": content},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    existing_total = sum(
        os.lstat(entry).st_size
        for entry in drafts_dir.iterdir()
        if not entry.name.startswith(".")
        and entry.suffix == ".json"
        and entry.name != f"{name}.json"
        and stat.S_ISREG(os.lstat(entry).st_mode)
    )
    if existing_total + len(encoded) > limits.max_total_bytes:
        raise DutyRefused("Private Desk total draft capacity is exhausted")
    _write_file_atomic(drafts_dir, f"{name}.json", encoded)
    _write_file_atomic(drafts_dir, f"{name}.md", content.encode("utf-8"))
    writer.verify()
    return draft


def delete_draft(
    writer: WriterLease,
    claim: ExecutionClaim,
    purpose: str,
    *,
    name: str,
    expected_revision: str | None = None,
    limits: DeskLimits = PRODUCTION_DESK_LIMITS,
) -> str:
    """Remove an authorized private draft from disk and return the updated Desk digest."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise DutyRefused("Invalid private draft name")
    assert_writable_desk_relative_path(name)
    writer.verify_for(writer.store, claim.company_id)
    with scoped_reader(writer.store) as database:
        require_desk(database, claim, purpose)
    root = writer.store.resolve(strict=False).parent
    drafts_dir = _drafts_directory(writer.store, claim.founder_id)
    if not _check_no_symlinks(drafts_dir, root):
        raise DutyRefused("Private draft does not exist")
    draft_path = drafts_dir / f"{name}.json"
    if not _check_no_symlinks(draft_path, root):
        raise DutyRefused("Private draft does not exist")
    existing = _read_draft_file(draft_path, limits=limits)
    if existing is None:
        raise DutyRefused("Private draft does not exist")
    if expected_revision is not None and existing.revision != expected_revision:
        raise DutyRefused("Private draft revision changed")
    draft_path.unlink()
    md_path = drafts_dir / f"{name}.md"
    if _check_no_symlinks(md_path, root):
        st = os.lstat(md_path)
        if not stat.S_ISREG(st.st_mode):
            raise DutyRefused("Private Desk draft mirror must be a regular file")
        md_path.unlink()
    _fsync_dir(drafts_dir)
    writer.verify()
    return compute_agent_desk_digest(writer.store, claim.founder_id)


def clone_desk_snapshot(
    source_store: Path,
    company_id: str,
    agent_ids: Sequence[str],
    target_store: Path,
    *,
    expected_revisions: Mapping[str, str] | None = None,
    limits: DeskLimits = PRODUCTION_DESK_LIMITS,
    include_harness_projections: bool = True,
    on_post_clone: Callable[[Path, str, str, Path], None] | None = None,
) -> dict[str, str]:
    """Clone only authorized active Agents' .desk/drafts/ into an isolated target store."""
    unique_agents = tuple(dict.fromkeys(agent_ids))
    for aid in unique_agents:
        _validate_agent_id(aid)

    source_root = source_store.resolve(strict=False).parent
    target_root = target_store.resolve(strict=False).parent
    cloned: dict[str, str] = {}

    with closing(open_reader(source_store)) as db, read_tx(db):
        if _identity(db) != company_id:
            raise DutyRefused("Company identity mismatch during Desk snapshot clone")
        for aid in unique_agents:
            agent_row = db.execute(
                "SELECT 1 FROM agent WHERE id = ? AND company_id = ?",
                (aid, company_id),
            ).fetchone()
            if agent_row is None:
                continue
            if employment_cutoff(db, aid) is not None:
                continue
            grant_row = db.execute(
                """SELECT scope FROM standing_grant
                   WHERE agent_id = ? AND trim(scope) != '' AND lower(trim(scope)) != 'revoked'""",
                (aid,),
            ).fetchone()
            if grant_row is None:
                continue
            desk_row = db.execute(
                "SELECT manifest_revision FROM private_desk WHERE agent_id = ?",
                (aid,),
            ).fetchone()
            if desk_row is None:
                continue
            manifest_rev = str(desk_row[0])
            src_digest = compute_agent_desk_digest(source_store, aid)
            if expected_revisions is not None and aid in expected_revisions:
                expected = expected_revisions[aid]
                if expected != manifest_rev and expected != src_digest:
                    raise DutyRefused(
                        f"Private Desk revision mismatch for Agent '{aid}'"
                    )

            target_desk = desk_directory(target_store, aid)
            target_drafts = target_desk / ".desk" / "drafts"
            target_scratch = target_desk / ".desk" / "scratch"
            target_logs = target_desk / ".desk" / "logs"
            _ensure_private_dir(target_drafts, target_root)
            _ensure_private_dir(target_scratch, target_root)
            _ensure_private_dir(target_logs, target_root)

            src_drafts = _drafts_directory(source_store, aid)
            if _check_no_symlinks(src_drafts, source_root):
                draft_count = 0
                total_bytes = 0
                for entry in sorted(src_drafts.iterdir(), key=lambda p: p.name):
                    if entry.name.startswith(".") or entry.suffix != ".json":
                        continue
                    draft = _read_draft_file(entry, limits=limits)
                    if draft is None:
                        continue
                    draft_count += 1
                    if draft_count > limits.max_drafts:
                        raise DutyRefused(
                            "Private Desk snapshot exceeds its admitted bounds"
                        )
                    fd = os.open(entry, os.O_RDONLY | _O_NOFOLLOW)
                    try:
                        fst = os.fstat(fd)
                        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                            raise DutyRefused(
                                "Private Desk draft failed regular-file validation"
                            )
                        data = os.read(fd, limits.max_content_bytes * 8 + 4096)
                    finally:
                        os.close(fd)
                    total_bytes += len(data)
                    if total_bytes > limits.max_total_bytes:
                        raise DutyRefused(
                            "Private Desk total draft capacity is exhausted"
                        )
                    _write_file_atomic(target_drafts, entry.name, data)
                    _write_file_atomic(
                        target_drafts,
                        f"{draft.name}.md",
                        draft.content.encode("utf-8"),
                    )

            dst_digest = compute_agent_desk_digest(target_store, aid)
            if dst_digest != src_digest:
                raise DutyRefused(f"Cloned Desk digest mismatch for Agent '{aid}'")
            if include_harness_projections:
                if on_post_clone is not None:
                    on_post_clone(source_store, company_id, aid, target_store)
                else:
                    _clone_existing_harness_files(
                        desk_directory(source_store, aid),
                        source_root,
                        target_desk,
                        target_root,
                        limits=limits,
                    )
            cloned[aid] = dst_digest
    return cloned


def _clone_existing_harness_files(
    source_desk: Path,
    source_root: Path,
    target_desk: Path,
    target_root: Path,
    *,
    limits: DeskLimits,
) -> None:
    """Copy already-projected AGENTS.md and complete skills/ tree without importing L3 learning."""
    max_file_bytes = max(limits.max_content_bytes * 8, 65_536)
    max_total_bytes = max(limits.max_total_bytes, 4_194_304)
    max_files = max(limits.max_scratch_entries, 512)
    max_depth = 8
    total_bytes = 0
    total_files = 0

    def _read_regular_file(path: Path) -> bytes:
        nonlocal total_bytes, total_files
        total_files += 1
        if total_files > max_files:
            raise DutyRefused("Private Desk harness snapshot exceeds file count bounds")
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                raise DutyRefused(
                    "Private Desk harness file failed regular-file validation"
                )
            data = os.read(fd, max_file_bytes + 1)
            if len(data) > max_file_bytes:
                raise DutyRefused("Private Desk harness file exceeds bounds")
            total_bytes += len(data)
            if total_bytes > max_total_bytes:
                raise DutyRefused("Private Desk harness snapshot exceeds byte bounds")
            return data
        finally:
            os.close(fd)

    def _copy_tree(src_dir: Path, dst_dir: Path, depth: int) -> None:
        if depth > max_depth:
            raise DutyRefused("Private Desk harness directory depth exceeds bounds")
        _ensure_private_dir(dst_dir, target_root)
        for entry in sorted(src_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            if not _check_no_symlinks(entry, source_root):
                raise DutyRefused("Symlinks are forbidden inside private Desk storage")
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                raise DutyRefused("Symlinks are forbidden inside private Desk storage")
            if stat.S_ISDIR(st.st_mode):
                _copy_tree(entry, dst_dir / entry.name, depth + 1)
            elif stat.S_ISREG(st.st_mode):
                _write_file_atomic(dst_dir, entry.name, _read_regular_file(entry))
            else:
                raise DutyRefused(
                    "Private Desk harness entry failed regular-file validation"
                )

    agents_src = source_desk / "AGENTS.md"
    if os.path.lexists(agents_src):
        if not _check_no_symlinks(agents_src, source_root):
            raise DutyRefused("Symlinks are forbidden inside private Desk storage")
        _ensure_private_dir(target_desk, target_root)
        _write_file_atomic(target_desk, "AGENTS.md", _read_regular_file(agents_src))

    skills_src = source_desk / "skills"
    if os.path.lexists(skills_src):
        if not _check_no_symlinks(skills_src, source_root):
            raise DutyRefused("Symlinks are forbidden inside private Desk storage")
        st_skills = os.lstat(skills_src)
        if stat.S_ISDIR(st_skills.st_mode):
            _copy_tree(skills_src, target_desk / "skills", depth=0)
