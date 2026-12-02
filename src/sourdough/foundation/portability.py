"""Read-only Desk portability classification and leak auditing (Tier 0 foundation).

Classifies every file inside an employee's private Desk into one of three portability tiers
for future team/agent export readiness without modifying the filesystem:

- ``PORTABLE``: ``AGENTS.md`` and projected ``skills/<slug>/SKILL.md``
- ``OPT_IN_CURATED``: ``MEMORY.md`` and curated ``memory/{topics,tasks,procedures}/*.md``
- ``NEVER_EXPORT``: daily episodic logs (``memory/YYYY-MM-DD.md``), ``.harness/**``, and any
  unclassified or scratch files (fail-closed default).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import zipfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ..errors import DomainRefused
from .fs_guard import normalize_relpath_parts, read_regular_bytes_nolock
from .scrubbing import scrub_secret_patterns

PortabilityTier = Literal["PORTABLE", "OPT_IN_CURATED", "NEVER_EXPORT"]

BUNDLE_SCHEMA_VERSION = 1
MAX_BUNDLE_FILES = 512
MAX_BUNDLE_SINGLE_FILE_BYTES = 1_048_576
MAX_BUNDLE_UNCOMPRESSED_BYTES = 16 * 1_048_576
MAX_BUNDLE_ARCHIVE_BYTES = 8 * 1_048_576
MAX_BUNDLE_AGENTS = 64
MAX_BUNDLE_ROLES = 64
MAX_BUNDLE_SKILLS = 64
MAX_BUNDLE_PROJECTED_BYTES = 16 * 1_048_576
_BUNDLE_MANIFEST_FILENAME = "manifest.json"
_BUNDLE_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_BUNDLE_CURATED_BUCKETS = frozenset({"topics", "procedures"})
_SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_CURATED_BUCKETS = frozenset({"topics", "tasks", "procedures"})
_SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_MD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.md$")
_DAILY_LOG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")

# Host absolute paths that would break portability across machines or disclose local topology.
_HOST_ABS_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s\"'(\[,:=]))"
    r"(?:"
    r"/(?:Users|home|Volumes|private/var|var/folders|tmp|opt/homebrew|root)/[^\s\"')\]}>]+"
    r"|[A-Za-z]:\\[^\s\"')\]}>]+"
    r"|/(?:[^\s\"'/]+/)*(?:desks|\.desk|\.harness)/[^\s\"')\]}>]+"
    r")"
)
_PRIVATE_DESK_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:"
    r"memory/\d{4}-\d{2}-\d{2}\.md"
    r"|\.harness/(?:(?:sessions|logs|scratch|versions|runtime)/[A-Za-z0-9][A-Za-z0-9._/-]*|[A-Za-z0-9][A-Za-z0-9._-]*\.json)"
    r")"
)

MAX_AUDIT_FILE_BYTES = 1_048_576


def classify_desk_relpath(relpath: str) -> PortabilityTier:
    """Classify a Desk-relative POSIX path into PORTABLE, OPT_IN_CURATED, or NEVER_EXPORT."""
    norm, parts = normalize_relpath_parts(relpath)
    if norm == "AGENTS.md":
        return "PORTABLE"
    if (
        len(parts) == 3
        and parts[0] == "skills"
        and _SKILL_SLUG_RE.fullmatch(parts[1]) is not None
        and parts[2] == "SKILL.md"
    ):
        return "PORTABLE"
    if norm == "MEMORY.md":
        return "OPT_IN_CURATED"
    if (
        len(parts) == 3
        and parts[0] == "memory"
        and parts[1] in _CURATED_BUCKETS
        and _SAFE_MD_NAME_RE.fullmatch(parts[2]) is not None
    ):
        return "OPT_IN_CURATED"
    if (
        len(parts) == 2
        and parts[0] == "memory"
        and _DAILY_LOG_RE.fullmatch(parts[1]) is not None
    ):
        return "NEVER_EXPORT"
    if parts[0] in (".harness", ".git", "workspace"):
        return "NEVER_EXPORT"
    return "NEVER_EXPORT"


def _collect_host_prefixes(
    desk_root: Path,
    store_dir: Path | None,
) -> list[str]:
    prefixes: list[str] = []
    for base in (desk_root, store_dir):
        if base is None:
            continue
        for variant in (str(base.resolve()), str(base.absolute())):
            clean = variant.rstrip("/")
            if clean and clean not in prefixes:
                prefixes.append(clean)
    prefixes.sort(key=len, reverse=True)
    return prefixes


def audit_desk_portability(
    desk_root: Path,
    *,
    store_dir: Path | None = None,
    scrub_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Read-only portability audit over an employee's Desk directory.

    Categorizes every entry into ``PORTABLE``, ``OPT_IN_CURATED``, or ``NEVER_EXPORT`` and
    inspects export-eligible files (``PORTABLE`` and ``OPT_IN_CURATED``) for symlinks/hardlinks,
    host absolute path leaks, private ``.harness``/daily-log references, and unredacted secrets.
    Never creates, modifies, or deletes any file on disk.
    """
    abs_root = desk_root.absolute()
    files: dict[PortabilityTier, list[str]] = {
        "PORTABLE": [],
        "OPT_IN_CURATED": [],
        "NEVER_EXPORT": [],
    }
    findings: list[dict[str, Any]] = []

    if not abs_root.exists():
        return {
            "desk_root": str(abs_root),
            "clean": True,
            "counts": {k: 0 for k in files},
            "files": files,
            "findings": findings,
        }

    root_info = os.lstat(abs_root)
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise DomainRefused(f"Desk root must be a non-symlink directory: {abs_root}")

    host_prefixes = _collect_host_prefixes(abs_root, store_dir)

    for dirpath, dirnames, filenames in os.walk(abs_root, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames.sort()
        filenames.sort()

        # Check symlinked subdirectories without traversing into them.
        kept_dirs: list[str] = []
        for dname in dirnames:
            sub = cur_dir / dname
            rel = sub.relative_to(abs_root).as_posix()
            if sub.is_symlink():
                tier = classify_desk_relpath(rel)
                if tier in ("PORTABLE", "OPT_IN_CURATED") or dname in (
                    "skills",
                    "memory",
                ):
                    findings.append(
                        {
                            "relpath": rel,
                            "tier": tier,
                            "code": "symlink_directory",
                            "detail": "Symlinked directory inside Desk cannot be exported safely",
                        }
                    )
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = cur_dir / fname
            rel = fpath.relative_to(abs_root).as_posix()
            try:
                tier = classify_desk_relpath(rel)
            except DomainRefused:
                tier = "NEVER_EXPORT"
            files[tier].append(rel)

            if tier == "NEVER_EXPORT":
                continue

            try:
                linfo = os.lstat(fpath)
            except OSError as exc:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "unreadable_file",
                        "detail": f"Cannot stat file: {type(exc).__name__}",
                    }
                )
                continue

            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "symlink_or_non_regular",
                        "detail": "Export-eligible Desk entry must be a regular non-symlink file",
                    }
                )
                continue

            if linfo.st_nlink > 1:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "hardlink_detected",
                        "detail": "Export-eligible Desk file must not be hard-linked",
                    }
                )
                continue

            try:
                raw_bytes, _st = read_regular_bytes_nolock(
                    fpath,
                    label=rel,
                    max_bytes=MAX_AUDIT_FILE_BYTES,
                )
                text = raw_bytes.decode("utf-8")
            except (DomainRefused, UnicodeDecodeError) as exc:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "unreadable_or_non_utf8",
                        "detail": f"Failed to read UTF-8 text: {type(exc).__name__}",
                    }
                )
                continue

            # 1. Host absolute path / local topology leak check.
            leaked_prefix = any(prefix in text for prefix in host_prefixes)
            if leaked_prefix or _HOST_ABS_PATH_RE.search(text):
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "host_path_leak",
                        "detail": "Contains host-specific absolute filesystem path",
                    }
                )

            # 2. Private daily-log / .harness reference leak check in exportable files.
            if _PRIVATE_DESK_REF_RE.search(text):
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "private_reference_leak",
                        "detail": "References NEVER_EXPORT daily memory log or .harness state",
                    }
                )

            # 3. Secret / credential leak check (never echo the raw secret into findings).
            scrubbed = scrub_secret_patterns(text)
            if scrub_fn is not None:
                scrubbed = scrub_fn(scrubbed)
            if scrubbed != text:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "secret_leak",
                        "detail": "Contains credential or secret pattern requiring redaction",
                    }
                )

    for bucket in files.values():
        bucket.sort()

    return {
        "desk_root": str(abs_root),
        "clean": len(findings) == 0,
        "counts": {tier: len(paths) for tier, paths in files.items()},
        "files": files,
        "findings": findings,
    }


def validate_bundle_member_path(
    relpath: str, *, allow_manifest: bool = False
) -> tuple[str, tuple[str, ...]]:
    """Validate an archive member path against the strict portable bundle layout allowlist."""
    if not isinstance(relpath, str) or not relpath:
        raise DomainRefused("Bundle member path must be a non-empty string")
    if "\\" in relpath or relpath.startswith("/") or relpath.endswith("/"):
        raise DomainRefused(f"Invalid bundle member path: {relpath!r}")
    norm, parts = normalize_relpath_parts(relpath)
    if norm != relpath:
        raise DomainRefused(f"Bundle member path must be canonical POSIX: {relpath!r}")
    if norm == _BUNDLE_MANIFEST_FILENAME:
        if not allow_manifest:
            raise DomainRefused("manifest.json is managed by the bundle writer")
        return norm, parts
    if norm == "charter.md":
        return norm, parts
    if (
        len(parts) == 3
        and parts[0] == "skills"
        and _SKILL_SLUG_RE.fullmatch(parts[1]) is not None
        and parts[2] == "SKILL.md"
    ):
        return norm, parts
    if (
        len(parts) == 3
        and parts[0] == "agents"
        and _SAFE_AGENT_ID_RE.fullmatch(parts[1]) is not None
        and parts[2] == "MEMORY.md"
    ):
        return norm, parts
    if (
        len(parts) == 5
        and parts[0] == "agents"
        and _SAFE_AGENT_ID_RE.fullmatch(parts[1]) is not None
        and parts[2] == "memory"
        and parts[3] in _BUNDLE_CURATED_BUCKETS
        and _SAFE_MD_NAME_RE.fullmatch(parts[4]) is not None
    ):
        return norm, parts
    raise DomainRefused(f"Disallowed portable bundle path: {relpath!r}")


def validate_portable_text(
    text: str,
    *,
    label: str,
    host_prefixes: Sequence[str] = (),
    scrub_fn: Callable[[str], str] | None = None,
) -> None:
    """Reject text containing host paths, NEVER_EXPORT desk references, or secret patterns."""
    if not isinstance(text, str):
        raise DomainRefused(f"Portable content {label!r} must be UTF-8 text")
    if "\x00" in text:
        raise DomainRefused(f"Portable content {label!r} contains NUL bytes")
    if any(
        prefix and prefix in text for prefix in host_prefixes
    ) or _HOST_ABS_PATH_RE.search(text):
        raise DomainRefused(
            f"Portable content {label!r} contains a host-specific filesystem path"
        )
    if _PRIVATE_DESK_REF_RE.search(text):
        raise DomainRefused(
            f"Portable content {label!r} references NEVER_EXPORT daily logs or .harness state"
        )
    scrubbed = scrub_secret_patterns(text)
    if scrub_fn is not None:
        scrubbed = scrub_fn(scrubbed)
    if scrubbed != text:
        raise DomainRefused(
            f"Portable content {label!r} contains a credential or secret pattern"
        )


def _validate_manifest_strings(
    value: Any,
    *,
    label: str,
    host_prefixes: Sequence[str] = (),
    scrub_fn: Callable[[str], str] | None = None,
) -> None:
    if isinstance(value, str):
        validate_portable_text(
            value, label=label, host_prefixes=host_prefixes, scrub_fn=scrub_fn
        )
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise DomainRefused(f"Manifest key in {label!r} must be a string")
            _validate_manifest_strings(
                v,
                label=f"{label}.{k}",
                host_prefixes=host_prefixes,
                scrub_fn=scrub_fn,
            )
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _validate_manifest_strings(
                item,
                label=f"{label}[{idx}]",
                host_prefixes=host_prefixes,
                scrub_fn=scrub_fn,
            )


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_file_bytes: int,
    remaining_total_bytes: int,
) -> bytes:
    limit = min(max_file_bytes, remaining_total_bytes)
    chunks: list[bytes] = []
    read_total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65_536)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > limit:
                raise DomainRefused(
                    f"Bundle member {info.filename!r} exceeds uncompressed size limit"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def write_portable_bundle_zip(
    output_path: Path,
    *,
    manifest: Mapping[str, Any],
    files: Mapping[str, bytes],
) -> dict[str, Any]:
    """Write a deterministic, integrity-checked portable bundle archive atomically (0o600)."""
    target = output_path.absolute()
    if target.is_symlink():
        raise DomainRefused(f"Refusing to write portable bundle to symlink: {target}")
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink() or not parent.is_dir():
        raise DomainRefused(f"Bundle output parent is not a safe directory: {parent}")

    if len(files) + 1 > MAX_BUNDLE_FILES:
        raise DomainRefused(f"Bundle exceeds maximum entry count ({MAX_BUNDLE_FILES})")

    ordered_paths = sorted(files.keys())
    file_entries: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for relpath in ordered_paths:
        validate_bundle_member_path(relpath, allow_manifest=False)
        raw = files[relpath]
        if not isinstance(raw, bytes | bytearray):
            raise DomainRefused(f"Bundle member {relpath!r} must be raw bytes")
        data = bytes(raw)
        if len(data) > MAX_BUNDLE_SINGLE_FILE_BYTES:
            raise DomainRefused(
                f"Bundle member {relpath!r} exceeds {MAX_BUNDLE_SINGLE_FILE_BYTES} bytes"
            )
        total_bytes += len(data)
        if total_bytes > MAX_BUNDLE_UNCOMPRESSED_BYTES:
            raise DomainRefused(
                f"Bundle exceeds {MAX_BUNDLE_UNCOMPRESSED_BYTES} uncompressed bytes"
            )
        file_entries[relpath] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }

    full_manifest = dict(manifest)
    full_manifest["bundle_schema_version"] = BUNDLE_SCHEMA_VERSION
    full_manifest["files"] = file_entries
    manifest_bytes = (
        json.dumps(full_manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    if len(manifest_bytes) > MAX_BUNDLE_SINGLE_FILE_BYTES:
        raise DomainRefused("Bundle manifest.json exceeds size limit")
    if total_bytes + len(manifest_bytes) > MAX_BUNDLE_UNCOMPRESSED_BYTES:
        raise DomainRefused(
            f"Bundle exceeds {MAX_BUNDLE_UNCOMPRESSED_BYTES} uncompressed bytes"
        )

    tmp_path = parent / f".{target.name}.{uuid4().hex[:10]}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fp:
            with zipfile.ZipFile(fp, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:

                def _write_entry(arcname: str, payload: bytes) -> None:
                    zi = zipfile.ZipInfo(
                        filename=arcname, date_time=_BUNDLE_FIXED_ZIP_TIME
                    )
                    zi.compress_type = zipfile.ZIP_DEFLATED
                    zi.create_system = 3  # UNIX
                    zi.external_attr = (stat.S_IFREG | 0o644) << 16
                    zf.writestr(zi, payload)

                _write_entry(_BUNDLE_MANIFEST_FILENAME, manifest_bytes)
                for relpath in ordered_paths:
                    _write_entry(relpath, bytes(files[relpath]))
            fp.flush()
            os.fsync(fp.fileno())
        archive_size = tmp_path.stat().st_size
        if archive_size > MAX_BUNDLE_ARCHIVE_BYTES:
            raise DomainRefused(
                f"Compressed portable bundle exceeds maximum archive size ({MAX_BUNDLE_ARCHIVE_BYTES} bytes)"
            )
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            if tmp_path.exists() and not tmp_path.is_symlink():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    bundle_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    return {
        "output_path": str(target),
        "bundle_sha256": bundle_sha,
        "file_count": len(ordered_paths),
        "uncompressed_bytes": total_bytes + len(manifest_bytes),
    }


def read_and_verify_portable_bundle_zip(
    bundle_path: Path,
    *,
    scrub_fn: Callable[[str], str] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Verify and decode an untrusted portable bundle archive (zip-slip, symlink, bomb, and SHA-256 safe)."""
    target = bundle_path.absolute()
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise DomainRefused(f"Portable bundle archive not found: {target}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise DomainRefused(
            f"Portable bundle archive must be a regular non-symlink file: {target}"
        )
    if st.st_size <= 0 or st.st_size > MAX_BUNDLE_ARCHIVE_BYTES:
        raise DomainRefused(
            f"Portable bundle archive size must be between 1 and {MAX_BUNDLE_ARCHIVE_BYTES} bytes"
        )

    try:
        zf_ctx = zipfile.ZipFile(target, mode="r")
    except zipfile.BadZipFile as exc:
        raise DomainRefused("Invalid or corrupted portable bundle ZIP archive") from exc

    raw_members: dict[str, bytes] = {}
    total_read = 0
    with zf_ctx as zf:
        infos = zf.infolist()
        if not infos:
            raise DomainRefused("Portable bundle archive is empty")
        if len(infos) > MAX_BUNDLE_FILES:
            raise DomainRefused(
                f"Portable bundle exceeds maximum entry count ({MAX_BUNDLE_FILES})"
            )
        for info in infos:
            if info.flag_bits & 0x1:
                raise DomainRefused("Encrypted portable bundle entries are not allowed")
            if info.is_dir():
                raise DomainRefused(
                    f"Directory entries are not allowed in portable bundle: {info.filename!r}"
                )
            unix_mode = info.external_attr >> 16
            if unix_mode != 0:
                if stat.S_ISLNK(unix_mode):
                    raise DomainRefused(
                        f"Symlink entry rejected in portable bundle: {info.filename!r}"
                    )
                fmt = stat.S_IFMT(unix_mode)
                if fmt != 0 and not stat.S_ISREG(unix_mode):
                    raise DomainRefused(
                        f"Non-regular entry rejected in portable bundle: {info.filename!r}"
                    )
            norm_path, _parts = validate_bundle_member_path(
                info.filename, allow_manifest=True
            )
            if norm_path in raw_members:
                raise DomainRefused(
                    f"Duplicate member path in portable bundle: {norm_path!r}"
                )
            remaining = MAX_BUNDLE_UNCOMPRESSED_BYTES - total_read
            if remaining <= 0:
                raise DomainRefused("Portable bundle exceeds uncompressed size limit")
            data = _read_zip_member_bounded(
                zf,
                info,
                max_file_bytes=MAX_BUNDLE_SINGLE_FILE_BYTES,
                remaining_total_bytes=remaining,
            )
            total_read += len(data)
            raw_members[norm_path] = data

    if _BUNDLE_MANIFEST_FILENAME not in raw_members:
        raise DomainRefused("Portable bundle is missing manifest.json")

    try:
        manifest_text = raw_members[_BUNDLE_MANIFEST_FILENAME].decode("utf-8")
        manifest = json.loads(manifest_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainRefused(
            "Portable bundle manifest.json is not valid UTF-8 JSON"
        ) from exc

    if not isinstance(manifest, dict):
        raise DomainRefused("Portable bundle manifest.json must be a JSON object")
    if manifest.get("bundle_schema_version") != BUNDLE_SCHEMA_VERSION:
        raise DomainRefused(
            f"Unsupported bundle_schema_version: {manifest.get('bundle_schema_version')!r}"
        )

    declared_files = manifest.get("files")
    if not isinstance(declared_files, dict):
        raise DomainRefused(
            "Portable bundle manifest.json is missing 'files' checksums"
        )

    actual_non_manifest = {
        k: v for k, v in raw_members.items() if k != _BUNDLE_MANIFEST_FILENAME
    }
    if set(declared_files.keys()) != set(actual_non_manifest.keys()):
        raise DomainRefused(
            "Portable bundle archive members do not match manifest.json 'files' declaration"
        )

    decoded_files: dict[str, str] = {}
    for relpath, raw_bytes in sorted(actual_non_manifest.items()):
        meta = declared_files.get(relpath)
        if not isinstance(meta, Mapping):
            raise DomainRefused(f"Invalid manifest entry for {relpath!r}")
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        expected_bytes = meta.get("bytes")
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if (
            expected_sha != actual_sha
            or type(expected_bytes) is not int
            or expected_bytes != len(raw_bytes)
        ):
            raise DomainRefused(
                f"SHA-256 checksum or byte length mismatch for bundle member {relpath!r}"
            )
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DomainRefused(
                f"Bundle member {relpath!r} is not valid UTF-8 text"
            ) from exc
        validate_portable_text(text, label=relpath, scrub_fn=scrub_fn)
        decoded_files[relpath] = text

    # Validate non-checksum manifest metadata against host-path, private-ref, and secret leaks.
    metadata_view = {k: v for k, v in manifest.items() if k != "files"}
    _validate_manifest_strings(metadata_view, label="manifest", scrub_fn=scrub_fn)

    return manifest, decoded_files


__all__ = [
    "BUNDLE_SCHEMA_VERSION",
    "MAX_AUDIT_FILE_BYTES",
    "MAX_BUNDLE_AGENTS",
    "MAX_BUNDLE_ARCHIVE_BYTES",
    "MAX_BUNDLE_FILES",
    "MAX_BUNDLE_PROJECTED_BYTES",
    "MAX_BUNDLE_ROLES",
    "MAX_BUNDLE_SINGLE_FILE_BYTES",
    "MAX_BUNDLE_SKILLS",
    "MAX_BUNDLE_UNCOMPRESSED_BYTES",
    "PortabilityTier",
    "audit_desk_portability",
    "classify_desk_relpath",
    "read_and_verify_portable_bundle_zip",
    "validate_bundle_member_path",
    "validate_portable_text",
    "write_portable_bundle_zip",
]
