"""Connector OAuth 2.1 PKCE state lifecycle with durable 0o600 file store & async code exchange."""

from __future__ import annotations

import base64
import hashlib
import os
import pathlib
import secrets
import stat
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlencode

from sourdough.company.connectors import ConnectorService
from sourdough.company.connectors.oauth_tokens import (
    discover_oauth_metadata,
    exchange_oauth_code,
)
from sourdough.company.governance import AuditEventInput, AuditService
from sourdough.foundation.contracts.admin import OAuthCallbackDto, OAuthStartDto
from sourdough.foundation.contracts.connector import OAuthConfig
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.json_codec import JsonObject, dump_json, parse_json_value
from sourdough.foundation.telemetry import get_logger

OAUTH_STATE_TTL_NS = 600 * 1_000_000_000
MAX_PENDING_OAUTH_STATES = 64
_log = get_logger("sourdough.admin.oauth_pkce")


@dataclass(frozen=True, slots=True)
class _PendingOAuthState:
    connector_name: str
    verifier: str
    oauth: OAuthConfig
    redirect_uri: str | None
    created_at_ns: int


def _state_hash(state_tok: str) -> str:
    return hashlib.sha256(state_tok.encode("utf-8")).hexdigest()


def _serialize_pending(state_hash: str, entry: _PendingOAuthState) -> JsonObject:
    return {
        "version": 1,
        "state_hash": state_hash,
        "connector_name": entry.connector_name,
        "verifier": entry.verifier,
        "redirect_uri": entry.redirect_uri,
        "created_at_ns": entry.created_at_ns,
        "oauth": {
            "authorize_url": entry.oauth.authorize_url,
            "token_url": entry.oauth.token_url,
            "scopes": list(entry.oauth.scopes),
            "pkce_required": entry.oauth.pkce_required,
            "client_id": entry.oauth.client_id,
            "resource": entry.oauth.resource,
            "discovery_url": entry.oauth.discovery_url,
        },
    }


def _deserialize_pending(raw: object) -> tuple[str, _PendingOAuthState] | None:
    if not isinstance(raw, dict):
        return None
    oa = raw.get("oauth")
    if not isinstance(oa, dict):
        return None
    sh = raw.get("state_hash")
    cname = raw.get("connector_name")
    verifier = raw.get("verifier")
    created = raw.get("created_at_ns")
    if (
        not isinstance(sh, str)
        or not isinstance(cname, str)
        or not isinstance(verifier, str)
        or not isinstance(created, int)
        or isinstance(created, bool)
    ):
        return None
    raw_scopes = oa.get("scopes")
    scopes = (
        tuple(str(s) for s in raw_scopes)
        if isinstance(raw_scopes, Sequence) and not isinstance(raw_scopes, str)
        else ()
    )
    oauth = OAuthConfig(
        authorize_url=str(oa.get("authorize_url") or ""),
        token_url=str(oa.get("token_url") or ""),
        scopes=scopes,
        pkce_required=bool(oa.get("pkce_required", True)),
        client_id=str(oa["client_id"]) if oa.get("client_id") else None,
        resource=str(oa["resource"]) if oa.get("resource") else None,
        discovery_url=str(oa["discovery_url"]) if oa.get("discovery_url") else None,
    )
    redir = raw.get("redirect_uri")
    return sh, _PendingOAuthState(
        connector_name=cname,
        verifier=verifier,
        oauth=oauth,
        redirect_uri=str(redir) if isinstance(redir, str) and redir else None,
        created_at_ns=created,
    )


def _read_pkce_file_nofollow(path: pathlib.Path) -> tuple[str, _PendingOAuthState] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        fd_owned = False
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw: object = parse_json_value(handle.read())
    except OSError, ValueError:
        return None
    finally:
        if fd_owned:
            os.close(fd)
    return _deserialize_pending(raw)


class _DurablePkceStateStore:
    """0o600 per-state JSON files under <data_dir>/state/oauth_pkce/<sha256>.json."""

    def __init__(self, state_dir: pathlib.Path) -> None:
        self._dir = state_dir
        self._lock = threading.Lock()

    def _ensure_dir(self) -> None:
        if self._dir.is_symlink():
            raise PreconditionFailedError("OAuth PKCE state directory must not be a symlink.")
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._dir.chmod(0o700)

    def _path_for_hash(self, sh: str) -> pathlib.Path:
        return self._dir / f"{sh}.json"

    def _sweep_and_list(self, now_ns: int) -> list[tuple[int, pathlib.Path]]:
        if self._dir.is_symlink() or not self._dir.is_dir():
            return []
        alive: list[tuple[int, pathlib.Path]] = []
        for candidate in self._dir.iterdir():
            if candidate.suffix != ".json" or candidate.name.startswith("."):
                continue
            parsed = _read_pkce_file_nofollow(candidate)
            if parsed is None or (now_ns - parsed[1].created_at_ns) > OAUTH_STATE_TTL_NS:
                candidate.unlink(missing_ok=True)
                continue
            alive.append((parsed[1].created_at_ns, candidate))
        alive.sort(key=lambda pair: pair[0])
        return alive

    def put(self, state_tok: str, entry: _PendingOAuthState, *, now_ns: int) -> None:
        with self._lock:
            self._ensure_dir()
            alive = self._sweep_and_list(now_ns)
            while len(alive) >= MAX_PENDING_OAUTH_STATES:
                _, oldest = alive.pop(0)
                oldest.unlink(missing_ok=True)
            sh = _state_hash(state_tok)
            target = self._path_for_hash(sh)
            fd, tmp_name = tempfile.mkstemp(dir=self._dir, prefix=".pkce-", suffix=".tmp")
            tmp_path = pathlib.Path(tmp_name)
            fd_owned = True
            try:
                os.fchmod(fd, 0o600)
                fd_owned = False
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(dump_json(_serialize_pending(sh, entry), sort_keys=True))
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                tmp_path.replace(target)
            except Exception:
                if fd_owned:
                    os.close(fd)
                tmp_path.unlink(missing_ok=True)
                raise

    def consume(
        self, state_tok: str, *, expected_connector: str | None, now_ns: int
    ) -> _PendingOAuthState | None:
        with self._lock:
            if self._dir.is_symlink() or not self._dir.is_dir():
                return None
            sh = _state_hash(state_tok)
            target = self._path_for_hash(sh)
            parsed = _read_pkce_file_nofollow(target)
            if parsed is None or parsed[0] != sh:
                return None
            entry = parsed[1]
            if expected_connector is not None and entry.connector_name != expected_connector:
                return None
            try:
                target.unlink()
            except FileNotFoundError:
                return None
            except OSError as exc:
                _log.warning("oauth_pkce_unlink_failed", path=str(target), error=str(exc))
                return None
            self._sweep_and_list(now_ns)
            if (now_ns - entry.created_at_ns) > OAUTH_STATE_TTL_NS:
                return None
            return entry


class ConnectorOAuthService:
    """Manages bounded PKCE S256 OAuth state tokens, RFC 9728 discovery & code exchange."""

    def __init__(
        self,
        *,
        connectors: ConnectorService,
        secrets_store: SecretStore | None = None,
        audit: AuditService | None = None,
        clock: Clock | None = None,
        state_dir: pathlib.Path | None = None,
    ) -> None:
        self._connectors = connectors
        self._secrets = secrets_store
        self._audit = audit
        self._clock: Clock = clock or SystemClock()
        self._pkce_store = _DurablePkceStateStore(state_dir) if state_dir is not None else None
        self._oauth_states: dict[str, _PendingOAuthState] = {}

    async def _resolve_oauth_config(self, name: str) -> OAuthConfig:
        if hasattr(self._connectors, "resolve_oauth_config"):
            oauth = self._connectors.resolve_oauth_config(name)
            if oauth is not None:
                return oauth
        rec = self._connectors.get_connector(name)
        for item in self._connectors.list_catalog():
            raw = item.get("oauth_config")
            if item.get("adapter_type") == rec.adapter_type and raw is not None:
                return OAuthConfig(
                    authorize_url=str(raw["authorize_url"]),
                    token_url=str(raw.get("token_url") or ""),
                    scopes=tuple(str(s) for s in (raw.get("scopes") or ())),
                    pkce_required=bool(raw.get("pkce_required", True)),
                    client_id=str(raw["client_id"]) if raw.get("client_id") else None,
                    resource=str(raw["resource"]) if raw.get("resource") else None,
                    discovery_url=str(raw["discovery_url"]) if raw.get("discovery_url") else None,
                )
        server_url = (
            self._connectors.extract_discovery_url(name)
            if hasattr(self._connectors, "extract_discovery_url")
            else None
        )
        if server_url:
            discovered = await discover_oauth_metadata(
                server_url, http=self._connectors.build_http_client(name)
            )
            if discovered is not None:
                if hasattr(self._connectors, "persist_discovered_oauth"):
                    self._connectors.persist_discovered_oauth(name, discovered)
                persisted = (
                    self._connectors.resolve_oauth_config(name)
                    if hasattr(self._connectors, "resolve_oauth_config")
                    else None
                )
                return persisted or discovered
        raise ValidationFailedError(
            f"Connector '{name}' adapter '{rec.adapter_type}' does not have OAuth 2.1 configured.",
            hint="Configure oauth_authorize_url and oauth_token_url or enable RFC 9728 discovery.",
        )

    def _save_state(self, state_tok: str, entry: _PendingOAuthState, *, now_ns: int) -> None:
        if self._pkce_store is not None:
            self._pkce_store.put(state_tok, entry, now_ns=now_ns)
            return
        if len(self._oauth_states) >= MAX_PENDING_OAUTH_STATES:
            self._oauth_states.pop(next(iter(self._oauth_states)), None)
        self._oauth_states[state_tok] = entry

    def _consume_state(
        self, state_key: str, *, expected_connector: str | None, now_ns: int
    ) -> _PendingOAuthState | None:
        if self._pkce_store is not None:
            return self._pkce_store.consume(
                state_key, expected_connector=expected_connector, now_ns=now_ns
            )
        entry = self._oauth_states.get(state_key)
        if entry is None or (
            expected_connector is not None and entry.connector_name != expected_connector
        ):
            return None
        self._oauth_states.pop(state_key, None)
        if (now_ns - entry.created_at_ns) > OAUTH_STATE_TTL_NS:
            return None
        return entry

    async def start_oauth(self, name: str, *, redirect_uri: str | None = None) -> OAuthStartDto:
        """Create PKCE S256 OAuth 2.1 authorization URL & durable one-time state token."""
        oauth = await self._resolve_oauth_config(name)
        state_tok = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        now_ns = self._clock.now_ns()
        clean_redirect = redirect_uri.strip() if redirect_uri and redirect_uri.strip() else None
        entry = _PendingOAuthState(
            connector_name=name,
            verifier=verifier,
            oauth=oauth,
            redirect_uri=clean_redirect,
            created_at_ns=now_ns,
        )
        self._save_state(state_tok, entry, now_ns=now_ns)
        params: dict[str, str] = {"response_type": "code", "state": state_tok}
        if oauth.client_id:
            params["client_id"] = oauth.client_id
        if clean_redirect:
            params["redirect_uri"] = clean_redirect
        if oauth.resource:
            params["resource"] = oauth.resource
        if oauth.scopes:
            params["scope"] = " ".join(oauth.scopes)
        if oauth.pkce_required:
            params["code_challenge"] = challenge
            params["code_challenge_method"] = "S256"
        sep = "&" if "?" in oauth.authorize_url else "?"
        return OAuthStartDto(
            name=name,
            state=state_tok,
            authorize_url=f"{oauth.authorize_url}{sep}{urlencode(params)}",
            token_url=oauth.token_url,
            scopes=oauth.scopes,
            pkce_required=oauth.pkce_required,
        )

    async def finish_callback(
        self,
        name: str | None,
        *,
        code: str,
        state_param: str,
        redirect_uri: str | None = None,
        actor_id: str = "board:owner",
    ) -> OAuthCallbackDto:
        """Validate PKCE state + 600s TTL, exchange code via SSRF client & persist token."""
        if not code.strip() or not state_param.strip():
            raise ValidationFailedError("OAuth callback requires non-empty 'code' and 'state'.")
        now_ns = self._clock.now_ns()
        entry = self._consume_state(state_param.strip(), expected_connector=name, now_ns=now_ns)
        if entry is None:
            raise ValidationFailedError("Invalid or expired OAuth state parameter.")
        target_name = entry.connector_name
        rec = self._connectors.get_connector(target_name)
        store = self._secrets or getattr(self._connectors, "secret_store", None)
        if not entry.oauth.token_url or not entry.oauth.client_id or store is None:
            raise PreconditionFailedError(
                f"OAuth token exchange is not configured for connector '{target_name}'."
            )
        envelope = await exchange_oauth_code(
            entry.oauth,
            code=code.strip(),
            code_verifier=entry.verifier,
            redirect_uri=redirect_uri or entry.redirect_uri,
            http=self._connectors.build_http_client(target_name),
            now_ns=now_ns,
        )
        raw_key = (
            rec.secret_ref.split(":", 1)[1]
            if rec.secret_ref and ":" in rec.secret_ref
            else (rec.secret_ref or f"connector_{target_name}_oauth")
        )
        stored_ref = store.put_secret(raw_key, envelope.to_json())
        if (
            hasattr(self._connectors, "resolve_oauth_config")
            and hasattr(self._connectors, "persist_discovered_oauth")
            and self._connectors.resolve_oauth_config(target_name) is None
        ):
            self._connectors.persist_discovered_oauth(target_name, entry.oauth, actor_id=actor_id)
        if rec.secret_ref != stored_ref or rec.auth_kind != "oauth2":
            self._connectors.patch_connector(
                target_name,
                {"auth_kind": "oauth2", "secret_ref": stored_ref},
                actor_id=actor_id,
            )
        if self._audit is not None:
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="connector.oauth_callback",
                    resource=f"connector:{target_name}",
                    outcome="allowed",
                    reason_code="oauth_token_stored",
                    metadata={
                        "adapter_type": rec.adapter_type,
                        "secret_ref": stored_ref,
                        "has_refresh_token": bool(envelope.refresh_token),
                    },
                )
            )
        return OAuthCallbackDto(name=target_name, connected=True, adapter_type=rec.adapter_type)
