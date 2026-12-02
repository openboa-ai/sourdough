"""Local UDS HTTP/1.1 Control Plane daemon serving read-only projections and Gateway-mediated Board commands."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep, time_ns
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from ...errors import DomainRefused
from ...foundation.contracts import CallerPrincipal
from ...foundation.logging_utils import get_logger, log_scrubbed, scrub_log_text
from ...foundation.storage.db import scoped_reader
from .. import access, events
from ..gateway import CompanyGateway
from . import projections
from .protocol import (
    MAX_EVENTS_BATCH,
    HttpRequest,
    IpcRefused,
    extract_peer_credentials,
    read_http_request,
    valid_path_segment,
    validate_socket_path_length,
    verify_private_socket_dir,
    write_http_response,
)

_LOGGER = get_logger("company.control_plane.server")

# Board command mapping to CompanyGateway actions (ZERO per-agent manual wake/pause/resume).
_COMMAND_TO_GATEWAY_ACTION: dict[str, str] = {
    "company.pause": "pause.activate",
    "company.emergency_shutdown": "pause.activate",
    "company.resume": "pause.release",
    "restriction.activate": "pause.activate",
    "restriction.release": "pause.release",
    "channel.post": "channel.post",
    "approval.decide": "approval.decide",
    "principal.hire": "principal.hire",
    "principal.role_change": "principal.role_change",
    "principal.retire": "principal.retire",
    "principal.update_runtime_binding": "principal.update_runtime_binding",
    "grant.issue": "grant.issue",
    "grant.revoke": "grant.revoke",
    "role.create": "role.create",
    "skill.rollback": "skill.rollback",
    "desk.rollback_memory": "desk.rollback_memory",
}


class CompanyDaemon:
    """Private 0o600 UDS Control Plane server backed by scoped SQLite readers and CompanyGateway."""

    def __init__(
        self,
        *,
        store_path: Path,
        company_id: str,
        socket_path: Path,
        gateway: CompanyGateway,
        store_key: str,
        health_provider: Callable[[], Mapping[str, Any]] | None = None,
        active_shifts_provider: Callable[[], list[dict[str, Any]]] | None = None,
        on_command_applied: Callable[[], None] | None = None,
        on_emergency_shutdown: Callable[[], None] | None = None,
    ) -> None:
        self._store_path = store_path.absolute()
        self._company_id = company_id
        self._socket_path = socket_path.absolute()
        validate_socket_path_length(self._socket_path)
        self._gateway = gateway
        self._store_key = store_key
        self._health_provider = health_provider
        self._active_shifts_provider = active_shifts_provider
        self._on_command_applied = on_command_applied
        self._on_emergency_shutdown = on_emergency_shutdown
        self._incarnation_id = f"inc-{uuid4().hex[:12]}"
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._conn_sem = threading.BoundedSemaphore(32)

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    def start(self) -> Path:
        if self._sock is not None:
            return self._socket_path
        dir_fd = verify_private_socket_dir(self._socket_path.parent)
        os.close(dir_fd)
        if self._socket_path.exists():
            self._socket_path.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self._socket_path))
        os.chmod(self._socket_path, 0o600)
        sock.listen(64)
        sock.settimeout(0.25)
        self._sock = sock
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop,
            name="sourdough-control-plane-uds",
            daemon=True,
        )
        self._thread.start()
        return self._socket_path

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        try:
            if self._socket_path.exists():
                self._socket_path.unlink()
        except OSError:
            pass

    def __enter__(self) -> CompanyDaemon:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _accept_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        expected_uid = os.geteuid()
        while not self._stop.is_set():
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self._conn_sem.acquire(timeout=1.0):
                with conn:
                    try:
                        self._write_json(
                            conn,
                            503,
                            {"error": "Control plane connection capacity exceeded"},
                            deadline=monotonic() + 2.0,
                        )
                    except OSError:
                        pass
                continue
            try:
                worker = threading.Thread(
                    target=self._handle_connection_bounded,
                    args=(conn, expected_uid),
                    daemon=True,
                )
                worker.start()
            except BaseException:
                self._conn_sem.release()
                try:
                    conn.close()
                except OSError:
                    pass
                raise

    def _handle_connection_bounded(
        self, conn: socket.socket, expected_uid: int
    ) -> None:
        try:
            self._handle_connection(conn, expected_uid)
        finally:
            self._conn_sem.release()

    def _handle_connection(self, conn: socket.socket, expected_uid: int) -> None:
        with conn:
            deadline = monotonic() + 15.0
            try:
                peer = extract_peer_credentials(conn)
                if peer.uid != expected_uid:
                    self._write_json(
                        conn, 403, {"error": "Peer UID rejected"}, deadline=deadline
                    )
                    return
                req = read_http_request(conn, deadline=deadline)
                self._dispatch_request(conn, req, peer.pid, deadline=deadline)
            except IpcRefused as exc:
                try:
                    self._write_json(conn, 400, {"error": str(exc)}, deadline=deadline)
                except OSError:
                    pass
            except Exception as exc:  # noqa: BLE001
                safe_err = scrub_log_text(str(exc))[:200]
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "control_plane_request_internal_error",
                    company_id=self._company_id,
                    error_type=type(exc).__name__,
                    error=safe_err,
                )
                try:
                    self._write_json(conn, 500, {"error": safe_err}, deadline=deadline)
                except OSError:
                    pass

    def _write_json(
        self,
        conn: socket.socket,
        status: int,
        payload: Mapping[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> None:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        headers = {"X-Sourdough-Company-Id": self._company_id}
        if extra_headers:
            headers.update(extra_headers)
        write_http_response(
            conn,
            status,
            body=body,
            content_type="application/json",
            extra_headers=headers,
            deadline=deadline,
        )

    def _resolve_board_actor(self, req: HttpRequest) -> CallerPrincipal:
        requested = (req.headers.get("x-sourdough-principal") or "").strip()
        with scoped_reader(self._store_path) as rconn:
            boards = access.list_principals(
                rconn, self._company_id, kind="board", status="active"
            )
        if not boards:
            raise DomainRefused("No active Board principal exists")
        chosen = str(boards[0]["principal_id"])
        if requested and any(str(b["principal_id"]) == requested for b in boards):
            chosen = requested
        return CallerPrincipal(
            company_id=self._company_id,
            principal_id=chosen,
            kind="board",
        )

    def _dispatch_request(
        self,
        conn: socket.socket,
        req: HttpRequest,
        peer_pid: int,
        *,
        deadline: float,
    ) -> None:
        parsed = urlsplit(req.target)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)

        if req.method == "GET" and path == "/v1/meta":
            health = self._health_provider() if self._health_provider else None
            principal = req.headers.get("x-sourdough-principal")
            with scoped_reader(self._store_path) as rconn:
                meta = projections.build_meta_payload(
                    rconn,
                    self._company_id,
                    store_key=self._store_key,
                    incarnation_id=self._incarnation_id,
                    daemon_pid=os.getpid(),
                    principal_id=principal,
                    resident_health=health,
                    artifact_dir=self._store_path.parent / "artifacts",
                )
            self._write_json(conn, 200, meta, deadline=deadline)
            return

        if req.method == "GET" and path == "/v1/events":
            try:
                after_seq = int((qs.get("after_seq") or ["0"])[0])
                limit = min(
                    MAX_EVENTS_BATCH, max(1, int((qs.get("limit") or ["100"])[0]))
                )
                wait_ms = min(10_000, max(0, int((qs.get("wait_ms") or ["0"])[0])))
            except ValueError:
                self._write_json(
                    conn,
                    400,
                    {"error": "after_seq, limit, and wait_ms must be valid integers"},
                    deadline=deadline,
                )
                return
            wait_until = monotonic() + wait_ms / 1000.0
            ev_rows: list[dict[str, Any]] = []
            while True:
                with scoped_reader(self._store_path) as rconn:
                    ev_rows = events.list_events_after(
                        rconn, self._company_id, after_seq=after_seq, limit=limit
                    )
                if ev_rows or monotonic() >= wait_until or self._stop.is_set():
                    break
                sleep(0.1)
            lines = [
                json.dumps(
                    {
                        "event_seq": int(ev["seq"]),
                        "company_id": self._company_id,
                        "domain": str(ev["producer_domain"]),
                        "entity_type": str(ev["topic"]).split(":", 1)[0],
                        "entity_id": str(ev["resource_ref"] or ev["event_id"]),
                        "event_type": str(ev["topic"]),
                        "recorded_at_ns": int(ev["occurred_at_ns"]),
                        "payload": ev["payload"],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                for ev in ev_rows
            ]
            body = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
            write_http_response(
                conn,
                200,
                body=body,
                content_type="application/x-ndjson",
                extra_headers={"X-Sourdough-Company-Id": self._company_id},
                deadline=deadline,
            )
            return

        if req.method == "GET" and path.startswith("/v1/projections/"):
            self._handle_projection(
                conn, path[len("/v1/projections/") :], qs, req, deadline
            )
            return

        if req.method == "POST" and path == "/v1/commands":
            self._handle_submit_command(conn, req, peer_pid, deadline)
            return

        if req.method == "GET" and path.startswith("/v1/commands/"):
            raw_cid = path[len("/v1/commands/") :]
            cid = valid_path_segment(raw_cid)
            if not cid:
                self._write_json(
                    conn, 400, {"error": "Invalid command_id"}, deadline=deadline
                )
                return
            self._handle_command_receipt(conn, cid, deadline)
            return

        self._write_json(conn, 404, {"error": "Endpoint not found"}, deadline=deadline)

    def _handle_projection(
        self,
        conn: socket.socket,
        tail: str,
        qs: dict[str, list[str]],
        req: HttpRequest,
        deadline: float,
    ) -> None:
        parts = [p for p in tail.split("/") if p]
        if not parts:
            self._write_json(
                conn, 404, {"error": "Projection name required"}, deadline=deadline
            )
            return

        try:
            if parts[0] == "extensions" and len(parts) == 3:
                dname = valid_path_segment(parts[1])
                pid = valid_path_segment(parts[2])
                if not dname or not pid:
                    self._write_json(
                        conn,
                        400,
                        {"error": "Invalid extension path"},
                        deadline=deadline,
                    )
                    return
                params = {k: v[0] for k, v in qs.items() if v}
                payload = projections.build_extension_projection(
                    self._gateway, self._company_id, dname, pid, params
                )
            else:
                name = parts[0]
                with scoped_reader(self._store_path) as rconn:
                    live_shifts = (
                        self._active_shifts_provider()
                        if self._active_shifts_provider is not None
                        else ()
                    )
                    if name == "agents-graph":
                        payload = projections.build_agents_graph_projection(
                            rconn,
                            self._company_id,
                            store_dir=self._store_path.parent,
                            active_shifts=live_shifts,
                        )
                    elif name in ("agent-detail", "agents"):
                        agent_id = (
                            valid_path_segment(parts[1])
                            if len(parts) == 2
                            else (qs.get("agent_id") or [""])[0]
                        )
                        if not agent_id:
                            self._write_json(
                                conn,
                                400,
                                {"error": "agent_id is required"},
                                deadline=deadline,
                            )
                            return
                        payload = projections.build_agent_detail_projection(
                            rconn,
                            self._company_id,
                            agent_id,
                            store_dir=self._store_path.parent,
                            active_shifts=live_shifts,
                        )
                    elif name == "agent-desk":
                        agent_id = (
                            valid_path_segment(parts[1])
                            if len(parts) == 2
                            else (qs.get("agent_id") or [""])[0]
                        )
                        if not agent_id:
                            self._write_json(
                                conn,
                                400,
                                {"error": "agent_id is required"},
                                deadline=deadline,
                            )
                            return
                        file_path = (qs.get("path") or [None])[0]
                        commit_sha = (qs.get("commit") or [None])[0]
                        payload = projections.build_agent_desk_projection(
                            rconn,
                            self._company_id,
                            agent_id,
                            store_dir=self._store_path.parent,
                            vault=self._gateway.vault,
                            file_path=file_path,
                            commit_sha=commit_sha,
                        )
                    elif name == "messages":
                        payload = projections.build_messages_projection(
                            rconn, self._company_id
                        )
                    elif name == "approvals":
                        payload = projections.build_approvals_projection(
                            rconn, self._company_id
                        )
                    elif name == "finance":
                        payload = projections.build_finance_projection(
                            rconn, self._company_id
                        )
                    elif name == "org":
                        payload = projections.build_org_projection(
                            rconn,
                            self._company_id,
                            artifact_dir=self._store_path.parent / "artifacts",
                            store_dir=self._store_path.parent,
                        )
                    elif name in ("pauses", "restrictions"):
                        payload = projections.build_pauses_projection(
                            rconn, self._company_id
                        )
                    elif name == "system-audit":
                        payload = projections.build_audit_projection(
                            rconn, self._company_id
                        )
                    elif name == "system-safety":
                        payload = projections.build_safety_projection(
                            rconn,
                            self._company_id,
                            store_path=self._store_path,
                        )
                    else:
                        self._write_json(
                            conn,
                            404,
                            {"error": f"Unknown projection: {name}"},
                            deadline=deadline,
                        )
                        return
        except DomainRefused as exc:
            self._write_json(conn, 404, {"error": str(exc)}, deadline=deadline)
            return

        # Compute ETag ignoring volatile as_of_ns so 304 Not Modified works cleanly.
        stable_copy = {k: v for k, v in payload.items() if k != "as_of_ns"}
        etag = f'"{sha256(json.dumps(stable_copy, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]}"'
        inm = (req.headers.get("if-none-match") or "").strip()
        if inm and inm == etag:
            write_http_response(
                conn,
                304,
                body=b"",
                extra_headers={
                    "ETag": etag,
                    "X-Sourdough-Company-Id": self._company_id,
                },
                deadline=deadline,
            )
            return

        self._write_json(
            conn,
            200,
            payload,
            extra_headers={
                "ETag": etag,
                "X-Sourdough-Event-Seq": str(payload.get("event_seq", 0)),
            },
            deadline=deadline,
        )

    def _handle_submit_command(
        self,
        conn: socket.socket,
        req: HttpRequest,
        peer_pid: int,
        deadline: float,
    ) -> None:
        try:
            body = json.loads(req.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._write_json(
                conn, 400, {"error": "Invalid JSON command body"}, deadline=deadline
            )
            return
        if not isinstance(body, dict):
            self._write_json(
                conn,
                400,
                {"error": "Command body must be an object"},
                deadline=deadline,
            )
            return

        cmd_type = str(body.get("command_type") or "").strip()
        cmd_id = str(
            body.get("command_id")
            or req.headers.get("idempotency-key")
            or f"cmd-{uuid4().hex[:12]}"
        ).strip()
        raw_payload = body.get("payload")
        args = dict(raw_payload) if isinstance(raw_payload, dict) else {}
        preconditions = body.get("preconditions")
        if isinstance(preconditions, dict):
            for k, v in preconditions.items():
                args.setdefault(k, v)

        gw_action = _COMMAND_TO_GATEWAY_ACTION.get(cmd_type)
        if gw_action is None:
            self._write_json(
                conn,
                400,
                {
                    "status": "found",
                    "company_id": self._company_id,
                    "command_id": cmd_id,
                    "command_type": cmd_type,
                    "state": "denied",
                    "denial_code": "unsupported_command",
                    "error": f"Unsupported or prohibited command: {cmd_type}",
                },
                deadline=deadline,
            )
            return

        if cmd_type == "company.emergency_shutdown":
            args["scope_ref"] = "company:all"
            args["cause_category"] = "emergency_shutdown"
            args.setdefault("reason", "Board emergency shutdown")
        elif cmd_type == "company.pause":
            args.setdefault("scope_ref", "company:all")
            args.setdefault("cause_category", "board_pause")
            args.setdefault("reason", "Board pause")
        elif cmd_type == "company.resume":
            if "restriction_id" in args and "pause_id" not in args:
                args["pause_id"] = args["restriction_id"]
            if "restriction_revision" in args and "expected_revision" not in args:
                args["expected_revision"] = args["restriction_revision"]
        elif cmd_type == "approval.decide":
            if "question_id" in args and "approval_id" not in args:
                args["approval_id"] = args["question_id"]
            if "choice" in args and "decision" not in args:
                args["decision"] = args["choice"]
            if "revision" in args and "expected_revision" not in args:
                args["expected_revision"] = args["revision"]

        try:
            actor = self._resolve_board_actor(req)
        except DomainRefused as exc:
            self._write_json(conn, 503, {"error": str(exc)}, deadline=deadline)
            return
        resp = self._gateway.call(actor, gw_action, args, call_id=cmd_id)

        if resp.ok and cmd_type == "company.emergency_shutdown":
            if self._on_emergency_shutdown is not None:
                threading.Thread(
                    target=self._on_emergency_shutdown, daemon=True
                ).start()
        elif resp.ok and self._on_command_applied is not None:
            try:
                self._on_command_applied()
            except Exception:  # noqa: BLE001
                pass

        receipt = {
            "status": "found",
            "company_id": self._company_id,
            "command_id": cmd_id,
            "command_type": cmd_type,
            "state": "applied" if resp.ok else "denied",
            "disposition": resp.code,
            "denial_code": None if resp.ok else resp.code,
            "recorded_at_ns": time_ns(),
            "peer_pid": peer_pid,
            "result": dict(resp.data) if resp.data is not None else {},
            "error": resp.error_message,
        }
        status_code = (
            200
            if resp.ok
            else (403 if resp.code in ("policy_denied", "paused") else 409)
        )
        self._write_json(conn, status_code, receipt, deadline=deadline)

    def _handle_command_receipt(
        self, conn: socket.socket, command_id: str, deadline: float
    ) -> None:
        with scoped_reader(self._store_path) as rconn:
            row = rconn.execute(
                """SELECT g.call_id, g.action, g.decision, g.effect_state,
                          g.response_redacted_json, g.error_code, g.updated_at_ns
                     FROM gateway_call g
                     JOIN principal p
                       ON p.company_id = g.company_id AND p.principal_id = g.actor_id
                    WHERE g.company_id = ?
                      AND g.call_id = ?
                      AND p.kind = 'board'
                      AND (
                          g.action NOT LIKE 'desk.%'
                          OR g.action = 'desk.rollback_memory'
                      )""",
                (self._company_id, command_id),
            ).fetchone()
        if row is None:
            self._write_json(
                conn,
                404,
                {
                    "status": "not_found",
                    "company_id": self._company_id,
                    "command_id": command_id,
                },
                deadline=deadline,
            )
            return
        effect_state = str(row["effect_state"] or "none")
        if effect_state in ("prepared", "dispatch_started", "outcome_unknown"):
            self._write_json(
                conn,
                200,
                {
                    "status": "found",
                    "company_id": self._company_id,
                    "command_id": command_id,
                    "command_type": str(row["action"]),
                    "state": "accepted",
                    "disposition": effect_state,
                    "denial_code": row["error_code"],
                    "recorded_at_ns": int(row["updated_at_ns"]),
                    "result": {},
                },
                deadline=deadline,
            )
            return
        raw = json.loads(row["response_redacted_json"] or "{}")
        ok = bool(raw.get("ok"))
        self._write_json(
            conn,
            200,
            {
                "status": "found",
                "company_id": self._company_id,
                "command_id": command_id,
                "command_type": str(row["action"]),
                "state": "applied" if ok else "denied",
                "disposition": str(raw.get("code") or row["decision"]),
                "denial_code": row["error_code"],
                "recorded_at_ns": int(row["updated_at_ns"]),
                "result": raw.get("data") or {},
            },
            deadline=deadline,
        )


__all__ = ["CompanyDaemon"]
