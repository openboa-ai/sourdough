"""L2 server-owned Secrets vault metadata & Outbound Connector allowlist registry."""

from __future__ import annotations

import contextlib
import json
import threading
from enum import Enum
from typing import TYPE_CHECKING, Final

from sourdough.company import validators as v
from sourdough.domain import errors as err
from sourdough.domain import policy as kp
from sourdough.domain.clock import now_utc_str

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.company.company import CompanyService
    from sourdough.domain import types as kt


class UnsetRateLimit(Enum):
    """Sentinel distinguishing omitted `rate_limit_policy` from explicit `None` clear."""

    UNSET = 0


UNSET_RATE_LIMIT: Final[UnsetRateLimit] = UnsetRateLimit.UNSET


class ConnectorRegistry:
    """Authoritative L2 owner of encrypted secret lifecycle and outbound connector allowlists."""

    def __init__(self, *, company: CompanyService) -> None:
        """Bind `CompanyService` and initialize exclusive secret mutation lock."""
        self._company = company
        self._secret_lock = threading.RLock()

    def _check_secret_scope(
        self, slug: str, existing: Mapping[str, object], scope: kt.SecretScope
    ) -> None:
        if str(existing["scope"]) != scope:
            raise err.ConflictError(
                "secret_scope_mismatch", f"Secret '{slug}' exists with scope '{existing['scope']}'."
            )

    def set_secret(self, *, slug: str, scope: kt.SecretScope, plaintext: str) -> dict[str, object]:
        """Create or rotate one server-side encrypted secret atomically with rollback safety."""
        clean_slug = v.validate_slug(slug, "secret")
        if scope not in v.VALID_SECRET_SCOPES:
            raise err.ValidationError("invalid_secret_scope", f"Invalid secret scope: {scope!r}")
        if len(plaintext) < 6:
            raise err.ValidationError(
                "invalid_secret", "Secret value must be at least 6 characters for scrubbing."
            )
        with self._secret_lock:
            now = now_utc_str(self._company.clock)
            old_plaintext: str | None = None
            secret_id, vault_written = "", False
            try:
                with self._company.db.write_tx() as tx:
                    self._company.require_company_row(tx)
                    existing = tx.fetchone("SELECT * FROM secrets WHERE slug = ?", (clean_slug,))
                    if existing is not None:
                        self._check_secret_scope(clean_slug, existing, scope)
                        secret_id = str(existing["secret_id"])
                        with contextlib.suppress(err.NotFoundError):
                            old_plaintext = self._company.secret_store.get(secret_id)
                            self._company.scrubber.register(old_plaintext)
                        tx.execute(
                            "UPDATE secrets SET version = version + 1, status = 'active', "
                            "rotated_at = ?, revoked_at = NULL WHERE secret_id = ?",
                            (now, secret_id),
                        )
                        ev = "secret.rotated"
                    else:
                        secret_id = self._company.ids.new_id("secret")
                        tx.execute(
                            "INSERT INTO secrets (secret_id, slug, scope, version, status, "
                            "created_at) VALUES (?, ?, ?, 1, 'active', ?)",
                            (secret_id, clean_slug, scope, now),
                        )
                        ev = "secret.created"
                    self._company.secret_store.put(secret_id, plaintext)
                    vault_written = True
                    self._company.scrubber.register(plaintext)
                    self._company.record_audit(
                        tx,
                        actor_type="founder",
                        actor_id="founder",
                        event_type=ev,
                        resource_type="secret",
                        resource_id=secret_id,
                        detail={"slug": clean_slug, "scope": scope},
                    )
                    row = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
            except BaseException:
                if vault_written and secret_id:
                    with contextlib.suppress(OSError, err.InvariantError):
                        if old_plaintext is not None:
                            self._company.secret_store.put(secret_id, old_plaintext)
                        else:
                            self._company.secret_store.delete(secret_id)
                raise
            return v.require_row(row, "secret")

    def revoke_secret(self, secret_id: str) -> dict[str, object]:
        """Commit revoked metadata first, preserve scrubber entry, then delete ciphertext."""
        with self._secret_lock:
            now = now_utc_str(self._company.clock)
            with self._company.db.write_tx() as tx:
                row = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
                if row is None:
                    raise err.NotFoundError("secret_not_found", f"Secret not found: {secret_id}")
                with contextlib.suppress(err.NotFoundError):
                    self._company.scrubber.register(self._company.secret_store.get(secret_id))
                tx.execute(
                    "UPDATE secrets SET status = 'revoked', revoked_at = ? WHERE secret_id = ?",
                    (now, secret_id),
                )
                self._company.record_audit(
                    tx,
                    actor_type="founder",
                    actor_id="founder",
                    event_type="secret.revoked",
                    resource_type="secret",
                    resource_id=secret_id,
                    detail={"slug": str(row["slug"])},
                )
                updated = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
            self._company.secret_store.delete(secret_id)
            return v.require_row(updated, "secret")

    def list_secrets(self, *, limit: int = 100, offset: int = 0) -> dict[str, object]:
        """List server-side secret metadata rows (never plaintext or ciphertext)."""
        lim, off = v.validate_page_bounds(limit, offset)
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT secret_id, slug, scope, version, status, created_at, rotated_at, "
                "revoked_at FROM secrets ORDER BY slug ASC, secret_id ASC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return {"secrets": rows, "truncated": trunc, "limit": lim, "offset": off}

    def _validate_connector_url(self, base_url: str, hosts: Sequence[str]) -> str:
        try:
            _, host, _, _ = kp.parse_connector_base_url(base_url)
            allowed = {kp.canonical_ascii_host(h) for h in hosts}
        except (err.ValidationError, err.ForbiddenError) as exc:
            raise err.ValidationError("invalid_connector_url", exc.message) from exc
        if host not in allowed:
            raise err.ValidationError(
                "invalid_connector_url", "base_url host must be in allowed_hosts."
            )
        return base_url.strip()

    def create_connector(
        self,
        *,
        slug: str,
        kind: kt.ConnectorKind,
        base_url: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str] = ("GET", "POST"),
        allowed_paths: Sequence[str] = ("/",),
        allowed_tools: Sequence[str] = (),
        operation_rules: Sequence[Mapping[str, object]] = (),
        rate_limit_policy: Mapping[str, object] | None = None,
        secret_id: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Register one strictly validated server-owned outbound connector allowlist."""
        clean_slug = v.validate_slug(slug, "connector")
        if kind not in v.VALID_CONNECTOR_KINDS:
            raise err.ValidationError("invalid_connector_kind", f"Unsupported kind: {kind!r}")
        hosts = v.validate_allowed_hosts(allowed_hosts)
        clean_url = self._validate_connector_url(base_url, hosts)
        methods = [m.upper() for m in v.validate_str_list(allowed_methods, "allowed_methods")]
        if not all(v.HTTP_METHOD_RE.fullmatch(m) for m in methods):
            raise err.ValidationError(
                "invalid_connector", "Invalid HTTP method in allowed_methods."
            )
        paths = [
            v.validate_connector_path_glob(p)
            for p in v.validate_str_list(allowed_paths, "allowed_paths")
        ]
        tools = v.validate_str_list(allowed_tools, "allowed_tools", allow_empty=True)
        rules = v.validate_operation_rules(operation_rules)
        rl_cfg = v.validate_rate_limit_policy(rate_limit_policy)
        auth_cfg = v.validate_auth_injection(
            auth_injection, has_secret=secret_id is not None, scrubber=self._company.scrubber
        )
        connector_id, now = self._company.ids.new_id("connector"), now_utc_str(self._company.clock)
        with self._company.db.write_tx() as tx:
            self._company.require_company_row(tx)
            if secret_id is not None:
                sec = tx.fetchone(
                    "SELECT scope, status FROM secrets WHERE secret_id = ?", (secret_id,)
                )
                if sec is None or sec["scope"] != "connector" or sec["status"] != "active":
                    raise err.ValidationError(
                        "invalid_connector_secret", "Need active connector secret."
                    )
            if tx.fetchone("SELECT connector_id FROM connectors WHERE slug = ?", (clean_slug,)):
                raise err.ConflictError(
                    "connector_slug_exists", f"Connector '{clean_slug}' exists."
                )
            conn_params = (
                connector_id,
                clean_slug,
                kind,
                clean_url,
                json.dumps(hosts),
                json.dumps(methods),
                json.dumps(paths),
                json.dumps(tools),
                json.dumps(rules),
                json.dumps(rl_cfg, sort_keys=True),
                secret_id,
                json.dumps(auth_cfg),
                now,
                now,
            )
            tx.execute(
                "INSERT INTO connectors (connector_id, slug, kind, base_url, allowed_hosts_json, "
                "allowed_methods_json, allowed_paths_json, allowed_tools_json, "
                "operation_rules_json, rate_limit_policy_json, secret_id, auth_injection_json, "
                "enabled, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                conn_params,
            )
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="connector.created",
                resource_type="connector",
                resource_id=connector_id,
                detail={"slug": clean_slug, "kind": kind},
            )
            created = tx.fetchone(
                "SELECT * FROM connectors WHERE connector_id = ?", (connector_id,)
            )
        return v.require_row(created, "connector")

    def list_connectors(self, *, limit: int = 100, offset: int = 0) -> dict[str, object]:
        """List outbound connectors ordered by slug with bounded pagination."""
        lim, off = v.validate_page_bounds(limit, offset)
        with self._company.db.read_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT * FROM connectors ORDER BY slug ASC, connector_id ASC LIMIT ? OFFSET ?",
                (lim + 1, off),
                limit=lim,
            )
        return {"connectors": rows, "truncated": trunc, "limit": lim, "offset": off}

    def patch_connector(
        self,
        connector_id: str,
        *,
        enabled: bool | None = None,
        rate_limit_policy: Mapping[str, object] | UnsetRateLimit | None = UNSET_RATE_LIMIT,
    ) -> dict[str, object]:
        """Enable/disable or update/clear commons rate-limit policy on one outbound connector."""
        if enabled is None and isinstance(rate_limit_policy, UnsetRateLimit):
            raise err.ValidationError(
                "invalid_connector_patch",
                "Provide at least one of 'enabled' or 'rate_limit_policy'.",
            )
        rl_json = (
            None
            if isinstance(rate_limit_policy, UnsetRateLimit)
            else json.dumps(v.validate_rate_limit_policy(rate_limit_policy), sort_keys=True)
        )
        now = now_utc_str(self._company.clock)
        clauses: list[str] = []
        params: list[object] = []
        detail: dict[str, object] = {}
        if enabled is not None:
            clauses.append("enabled = ?")
            params.append(1 if enabled else 0)
            detail["enabled"] = enabled
        if rl_json is not None:
            clauses.append("rate_limit_policy_json = ?")
            params.append(rl_json)
            detail["rate_limit_policy"] = json.loads(rl_json)
        clauses.append("updated_at = ?")
        params.extend((now, connector_id))
        with self._company.db.write_tx() as tx:
            updated = tx.returning_one(
                f"UPDATE connectors SET {', '.join(clauses)} WHERE connector_id = ? RETURNING *",
                tuple(params),
            )
            if updated is None:
                raise err.NotFoundError(
                    "connector_not_found", f"Connector not found: {connector_id}"
                )
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="connector.updated",
                resource_type="connector",
                resource_id=connector_id,
                detail=detail,
            )
        return updated
