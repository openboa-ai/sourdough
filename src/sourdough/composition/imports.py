"""L6 Company Bundle Import: safe bounded tar extraction and declarative/snapshot restore."""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import shutil
import tarfile
from typing import TYPE_CHECKING

from pydantic import ValidationError as PydanticValidationError

from sourdough.company.agents import create_agent
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    PayloadTooLargeError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ids import is_valid_id, new_id
from sourdough.foundation.ports import BlobStore, FileChange, GitProvider
from sourdough.foundation.types import (
    AgentPolicy,
    CompanyPolicy,
    ConnectorKind,
    Provenance,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle
from sourdough.platform.sovereignty import get_company, insert_company_bootstrap
from sourdough.security.crypto import generate_ed25519_keypair
from sourdough.security.gateway import create_connector, update_connector

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.api.context import MountedCompany
    from sourdough.foundation.config import RuntimeConfig

_TAR_READ_CHUNK_BYTES = 65_536
_MAX_IMPORT_TAR_MEMBERS = 10_000

type MountBuilder = Callable[[str, pathlib.Path], MountedCompany]


def _read_tar_member_bounded(
    fh: io.BufferedReader | object,
    *,
    remaining_budget: int,
) -> bytes:
    read_fn = getattr(fh, "read", None)
    if not callable(read_fn):
        return b""
    buf = bytearray()
    while True:
        chunk = read_fn(_TAR_READ_CHUNK_BYTES)
        if not isinstance(chunk, bytes) or not chunk:
            break
        if len(buf) + len(chunk) > remaining_budget:
            raise PayloadTooLargeError(
                "import_bundle_decompressed_too_large",
                "Decompressed import bundle exceeds maximum allowed size.",
            )
        buf.extend(chunk)
    return bytes(buf)


def _validate_tar_member_key(member: tarfile.TarInfo, out: Mapping[str, bytes]) -> str | None:
    if member.issym() or member.islnk() or member.isdev():
        raise ValidationError(
            "unsafe_bundle_member", "Import bundle contains forbidden symlink or device."
        )
    norm = pathlib.PurePosixPath(member.name)
    if norm.is_absolute() or ".." in norm.parts:
        raise ValidationError(
            "unsafe_bundle_path", f"Bundle path escapes archive root: {member.name}"
        )
    if not member.isfile():
        return None
    norm_key = norm.as_posix()
    if not norm_key or norm_key == ".":
        raise ValidationError("unsafe_bundle_path", f"Invalid bundle member path: {member.name}")
    if norm_key in out:
        raise ValidationError("duplicate_bundle_member", f"Duplicate archive entry: {norm_key}")
    return norm_key


def safe_extract_tar_members(
    bundle_bytes: bytes,
    *,
    max_total_bytes: int,
    max_members: int = _MAX_IMPORT_TAR_MEMBERS,
) -> dict[str, bytes]:
    """Safely extract bounded tar members, rejecting symlinks, traversal, and gzip bombs."""
    out: dict[str, bytes] = {}
    total_bytes = 0
    member_count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tar:
            while (member := tar.next()) is not None:
                member_count += 1
                if member_count > max_members:
                    raise PayloadTooLargeError(
                        "import_bundle_too_many_members",
                        f"Import bundle exceeds {max_members} archive entries.",
                    )
                norm_key = _validate_tar_member_key(member, out)
                if norm_key is None:
                    continue
                if member.size < 0 or member.size > max_total_bytes - total_bytes:
                    raise PayloadTooLargeError(
                        "import_bundle_decompressed_too_large",
                        "Decompressed import bundle exceeds maximum allowed size.",
                    )
                fh = tar.extractfile(member)
                if fh is not None:
                    data = _read_tar_member_bounded(
                        fh, remaining_budget=max_total_bytes - total_bytes
                    )
                    total_bytes += len(data)
                    out[norm_key] = data
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise ValidationError(
            "invalid_bundle_archive", f"Import bundle is not a valid gzip tar archive: {exc}"
        ) from exc
    return out


def _parse_exported_agent_policy(ag: Mapping[str, object]) -> AgentPolicy:
    """Parse and validate exported declarative agent policy without dropping restrictions."""
    try:
        raw_json = ag.get("policy_json")
        if isinstance(raw_json, str) and raw_json.strip():
            return AgentPolicy.model_validate_json(raw_json)
        if isinstance(raw_json, dict):
            return AgentPolicy.model_validate(raw_json)
        raw_pol = ag.get("policy")
        if isinstance(raw_pol, dict):
            return AgentPolicy.model_validate(raw_pol)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_agent_policy", f"Exported agent policy failed validation: {exc}"
        ) from exc
    return AgentPolicy()


def _parse_exported_connector_kind(raw: object) -> ConnectorKind:
    if raw == "mcp":
        return "mcp"
    if raw == "http":
        return "http"
    if raw == "git":
        return "git"
    if raw == "channel":
        return "channel"
    raise ValidationError("invalid_connector_kind", f"Unsupported connector kind: {raw!r}")


def _parse_exported_connector_config(item: Mapping[str, object]) -> dict[str, object]:
    raw_json = item.get("config_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValidationError(
                "invalid_connector_config", f"Connector config_json is malformed JSON: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationError("invalid_connector_config", "Connector config must be an object.")
        return dict(parsed)
    raw_cfg = item.get("config")
    return dict(raw_cfg) if isinstance(raw_cfg, dict) else {}


def _restore_declarative_connectors(
    tx: SqlWriteHandle,
    *,
    raw_connectors: object,
    clock: Clock,
) -> tuple[dict[str, str], int]:
    """Restore exported connectors (preserving disabled status) and return old->new ID map."""
    id_map: dict[str, str] = {}
    restored = 0
    if not isinstance(raw_connectors, list):
        return id_map, restored
    for item in raw_connectors:
        if not isinstance(item, dict) or not isinstance(item.get("slug"), str):
            continue
        created = create_connector(
            tx,
            slug=str(item["slug"]),
            kind=_parse_exported_connector_kind(item.get("kind")),
            config=_parse_exported_connector_config(item),
            clock=clock,
        )
        if str(item.get("status", "active")) == "disabled":
            update_connector(
                tx,
                connector_id=created.connector_id,
                expected_version=created.version,
                status="disabled",
                clock=clock,
            )
        old_id = item.get("connector_id")
        if isinstance(old_id, str) and old_id:
            id_map[old_id] = created.connector_id
        restored += 1
    return id_map, restored


def _remap_agent_policy_connectors(
    ag_policy: AgentPolicy,
    connector_id_map: Mapping[str, str],
) -> AgentPolicy:
    updates: dict[str, object] = {}
    if ag_policy.allowed_connectors is not None:
        updates["allowed_connectors"] = tuple(
            connector_id_map.get(c, c) for c in ag_policy.allowed_connectors
        )
    if ag_policy.connector_rate_limits:
        updates["connector_rate_limits"] = {
            connector_id_map.get(k, k): v for k, v in ag_policy.connector_rate_limits.items()
        }
    return ag_policy.model_copy(update=updates) if updates else ag_policy


def _restore_declarative_agents(
    tx: SqlWriteHandle,
    *,
    raw_agents: object,
    connector_id_map: Mapping[str, str],
    clock: Clock,
    actor_id: str,
    device_id: str,
    trace_id: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Restore exported active agents with remapped connector IDs, returning ID & slug maps."""
    id_map: dict[str, str] = {}
    slug_map: dict[str, str] = {}
    if not isinstance(raw_agents, list):
        return id_map, slug_map
    for ag in raw_agents:
        if not isinstance(ag, dict) or str(ag.get("status", "active")) != "active":
            continue
        ag_policy = _remap_agent_policy_connectors(
            _parse_exported_agent_policy(ag), connector_id_map
        )
        sbx_img_raw = ag.get("sandbox_image")
        sbx_img = str(sbx_img_raw) if isinstance(sbx_img_raw, str) and sbx_img_raw.strip() else None
        created, _ = create_agent(
            tx,
            slug=str(ag["slug"]),
            name=str(ag["name"]),
            role_summary=str(ag.get("role_summary") or ""),
            model_preference=str(ag.get("model_preference") or "gpt-6-luna"),
            sandbox_image=sbx_img,
            policy=ag_policy,
            clock=clock,
            actor_id=actor_id,
            device_id=device_id,
            trace_id=trace_id,
        )
        old_aid = ag.get("agent_id")
        if isinstance(old_aid, str) and old_aid:
            id_map[old_aid] = created.agent_id
        slug_map[created.slug] = created.agent_id
    return id_map, slug_map


def _resolve_imported_default_agent_id(
    *,
    old_default_id: str | None,
    default_agent_slug: object,
    agent_id_map: Mapping[str, str],
    agent_slug_map: Mapping[str, str],
) -> str | None:
    if old_default_id is not None and old_default_id in agent_id_map:
        return agent_id_map[old_default_id]
    if isinstance(default_agent_slug, str) and default_agent_slug in agent_slug_map:
        return agent_slug_map[default_agent_slug]
    return None


def _parse_blob_provenance(raw: str) -> Provenance:
    if raw == "trusted_charter":
        return "trusted_charter"
    if raw == "human_judgment":
        return "human_judgment"
    if raw == "untrusted_external":
        return "untrusted_external"
    return "internal_workspace"


def _restore_durable_blobs(
    *,
    company_id: str,
    artifacts_meta: object,
    members: Mapping[str, bytes],
    blobs: BlobStore,
    config: RuntimeConfig,
    clock: Clock,
) -> int:
    if not isinstance(artifacts_meta, list):
        return 0
    restored = 0
    for item in artifacts_meta:
        if not isinstance(item, dict):
            continue
        blob_id = str(item.get("blob_id") or "")
        expected_sha = str(item.get("sha256") or "")
        expected_size = item.get("size_bytes")
        content_type = str(item.get("content_type") or "application/octet-stream")
        created_at = str(item.get("created_at") or format_utc(clock.now_utc()))
        provenance = _parse_blob_provenance(str(item.get("provenance") or "internal_workspace"))
        if not blob_id or "/" in blob_id or "\\" in blob_id or ".." in blob_id:
            raise ValidationError("invalid_bundle_blob_id", f"Invalid blob_id: {blob_id!r}")
        bdata = members.get(f"blobs/{blob_id}")
        if bdata is None:
            raise ValidationError(
                "missing_bundle_blob",
                f"Bundle manifest declares blob '{blob_id}' but payload is missing.",
            )
        if (
            isinstance(expected_size, bool)
            or (
                isinstance(expected_size, int)
                and (expected_size < 0 or len(bdata) != expected_size)
            )
            or sha256_hex(bdata) != expected_sha
        ):
            raise ValidationError(
                "corrupt_bundle_blob",
                f"Durable blob '{blob_id}' failed checksum verification during import.",
            )
        blobs.put(
            company_id,
            bdata,
            tier="artifacts",
            content_type=content_type,
            provenance=provenance,
            blob_id=blob_id,
            created_at=created_at,
            max_blob_bytes=config.max_blob_bytes,
            max_company_blob_bytes=config.max_company_blob_bytes,
        )
        restored += 1
    return restored


def _assert_snapshot_caller_is_owner(
    owner_check: dict[str, str | int | float | bytes | None] | None,
) -> None:
    if owner_check is None or (
        str(owner_check["role"]) != "owner" or str(owner_check["status"]) != "active"
    ):
        raise AuthorizationError(
            "snapshot_owner_required",
            "Caller key must already be an active owner in the imported snapshot.",
        )


def _reset_snapshot_state_in_tx(
    tx: SqlWriteHandle,
    *,
    mounted: MountedCompany,
    caller_fp: str,
    now_iso: str,
) -> str:
    old_comp = get_company(tx)
    owner_check = tx.fetchone(
        "SELECT m.role, m.status FROM member_devices d "
        "JOIN members m ON m.member_id = d.member_id "
        "WHERE d.key_fingerprint_sha256 = ? AND d.revoked_at IS NULL;",
        (caller_fp,),
    )
    _assert_snapshot_caller_is_owner(owner_check)
    old_pub = old_comp.node_public_key_ed25519
    tx.execute(
        "UPDATE company SET paused = 1, node_public_key_ed25519 = ?, "
        "version = version + 1, updated_at = ? WHERE singleton = 1;",
        (mounted.node_public_key_ed25519, now_iso),
    )
    tx.execute(
        "UPDATE secrets SET status = 'awaiting_rebind', store_ref = NULL, "
        "superseded_refs_json = '[]', version = version + 1, updated_at = ? "
        "WHERE status = 'active';",
        (now_iso,),
    )
    tx.execute(
        "UPDATE secrets SET status = 'revoked', revoked_at = ?, store_ref = NULL, "
        "superseded_refs_json = '[]', version = version + 1, updated_at = ? "
        "WHERE status = 'pending';",
        (now_iso, now_iso),
    )
    tx.execute(
        "UPDATE sessions SET "
        "status = CASE WHEN status = 'running' THEN 'queued' ELSE status END, "
        "lease_epoch = CASE WHEN status = 'running' THEN lease_epoch + 1 ELSE lease_epoch END, "
        "sandbox_id = NULL, sandbox_created_at = NULL, "
        "lease_holder = NULL, lease_expires_at = NULL, updated_at = ?;",
        (now_iso,),
    )
    tx.execute(
        "UPDATE proposals SET fulfillment_lease_holder = NULL, "
        "fulfillment_lease_expires_at = NULL, "
        "fulfillment_lease_epoch = CASE WHEN fulfillment_status = 'pending' "
        "THEN fulfillment_lease_epoch + 1 ELSE fulfillment_lease_epoch END;",
    )
    tx.execute(
        "DELETE FROM idempotency_keys WHERE scope_kind IN ('auth_nonce', 'step_up_challenge');",
    )
    return old_pub


def _import_snapshot(
    *,
    manifest: dict[str, object],
    artifacts_meta: object,
    git_archive: bytes,
    state_db_bytes: bytes | None,
    members: Mapping[str, bytes],
    caller_public_key_ed25519: str,
    data_dir: pathlib.Path,
    config: RuntimeConfig,
    clock: Clock,
    git: GitProvider,
    blobs: BlobStore,
    mounted_map: dict[str, MountedCompany],
    build_mounted: MountBuilder,
) -> dict[str, object]:
    if state_db_bytes is None:
        raise ValidationError("missing_snapshot_db", "Snapshot bundle is missing state.db.")
    comp_meta = manifest.get("company")
    if not isinstance(comp_meta, dict) or not isinstance(comp_meta.get("company_id"), str):
        raise ValidationError("invalid_manifest", "Snapshot manifest missing company_id.")
    company_id = str(comp_meta["company_id"])
    if not is_valid_id(company_id, "company"):
        raise ValidationError(
            "invalid_company_id",
            f"Snapshot manifest contains non-canonical company_id: {company_id!r}",
        )
    companies_root = (data_dir / "companies").resolve()
    companies_root.mkdir(parents=True, exist_ok=True)
    company_dir = (companies_root / company_id).resolve()
    if company_dir.parent != companies_root:
        raise ValidationError(
            "invalid_company_id",
            f"Snapshot company_id escapes companies root: {company_id!r}",
        )
    if company_id in mounted_map or company_dir.exists():
        raise ConflictError("company_exists", f"Company '{company_id}' already exists.")
    created_dir = False
    mounted: MountedCompany | None = None
    try:
        company_dir.mkdir(parents=False, exist_ok=False)
        created_dir = True
        db_path = company_dir / "state.db"
        db_path.write_bytes(state_db_bytes)
        CompanyDatabase.verify_snapshot_integrity(db_path)
        git.import_archive(company_id, git_archive)
        restored_blobs = _restore_durable_blobs(
            company_id=company_id,
            artifacts_meta=artifacts_meta,
            members=members,
            blobs=blobs,
            config=config,
            clock=clock,
        )
        mounted = build_mounted(company_id, company_dir)
        caller_fp = sha256_hex(caller_public_key_ed25519)
        now_iso = format_utc(clock.now_utc())
        with mounted.db.write_tx() as tx:
            old_pub = _reset_snapshot_state_in_tx(
                tx, mounted=mounted, caller_fp=caller_fp, now_iso=now_iso
            )
        mounted_map[company_id] = mounted
    except Exception:
        if mounted is not None:
            mounted.db.close()
        if created_dir:
            with contextlib.suppress(SourdoughError, OSError):
                git.delete_company_repo(company_id)
            with contextlib.suppress(SourdoughError, OSError):
                blobs.delete_company_blobs(company_id)
            shutil.rmtree(company_dir, ignore_errors=True)
        raise
    return {
        "mode": "snapshot",
        "company_id": company_id,
        "paused": True,
        "restored_durable_blobs": restored_blobs,
        "old_node_public_key_ed25519": old_pub,
        "new_node_public_key_ed25519": mounted.node_public_key_ed25519,
        "new_node_id": sha256_hex(mounted.node_public_key_ed25519),
    }


def _commit_imported_precedents(
    git: GitProvider,
    *,
    company_id: str,
    precedents: object,
) -> None:
    head = git.head_sha(company_id, "main")
    if not isinstance(precedents, list) or not precedents or head is None:
        return
    lines = ["# Imported Taste Precedents\n"]
    lines.extend(
        f"- [{item.get('status')}] {item.get('summary')}: {item.get('resolution_note')}\n"
        for item in precedents
        if isinstance(item, dict)
    )
    git.commit_tree(
        company_id,
        "main",
        head,
        [
            FileChange(
                path="memory/imported-taste-precedents.md",
                content="".join(lines).encode("utf-8"),
            )
        ],
        author_name="Sourdough Import",
        author_email="system@sourdough.local",
        message="Import scrubbed taste precedents",
    )


def _import_declarative(
    *,
    manifest: dict[str, object],
    artifacts_meta: object,
    git_archive: bytes,
    members: Mapping[str, bytes],
    caller_public_key_ed25519: str,
    trace_id: str,
    data_dir: pathlib.Path,
    config: RuntimeConfig,
    clock: Clock,
    git: GitProvider,
    blobs: BlobStore,
    mounted_map: dict[str, MountedCompany],
    build_mounted: MountBuilder,
) -> dict[str, object]:
    comp_meta = manifest.get("company")
    if not isinstance(comp_meta, dict):
        raise ValidationError("invalid_manifest", "Manifest missing company block.")
    slug = str(comp_meta.get("slug") or f"imported-{new_id('company')[4:12]}")
    name = str(comp_meta.get("name") or "Imported Company")
    pol_raw = comp_meta.get("policy")
    try:
        policy = CompanyPolicy.model_validate(pol_raw) if isinstance(pol_raw, dict) else None
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_company_policy", f"Exported company policy failed validation: {exc}"
        ) from exc
    company_id = new_id("company")
    companies_root = (data_dir / "companies").resolve()
    companies_root.mkdir(parents=True, exist_ok=True)
    company_dir = (companies_root / company_id).resolve()
    created_dir = False
    mounted: MountedCompany | None = None
    try:
        company_dir.mkdir(parents=False, exist_ok=False)
        created_dir = True
        git.import_archive(company_id, git_archive)
        restored_blobs = _restore_durable_blobs(
            company_id=company_id,
            artifacts_meta=artifacts_meta,
            members=members,
            blobs=blobs,
            config=config,
            clock=clock,
        )
        mounted = build_mounted(company_id, company_dir)
        rec_kp = generate_ed25519_keypair()
        with mounted.db.write_tx() as tx:
            base_policy = policy or CompanyPolicy()
            initial_policy = base_policy.model_copy(update={"default_agent_id": None})
            comp, owner_m, owner_d = insert_company_bootstrap(
                tx,
                company_id=company_id,
                slug=slug,
                name=name,
                policy=initial_policy,
                node_public_key_ed25519=mounted.node_public_key_ed25519,
                owner_recovery_key_sha256=sha256_hex(rec_kp.public_key_b64u),
                owner_display_name="Founder",
                owner_device_name="Imported Host Device",
                owner_device_kind="cli",
                owner_public_key_ed25519=caller_public_key_ed25519,
                relay_url=config.default_relay_url,
                clock=clock,
            )
            conn_id_map, restored_connectors = _restore_declarative_connectors(
                tx, raw_connectors=manifest.get("connectors"), clock=clock
            )
            remapped_company_policy = initial_policy.model_copy(
                update={
                    "allowed_connectors": tuple(
                        conn_id_map.get(c, c) for c in initial_policy.allowed_connectors
                    )
                }
            )
            tx.execute(
                "UPDATE company SET policy_json = ? WHERE singleton = 1;",
                (remapped_company_policy.model_dump_json(),),
            )
            agent_id_map, agent_slug_map = _restore_declarative_agents(
                tx,
                raw_agents=manifest.get("agents"),
                connector_id_map=conn_id_map,
                clock=clock,
                actor_id=owner_m.member_id,
                device_id=owner_d.device_id,
                trace_id=trace_id,
            )
            new_default_agent_id = _resolve_imported_default_agent_id(
                old_default_id=base_policy.default_agent_id,
                default_agent_slug=comp_meta.get("default_agent_slug"),
                agent_id_map=agent_id_map,
                agent_slug_map=agent_slug_map,
            )
            final_policy = remapped_company_policy.model_copy(
                update={"default_agent_id": new_default_agent_id}
            )
            tx.execute(
                "UPDATE company SET policy_json = ?, paused = 1 WHERE singleton = 1;",
                (final_policy.model_dump_json(),),
            )
        _commit_imported_precedents(
            git, company_id=company_id, precedents=manifest.get("taste_precedents")
        )
        mounted_map[company_id] = mounted
    except Exception:
        if mounted is not None:
            mounted.db.close()
        if created_dir:
            with contextlib.suppress(SourdoughError, OSError):
                git.delete_company_repo(company_id)
            with contextlib.suppress(SourdoughError, OSError):
                blobs.delete_company_blobs(company_id)
            shutil.rmtree(company_dir, ignore_errors=True)
        raise
    return {
        "mode": "declarative",
        "company_id": comp.company_id,
        "slug": comp.slug,
        "paused": True,
        "restored_connectors": restored_connectors,
        "restored_durable_blobs": restored_blobs,
        "owner_member_id": owner_m.member_id,
        "owner_recovery_private_key_ed25519": rec_kp.private_key_b64u,
        "owner_recovery_public_key_ed25519": rec_kp.public_key_b64u,
        "new_node_public_key_ed25519": mounted.node_public_key_ed25519,
    }


def import_company_bundle(
    *,
    bundle_bytes: bytes,
    caller_public_key_ed25519: str,
    trace_id: str,
    data_dir: pathlib.Path,
    config: RuntimeConfig,
    clock: Clock,
    git: GitProvider,
    blobs: BlobStore,
    mounted_map: dict[str, MountedCompany],
    build_mounted: MountBuilder,
) -> dict[str, object]:
    """Import a declarative or snapshot `.tar.gz` bundle in paused state with fresh `node.key`."""
    members = safe_extract_tar_members(
        bundle_bytes,
        max_total_bytes=config.max_import_bundle_bytes,
    )
    company_raw = members.get("company.json")
    git_archive = members.get("workspace.tar.gz")
    if company_raw is None or git_archive is None:
        raise ValidationError(
            "invalid_bundle", "Import bundle requires company.json and workspace.tar.gz."
        )
    try:
        manifest = json.loads(company_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(
            "invalid_bundle_manifest", f"company.json is not valid UTF-8 JSON: {exc}"
        ) from exc
    if not isinstance(manifest, dict) or manifest.get("bundle_schema_version") != 1:
        raise ValidationError("unsupported_bundle_format", "Unsupported Sourdough bundle.")
    artifacts_meta: object = []
    artifacts_raw = members.get("artifacts_manifest.json")
    if artifacts_raw is not None:
        try:
            artifacts_doc = json.loads(artifacts_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError(
                "invalid_artifacts_manifest",
                f"artifacts_manifest.json is not valid UTF-8 JSON: {exc}",
            ) from exc
        if not isinstance(artifacts_doc, dict) or artifacts_doc.get("bundle_schema_version") != 1:
            raise ValidationError(
                "unsupported_bundle_format", "Unsupported Sourdough artifacts manifest."
            )
        artifacts_meta = artifacts_doc.get("artifacts", [])
    mode = str(manifest.get("mode") or "declarative")
    if mode not in {"snapshot", "declarative"}:
        raise ValidationError(
            "unsupported_bundle_mode", f"Unsupported bundle import mode: {mode!r}"
        )
    if mode == "snapshot":
        return _import_snapshot(
            manifest=manifest,
            artifacts_meta=artifacts_meta,
            git_archive=git_archive,
            state_db_bytes=members.get("state.db"),
            members=members,
            caller_public_key_ed25519=caller_public_key_ed25519,
            data_dir=data_dir,
            config=config,
            clock=clock,
            git=git,
            blobs=blobs,
            mounted_map=mounted_map,
            build_mounted=build_mounted,
        )
    return _import_declarative(
        manifest=manifest,
        artifacts_meta=artifacts_meta,
        git_archive=git_archive,
        members=members,
        caller_public_key_ed25519=caller_public_key_ed25519,
        trace_id=trace_id,
        data_dir=data_dir,
        config=config,
        clock=clock,
        git=git,
        blobs=blobs,
        mounted_map=mounted_map,
        build_mounted=build_mounted,
    )
