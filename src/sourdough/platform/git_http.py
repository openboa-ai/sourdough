"""Worker Plane authenticated Git Smart-HTTP engine (`upload-pack` & staged `receive-pack`)."""

from __future__ import annotations

import base64
import pathlib
import shutil
import tempfile
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    InvariantError,
    UnauthorizedError,
    ValidationError,
)
from sourdough.platform.git_cli import (
    _run_git_stdout_bytes,
    _validate_ref,
    _validate_sha,
    resolve_git_dir,
    run_git,
)
from sourdough.platform.git_push_guard import (
    _SHA_RE,
    MAX_GIT_HTTP_BODY_BYTES,
    MAX_PUSH_BLOB_BYTES,
    MAX_PUSH_CHANGED_FILES,
    GitDiffEntry,
    assert_safe_intra_repo_symlink,
    run_git_rpc,
    validate_commit_tree_symlinks,
    validate_pushed_tree_boundaries,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

__all__ = (
    "MAX_GIT_HTTP_BODY_BYTES",
    "MAX_PUSH_BLOB_BYTES",
    "MAX_PUSH_CHANGED_FILES",
    "ZERO_SHA",
    "GitDiffEntry",
    "GitService",
    "StagedGitPush",
    "assert_safe_intra_repo_symlink",
    "build_receive_pack_response",
    "build_worker_git_env",
    "decompress_git_body",
    "extract_git_auth_token",
    "parse_receive_pack_commands",
    "pkt_line",
    "run_pack_service",
    "stage_receive_pack_push",
    "validate_commit_tree_symlinks",
    "validate_pushed_tree_boundaries",
)

GitService = Literal["git-upload-pack", "git-receive-pack"]
ZERO_SHA: Final[str] = "0" * 40
_UPLOAD_FLAGS: Final[tuple[str, ...]] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "uploadpack.allowAnySHA1InWant=false",
    "-c",
    "uploadpack.allowTipSHA1InWant=false",
    "-c",
    "uploadpack.allowReachableSHA1InWant=false",
    "-c",
    "transfer.hideRefs=refs/changesets/",
    "-c",
    "transfer.hideRefs=refs/wip/",
)
_RECEIVE_FLAGS: Final[tuple[str, ...]] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "transfer.fsckObjects=true",
    "-c",
    "receive.fsckObjects=true",
    "-c",
    "transfer.unpackLimit=1",
    "-c",
    "receive.denyNonFastForwards=false",
)


@dataclass(frozen=True, slots=True)
class StagedGitPush:
    """Isolated bare staging repo + parsed command metadata for an incoming `git push`."""

    stage_bare: pathlib.Path
    ref_name: str
    new_sha: str
    merge_base: str
    entries: tuple[GitDiffEntry, ...]
    commit_subject: str


def build_worker_git_env(worker_plane_url: str, mcp_token: str) -> tuple[tuple[str, str], ...]:
    """Build ephemeral per-run `GIT_CONFIG_*` env mapping `sourdough.local` to Worker Plane."""
    base = worker_plane_url.rstrip("/")
    return (
        ("GIT_TERMINAL_PROMPT", "0"),
        ("GIT_CONFIG_COUNT", "3"),
        ("GIT_CONFIG_KEY_0", f"url.{base}/git/.insteadOf"),
        ("GIT_CONFIG_VALUE_0", "http://sourdough.local/git/"),
        ("GIT_CONFIG_KEY_1", f"http.{base}/git/.extraHeader"),
        ("GIT_CONFIG_VALUE_1", f"Authorization: Bearer {mcp_token}"),
        ("GIT_CONFIG_KEY_2", "credential.helper"),
        ("GIT_CONFIG_VALUE_2", ""),
    )


def extract_git_auth_token(auth_header: str | None) -> str:
    """Extract ephemeral worker `mcp_token` from HTTP `Bearer` or `Basic` auth header."""
    if not auth_header:
        raise UnauthorizedError("missing_git_auth", "Authorization header required for Git access.")
    scheme, _, rest = auth_header.strip().partition(" ")
    low, val = scheme.lower(), rest.strip()
    if low == "bearer" and val:
        return val
    if low == "basic" and val:
        try:
            decoded = base64.b64decode(val, validate=True).decode("utf-8", errors="strict")
        except (ValueError, UnicodeDecodeError) as exc:
            raise UnauthorizedError("invalid_git_auth", "Invalid Basic auth encoding.") from exc
        _, sep, password = decoded.partition(":")
        if sep and password.strip():
            return password.strip()
    raise UnauthorizedError("invalid_git_auth", "Unsupported or empty Git Authorization header.")


def decompress_git_body(
    raw: bytes, content_encoding: str | None, *, max_bytes: int = MAX_GIT_HTTP_BODY_BYTES
) -> bytes:
    """Decode raw or gzip-compressed Git Smart-HTTP body with strict uncompressed size cap."""
    enc = (content_encoding or "").strip().lower()
    if not enc or enc == "identity":
        if len(raw) > max_bytes:
            raise ValidationError("git_payload_too_large", "Git HTTP payload exceeds size limit.")
        return raw
    if enc != "gzip":
        raise ValidationError("unsupported_encoding", f"Unsupported Content-Encoding: {enc!r}.")
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decomp.decompress(raw, max_bytes + 1)
        tail = decomp.flush(max_bytes - len(out) + 1) if len(out) <= max_bytes else b""
    except zlib.error as exc:
        raise ValidationError("invalid_gzip", f"Malformed gzip Git request: {exc}") from exc
    if decomp.unconsumed_tail or len(out) + len(tail) > max_bytes:
        raise ValidationError("git_payload_too_large", "Decompressed Git body too large.")
    if not decomp.eof or decomp.unused_data:
        raise ValidationError("invalid_gzip", "Truncated or trailing-data gzip Git request.")
    return out + tail


def pkt_line(payload: bytes) -> bytes:
    """Encode one Git pkt-line frame."""
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


def _iter_pkt_lines(body: bytes, *, max_lines: int | None = None) -> Iterator[bytes]:
    pos, count = 0, 0
    while pos + 4 <= len(body):
        try:
            plen = int(body[pos : pos + 4].decode("ascii"), 16)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValidationError("invalid_git_pkt", "Malformed Git pkt-line length.") from exc
        if plen == 0:
            break
        if plen < 4 or pos + plen > len(body):
            raise ValidationError("invalid_git_pkt", "Truncated Git pkt-line frame.")
        count += 1
        if max_lines is not None and count > max_lines:
            raise ValidationError("too_many_git_commands", "Too many Git pkt-line commands.")
        yield body[pos + 4 : pos + plen]
        pos += plen


def parse_receive_pack_commands(body: bytes) -> tuple[list[tuple[str, str, str]], frozenset[str]]:
    """Parse `(old_sha, new_sha, ref_name)` commands and capabilities from a `receive-pack` body."""
    commands: list[tuple[str, str, str]] = []
    caps: frozenset[str] = frozenset()
    for line in _iter_pkt_lines(body, max_lines=64):
        cmd_part = line
        if not commands and b"\x00" in line:
            cmd_part, cap_part = line.split(b"\x00", 1)
            caps = frozenset(cap_part.decode("utf-8", errors="replace").strip().split())
        try:
            parts = cmd_part.decode("utf-8", errors="strict").rstrip("\r\n").split(" ")
        except UnicodeDecodeError as exc:
            raise ValidationError("invalid_git_command", "Non-UTF8 Git push command.") from exc
        if len(parts) != 3 or not (_SHA_RE.fullmatch(parts[0]) and _SHA_RE.fullmatch(parts[1])):
            raise ValidationError("invalid_git_command", "Invalid Git receive-pack command.")
        _validate_ref(parts[2])
        commands.append((parts[0], parts[1], parts[2]))
    return commands, caps


def build_receive_pack_response(
    ref_statuses: Sequence[tuple[str, str | None]], *, sideband: bool, messages: Sequence[str] = ()
) -> bytes:
    """Format standard Git Smart-HTTP `report-status` (optionally sideband-64k framed)."""
    parts = [pkt_line(b"unpack ok\n")]
    for ref, err in ref_statuses:
        clean = " ".join(err.splitlines()).strip()[:200] if err else None
        parts.append(pkt_line(f"ng {ref} {clean}\n".encode() if clean else f"ok {ref}\n".encode()))
    status_blob = b"".join((*parts, b"0000"))
    if not sideband:
        return status_blob
    frames = [
        pkt_line(b"\x02" + (line + "\n").encode("utf-8", errors="replace")[:65000])
        for msg in messages
        for line in msg.splitlines()
    ]
    return b"".join((*frames, pkt_line(b"\x01" + status_blob), b"0000"))


def _strip_have_pkt_lines(raw_adv: bytes) -> bytes:
    kept: list[bytes] = []
    for line in _iter_pkt_lines(raw_adv):
        head, sep, tail = line.partition(b"\x00")
        if head.rstrip(b"\r\n").endswith(b" .have"):
            if sep and not kept:
                kept.append(pkt_line(f"{ZERO_SHA} capabilities^{{}}\x00".encode("ascii") + tail))
            continue
        kept.append(pkt_line(line))
    return b"".join((*kept, b"0000"))


def _redact_host_paths(text: str, *paths: pathlib.Path) -> str:
    cleaned = text
    for p in paths:
        for candidate in (str(p), str(p.resolve())):
            if candidate:
                cleaned = cleaned.replace(candidate, "<repo>")
    return cleaned.strip()


async def run_pack_service(
    repo_path: pathlib.Path,
    *,
    service: GitService,
    allow_ref: str | None = None,
    advertise: bool = False,
    body: bytes = b"",
) -> bytes:
    """Serve Smart-HTTP `/info/refs` advertisement or `POST /git-upload-pack`."""
    git_dir = await resolve_git_dir(repo_path)
    subcmd = "upload-pack" if service == "git-upload-pack" else "receive-pack"
    extra_hide = ["-c", f"transfer.hideRefs=!{_validate_ref(allow_ref)}"] if allow_ref else []
    args = [
        *_UPLOAD_FLAGS,
        *extra_hide,
        subcmd,
        "--stateless-rpc",
        *(["--advertise-refs"] if advertise else []),
        str(git_dir),
    ]
    rc, out_b, err = await run_git_rpc(args, stdin_bytes=body, safe_dirs=(repo_path, git_dir))
    if rc != 0:
        safe_err = _redact_host_paths(err, repo_path, git_dir)[:200]
        raise InvariantError("git_rpc_failed", f"{service} failed: {safe_err}")
    if not advertise:
        return out_b
    body_out = _strip_have_pkt_lines(out_b) if service == "git-receive-pack" else out_b
    return pkt_line(f"# service={service}\n".encode("ascii")) + b"0000" + body_out


def _parse_raw_z_diff_entries(raw: bytes) -> tuple[GitDiffEntry, ...]:
    t, out = raw.split(b"\x00"), []
    for hdr_b, path_b in zip(t[0::2], t[1::2], strict=False):
        parts = hdr_b.decode("utf-8", errors="replace").lstrip(":").split() if hdr_b else []
        if path_b and len(parts) >= 5:
            try:
                rel = path_b.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise ValidationError("invalid_git_path", "Non-UTF8 path in pushed tree.") from exc
            out.append((rel, parts[1], parts[3], parts[4]))
    return tuple(out)


async def _unpack_staged_push(
    stage_bare: pathlib.Path,
    git_dir: pathlib.Path,
    cmd: tuple[str, str, str],
    default_branch: str,
    pinned_main_sha: str,
    body: bytes,
) -> StagedGitPush:
    _, new_sha, ref_name = cmd
    default_ref, gd = f"refs/heads/{default_branch}", ("--git-dir", str(stage_bare))
    await run_git(("init", "--bare", f"--initial-branch={default_branch}", str(stage_bare)))
    await run_git(
        (
            *gd,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            str(git_dir),
            f"{default_ref}:{default_ref}",
        ),
        safe_dirs=(stage_bare, git_dir),
    )
    has_rc, _, _ = await run_git(
        (*gd, "cat-file", "-e", f"{pinned_main_sha}^{{commit}}"), check=False
    )
    if has_rc != 0:
        raise ConflictError("stale_branch_base", f"{default_branch} advanced; rebase first.")
    await run_git((*gd, "update-ref", default_ref, pinned_main_sha), safe_dirs=(stage_bare,))
    rc, rp_out, err = await run_git_rpc(
        (*_RECEIVE_FLAGS, "receive-pack", "--stateless-rpc", str(stage_bare)),
        stdin_bytes=body,
        safe_dirs=(stage_bare,),
    )
    if rc != 0:
        safe_err = _redact_host_paths(err, stage_bare, git_dir)[:200]
        raise ValidationError("git_receive_pack_rejected", f"Git pack/fsck: {safe_err}")
    if b"unpack ok\n" not in rp_out or f"ok {ref_name}\n".encode() not in rp_out:
        raise ValidationError("git_receive_pack_rejected", f"Ref update rejected for {ref_name!r}.")
    ref_rc, ref_out, _ = await run_git(
        (*gd, "rev-parse", "--verify", f"{ref_name}^{{commit}}"), check=False
    )
    if ref_rc != 0 or ref_out.strip() != new_sha:
        raise ValidationError(
            "git_commit_missing", f"Pushed ref {ref_name!r} did not resolve to {new_sha[:12]}."
        )
    mb_rc, mb_out, _ = await run_git((*gd, "merge-base", pinned_main_sha, new_sha), check=False)
    if mb_rc != 0 or not mb_out.strip():
        raise ValidationError("unrelated_history", f"Unrelated history with {default_branch}.")
    merge_base = _validate_sha(mb_out.strip())
    if merge_base != pinned_main_sha:
        raise ConflictError("non_fast_forward", f"Rebase onto origin/{default_branch}.")
    raw_diff = await _run_git_stdout_bytes(
        (*gd, "diff", "-z", "--raw", "--no-renames", merge_base, new_sha)
    )
    if raw_diff is None:
        raise InvariantError("git_push_diff_failed", "Failed to diff pushed commit.")
    _, subj_out, _ = await run_git((*gd, "show", "-s", "--format=%s", new_sha))
    return StagedGitPush(
        stage_bare=stage_bare,
        ref_name=ref_name,
        new_sha=new_sha,
        merge_base=merge_base,
        entries=_parse_raw_z_diff_entries(raw_diff),
        commit_subject=subj_out.strip()[:200],
    )


async def stage_receive_pack_push(
    repo_path: pathlib.Path,
    staging_root: pathlib.Path,
    *,
    default_branch: str,
    pinned_main_sha: str,
    body: bytes,
) -> StagedGitPush:
    """Unpack an incoming `git push` inside an isolated bare repo with `fsckObjects=true`."""
    commands, _ = parse_receive_pack_commands(body)
    if len(commands) != 1:
        raise ValidationError("single_ref_push_only", "Push one branch ref at a time.")
    old_sha, new_sha, ref_name = commands[0]
    if new_sha == ZERO_SHA:
        raise ForbiddenError("ref_delete_forbidden", f"Deleting remote ref {ref_name!r} is denied.")
    if not ref_name.startswith("refs/heads/"):
        raise ForbiddenError("invalid_push_ref", f"Only refs/heads/* pushes allowed: {ref_name!r}.")
    chk_rc, _, _ = await run_git(("check-ref-format", ref_name), check=False)
    if chk_rc != 0:
        raise ValidationError("invalid_push_ref", f"Invalid Git ref format: {ref_name!r}.")
    safe_branch = _validate_ref(default_branch)
    default_ref = f"refs/heads/{safe_branch}"
    if ref_name == default_ref and old_sha != pinned_main_sha:
        raise ConflictError("stale_branch_base", f"{safe_branch} advanced; rebase first.")
    if ref_name != default_ref and old_sha != ZERO_SHA:
        raise ConflictError("branch_push_new_ref_only", f"Push to {safe_branch} or a new branch.")
    git_dir = await resolve_git_dir(repo_path)
    staging_root.mkdir(parents=True, exist_ok=True)
    stage_bare = pathlib.Path(tempfile.mkdtemp(prefix="sd-push-", dir=str(staging_root)))
    try:
        return await _unpack_staged_push(
            stage_bare, git_dir, commands[0], safe_branch, pinned_main_sha, body
        )
    except BaseException:
        shutil.rmtree(stage_bare, ignore_errors=True)
        raise
