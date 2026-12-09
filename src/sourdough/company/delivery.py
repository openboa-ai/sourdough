"""Unified non-refusing :8000 Delivery Budget (32 KiB) and error-detail packing."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NotRequired, TypedDict, Unpack, cast

from sourdough.company.artifacts import MAX_ARTIFACT_BLOB_BYTES, ArtifactService
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.json_codec import JsonMapping, JsonObject, dump_json_compact, json_dict
from sourdough.foundation.scrubbing import scrub_value
from sourdough.foundation.telemetry import get_logger

DEFAULT_DELIVERY_BUDGET_BYTES = 32 * 1024
_DEFAULT_PREVIEW_CAP_BYTES = 1024
_log = get_logger("sourdough.delivery")
_SPILL_PERSIST_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError, TypeError)


class ProvenancePayload(TypedDict, total=False):
    """Trust and source provenance metadata attached to delivery envelopes."""

    trust: str
    source: str
    sources: list[object]


class EnvelopeMetaPayload(TypedDict, total=False):
    """Metadata section carried on :8000 success and error envelopes."""

    trace_id: str
    truncated: bool
    provenance: ProvenancePayload
    budget_notice: JsonObject


class DeliverySpillInfo(TypedDict, total=False):
    """Recovery pointer metadata emitted when a success payload spills to ArtifactService."""

    budget_bytes: int
    complete_bytes: int
    artifact_id: str | None
    sha256: str
    overflow_recovery: str
    next: str
    truncated_at_storage_cap: bool
    spill_unavailable: bool


class DeliverySpillData(TypedDict, total=False):
    """Success data payload shape after delivery-budget spilling."""

    summary: str
    delivery: DeliverySpillInfo


class DeliverySuccessEnvelope(TypedDict, total=False):
    """Typed :8000 success envelope returned by apply_delivery_budget."""

    ok: bool
    action: str
    data: DeliverySpillData
    meta: EnvelopeMetaPayload


class ErrorBodyPayload(TypedDict, total=False):
    """Structured error body packed by pack_error_envelope."""

    code: str
    message: str
    hint: str
    retry_class: str
    retryable: bool
    recovery: list[JsonObject]
    details: JsonObject
    omitted_details: list[str]


class DeliveryErrorEnvelope(TypedDict, total=False):
    """Typed :8000 error envelope returned by pack_error_envelope."""

    ok: bool
    error: ErrorBodyPayload
    meta: EnvelopeMetaPayload


class DeliveryBudgetOptions(TypedDict):
    """Delivery spill context and byte budget options for apply_delivery_budget."""

    mutating: bool
    actor_id: str
    shift_id: str | None
    budget_bytes: NotRequired[int]


@dataclass(frozen=True, slots=True)
class _SpillPersistInput:
    blob_bytes: bytes
    action: str
    actor_id: str
    shift_id: str | None
    art_meta: JsonMapping


def _json_bytes(obj: object) -> bytes:
    return dump_json_compact(obj, sort_keys=False, ensure_ascii=False).encode("utf-8")


def _truncate_utf8_prefix(raw: bytes, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="replace")
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _extract_provenance(meta: JsonMapping, complete_data: object) -> JsonObject | None:
    raw_prov = meta.get("provenance")
    if isinstance(raw_prov, Mapping):
        return json_dict(raw_prov)
    if (
        isinstance(complete_data, Mapping)
        and complete_data.get("trust") == "untrusted_external"
        and isinstance(complete_data.get("source"), str)
    ):
        return {"trust": "untrusted_external", "source": complete_data["source"]}
    return None


def _compact_skeleton_to_budget(skeleton: JsonObject, *, budget_bytes: int) -> JsonObject:
    """Ensure spill skeleton fits strictly in tight budgets while preserving core fields."""
    if len(_json_bytes(skeleton)) <= budget_bytes:
        return skeleton
    data = json_dict(skeleton.get("data"))
    delivery = json_dict(data.get("delivery"))
    out: JsonObject = {**skeleton, "data": {**data, "delivery": delivery}}
    if delivery.get("next"):
        delivery["next"] = ""
        if len(_json_bytes(out)) <= budget_bytes:
            return out
    sha = delivery.get("sha256")
    if isinstance(sha, str) and len(sha) > 16:
        delivery["sha256"] = sha[:16]
    return out


def _fit_summary_into_budget(
    skeleton: JsonObject,
    raw_payload: bytes,
    *,
    budget_bytes: int,
) -> JsonObject:
    """Attach the largest compact UTF-8 preview (<= 1 KiB) that fits strictly in budget_bytes."""
    fitted_skeleton = _compact_skeleton_to_budget(skeleton, budget_bytes=budget_bytes)
    base_len = len(_json_bytes(fitted_skeleton))
    available = min(_DEFAULT_PREVIEW_CAP_BYTES, max(0, budget_bytes - base_len - 16))
    if available <= 0:
        return fitted_skeleton
    base_data = json_dict(fitted_skeleton.get("data"))
    preview = _truncate_utf8_prefix(raw_payload, available)
    lo, hi = 0, len(preview)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_text = preview[:mid]
        cand: JsonObject = {
            **fitted_skeleton,
            "data": {**base_data, "summary": cand_text},
        }
        if len(_json_bytes(cand)) <= budget_bytes:
            best = cand_text
            lo = mid + 1
        else:
            hi = mid - 1
    return {
        **fitted_skeleton,
        "data": {**base_data, "summary": best},
    }


def _persist_spill_blob(
    artifacts: ArtifactService | None,
    req: _SpillPersistInput,
) -> tuple[str | None, str, bool]:
    if artifacts is None:
        return None, hashlib.sha256(req.blob_bytes).hexdigest(), False
    try:
        eff_shift_id = artifacts.resolve_existing_shift_id(req.shift_id)
        art = artifacts.store_blob(
            req.blob_bytes,
            kind="delivery_spill",
            title=f"{req.action} delivery spill",
            media_type="application/json",
            created_by=req.actor_id,
            shift_id=eff_shift_id,
            metadata=req.art_meta,
        )
    except _SPILL_PERSIST_ERRORS as exc:
        _log.warning(
            "delivery_spill_persist_failed",
            action=req.action,
            actor_id=req.actor_id,
            blob_bytes=len(req.blob_bytes),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return None, hashlib.sha256(req.blob_bytes).hexdigest(), True
    return art.artifact_id, art.sha256, False


def apply_delivery_budget(
    envelope: JsonMapping,
    *,
    artifacts: ArtifactService | None,
    action: str,
    **opts: Unpack[DeliveryBudgetOptions],
) -> DeliverySuccessEnvelope:
    """Enforce non-refusing :8000 byte budget by scrubbing & spilling oversized payloads."""
    mutating = opts["mutating"]
    actor_id = opts["actor_id"]
    shift_id = opts["shift_id"]
    budget_bytes = opts.get("budget_bytes", DEFAULT_DELIVERY_BUDGET_BYTES)
    out: JsonObject = dict(envelope)
    if len(_json_bytes(out)) <= budget_bytes:
        return cast("DeliverySuccessEnvelope", out)

    complete_data = scrub_value(out.get("data"))
    complete_raw = _json_bytes(complete_data)
    complete_bytes = len(complete_raw)
    meta = json_dict(out.get("meta"))
    provenance = _extract_provenance(meta, complete_data)
    if provenance is not None:
        meta["provenance"] = provenance

    cap = artifacts.max_blob_bytes if artifacts is not None else MAX_ARTIFACT_BLOB_BYTES
    truncated_at_cap = complete_bytes > cap
    blob_bytes = complete_raw[:cap] if truncated_at_cap else complete_raw

    art_meta: JsonObject = {"action": action, "complete_bytes": complete_bytes}
    if provenance is not None:
        art_meta["provenance"] = provenance
    if shift_id:
        art_meta["shift_id"] = shift_id
    if truncated_at_cap:
        art_meta["truncated_at_storage_cap"] = True

    artifact_id, sha256, spill_unavailable = _persist_spill_blob(
        artifacts,
        _SpillPersistInput(
            blob_bytes=blob_bytes,
            action=action,
            actor_id=actor_id,
            shift_id=shift_id,
            art_meta=art_meta,
        ),
    )
    next_cmd = (
        f"sd call artifact.read --json "
        f'\'{{"artifact_id":"{artifact_id}","offset_bytes":0,"max_bytes":24576}}\''
        if artifact_id is not None
        else ""
    )
    delivery: JsonObject = {
        "budget_bytes": budget_bytes,
        "complete_bytes": complete_bytes,
        "artifact_id": artifact_id,
        "sha256": sha256,
        "overflow_recovery": "committed" if mutating else "retained",
        "next": next_cmd,
    }
    if truncated_at_cap:
        delivery["truncated_at_storage_cap"] = True
    if spill_unavailable:
        delivery["spill_unavailable"] = True

    meta["truncated"] = True
    skeleton: JsonObject = {
        "ok": bool(out.get("ok", True)),
        "action": out.get("action", action),
        "data": {"summary": "", "delivery": delivery},
        "meta": meta,
    }
    fitted = _fit_summary_into_budget(skeleton, blob_bytes, budget_bytes=budget_bytes)
    return cast("DeliverySuccessEnvelope", fitted)


def _format_omitted_slice(omitted: list[str], keep_count: int) -> list[str]:
    total = len(omitted)
    if keep_count >= total:
        return list(omitted)
    hidden = total - keep_count
    if keep_count <= 0:
        return [f"... ({total} omitted)"]
    return [*omitted[:keep_count], f"... (+{hidden} more)"]


def _bound_omitted_details(
    out: JsonObject,
    err: JsonObject,
    *,
    budget_bytes: int,
) -> None:
    raw_omitted = err.get("omitted_details")
    if (
        not isinstance(raw_omitted, list)
        or not raw_omitted
        or len(_json_bytes(out)) <= budget_bytes
    ):
        return
    omitted = [str(item) for item in raw_omitted]
    lo, hi = 0, len(omitted)
    best: list[str] = [f"... ({len(omitted)} omitted)"]
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _format_omitted_slice(omitted, mid)
        err["omitted_details"] = cand
        if len(_json_bytes(out)) <= budget_bytes:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    err["omitted_details"] = best


def _pack_details_smallest_first(
    out: JsonObject,
    err: JsonObject,
    details: JsonMapping,
    *,
    budget_bytes: int,
) -> None:
    scored = sorted(
        details.items(),
        key=lambda kv: (len(_json_bytes({str(kv[0]): kv[1]})), str(kv[0])),
    )
    kept: JsonObject = {}
    all_keys = [str(k) for k, _ in scored]
    for idx, (raw_k, val) in enumerate(scored):
        key = str(raw_k)
        remaining_keys = all_keys[idx + 1 :]
        cand_kept: JsonObject = {**kept, key: val}
        cand_err: JsonObject = {**err, "details": cand_kept}
        if remaining_keys:
            cand_err["omitted_details"] = remaining_keys
            if len(_json_bytes({**out, "error": cand_err})) > budget_bytes:
                cand_err["omitted_details"] = [f"... ({len(remaining_keys)} omitted)"]
        else:
            cand_err.pop("omitted_details", None)
        cand_out: JsonObject = {**out, "error": cand_err}
        if len(_json_bytes(cand_out)) <= budget_bytes:
            kept[key] = val
        else:
            break
    omitted = [k for k in all_keys if k not in kept]
    err["details"] = kept
    if omitted:
        err["omitted_details"] = omitted
        _bound_omitted_details(out, err, budget_bytes=budget_bytes)
    else:
        err.pop("omitted_details", None)


def _shrink_error_text_field(
    out: JsonObject,
    err: JsonObject,
    field_name: str,
    *,
    budget_bytes: int,
) -> None:
    raw = err.get(field_name)
    if not isinstance(raw, str) or not raw:
        return
    if len(_json_bytes(out)) <= budget_bytes:
        return
    suffix = "..."
    lo, hi = 0, len(raw)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = f"{raw[:mid]}{suffix}" if mid > 0 else ""
        err[field_name] = candidate
        if len(_json_bytes(out)) <= budget_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    err[field_name] = best


def pack_error_envelope(
    envelope: JsonMapping,
    *,
    budget_bytes: int = DEFAULT_DELIVERY_BUDGET_BYTES,
) -> DeliveryErrorEnvelope:
    """Pack oversized :8000 error envelopes smallest-first while preserving core error fields."""
    out: JsonObject = dict(envelope)
    if len(_json_bytes(out)) <= budget_bytes:
        return cast("DeliveryErrorEnvelope", out)
    raw_err = out.get("error")
    if not isinstance(raw_err, Mapping):
        return cast("DeliveryErrorEnvelope", out)
    err = json_dict(raw_err)
    out["error"] = err
    raw_details = err.get("details")
    if isinstance(raw_details, Mapping) and raw_details:
        _pack_details_smallest_first(out, err, json_dict(raw_details), budget_bytes=budget_bytes)
    if len(_json_bytes(out)) > budget_bytes:
        _shrink_error_text_field(out, err, "hint", budget_bytes=budget_bytes)
    if len(_json_bytes(out)) > budget_bytes:
        _shrink_error_text_field(out, err, "message", budget_bytes=budget_bytes)
    return cast("DeliveryErrorEnvelope", out)


class CompanyDeliveryBudget:
    """Default DeliveryBudgetEnforcer wired into :8000 sandbox_proxy."""

    def __init__(
        self,
        *,
        artifacts: ArtifactService | None,
        budget_bytes: int = DEFAULT_DELIVERY_BUDGET_BYTES,
    ) -> None:
        self._artifacts = artifacts
        self._budget_bytes = max(512, int(budget_bytes))

    def apply_success(
        self,
        envelope: JsonMapping,
        *,
        mutating: bool,
        actor_id: str,
        shift_id: str | None,
        action: str,
    ) -> JsonObject:
        return dict(
            apply_delivery_budget(
                envelope,
                mutating=mutating,
                artifacts=self._artifacts,
                actor_id=actor_id,
                shift_id=shift_id,
                action=action,
                budget_bytes=self._budget_bytes,
            )
        )

    def apply_error(self, envelope: JsonMapping) -> JsonObject:
        return dict(pack_error_envelope(envelope, budget_bytes=self._budget_bytes))


__all__ = [
    "DEFAULT_DELIVERY_BUDGET_BYTES",
    "CompanyDeliveryBudget",
    "DeliveryBudgetOptions",
    "DeliveryErrorEnvelope",
    "DeliverySuccessEnvelope",
    "apply_delivery_budget",
    "pack_error_envelope",
]
