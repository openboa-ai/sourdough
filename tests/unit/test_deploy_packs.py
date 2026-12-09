"""Deterministic validation suite for Phase 4 local, Kubernetes & Edge deployment packs."""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

from sourdough.foundation.config import RuntimeConfig

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY_ROOT = REPO_ROOT / "deploy"
K8S_ROOT = DEPLOY_ROOT / "cloud" / "k8s"
EDGE_ROOT = DEPLOY_ROOT / "cloud" / "edge"

_JSONC_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')


def _strip_jsonc_comments(text: str) -> str:
    """Remove // and /* */ comments outside double-quoted JSON strings."""
    return _JSONC_TOKEN_RE.sub(
        lambda m: m.group(0) if m.group(0).startswith('"') else "",
        text,
    )


def _split_yaml_docs(text: str) -> list[str]:
    docs = [chunk.strip() for chunk in re.split(r"(?m)^---\s*$", text)]
    return [d for d in docs if d and not all(ln.strip().startswith("#") for ln in d.splitlines())]


def test_deploy_index_and_compose_isolation_invariants() -> None:
    """Verify deploy/README.md exists and docker-compose preserves strict Plane 1/2 isolation."""
    assert (DEPLOY_ROOT / "README.md").is_file()
    compose = (DEPLOY_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "\t" not in compose
    assert "sourdough_sandbox_internal:" in compose
    assert "internal: true" in compose
    assert "PRIVILEGED: 0" in compose
    assert "VOLUMES: 0" in compose
    assert "HOST: 0" in compose
    assert ":8080" in compose
    # :8000 MUST NEVER be published to host ports in docker-compose.yml.
    assert ':8000"' not in compose and ":8000'" not in compose


def test_k8s_kustomize_pack_structure_and_security_invariants() -> None:
    """Verify all K8s manifests parse structurally and enforce single-writer + hardened pods."""
    required_files = (
        "namespace.yaml",
        "configmap.yaml",
        "secrets-template.yaml",
        "postgres.yaml",
        "nats-jetstream.yaml",
        "control-plane-deployment.yaml",
        "control-plane-service.yaml",
        "agent-sandbox-networkpolicy.yaml",
        "kustomization.yaml",
        "README.md",
    )
    for fname in required_files:
        path = K8S_ROOT / fname
        assert path.is_file(), f"Missing K8s pack file: {fname}"
        text = path.read_text(encoding="utf-8")
        assert "\t" not in text, f"Tab indentation forbidden in {fname}"
        if fname.endswith(".yaml"):
            docs = _split_yaml_docs(text)
            assert docs, f"Expected >= 1 YAML document in {fname}"
            for doc in docs:
                assert re.search(r"(?m)^apiVersion:\s+\S+", doc), f"Missing apiVersion in {fname}"
                assert re.search(r"(?m)^kind:\s+\S+", doc), f"Missing kind in {fname}"

    kust = (K8S_ROOT / "kustomization.yaml").read_text(encoding="utf-8")
    for res in (
        "namespace.yaml",
        "configmap.yaml",
        "postgres.yaml",
        "nats-jetstream.yaml",
        "control-plane-deployment.yaml",
        "control-plane-service.yaml",
        "agent-sandbox-networkpolicy.yaml",
    ):
        assert f"- {res}" in kust

    # ConfigMap embedded config.json MUST validate strictly against RuntimeConfig (extra=forbid).
    cm_text = (K8S_ROOT / "configmap.yaml").read_text(encoding="utf-8")
    m = re.search(r"config\.json:\s*\|\n((?:    .*\n?)+)", cm_text)
    assert m is not None, "Expected embedded config.json in configmap.yaml"
    embedded_cfg: dict[str, Any] = json.loads(
        "\n".join(line[4:] for line in m.group(1).splitlines())
    )
    parsed = RuntimeConfig.model_validate(embedded_cfg)
    assert parsed.company.external_effect_policy.external_commit == "require_approval"
    assert parsed.company.external_effect_policy.financial_commit == "deny"
    assert parsed.events.transport == "nats"
    assert parsed.sandbox_proxy.bind_port == 8000
    assert parsed.admin_ingress.bind_port == 8080
    assert parsed.sandbox_proxy.advertised_url.startswith("https://")


def test_k8s_dual_listener_services_hardening_and_networkpolicy() -> None:
    """Verify :8000/:8080 split, single-writer Deployment, non-root hardening & NetworkPolicy."""
    dep = (K8S_ROOT / "control-plane-deployment.yaml").read_text(encoding="utf-8")
    assert "replicas: 1" in dep
    assert "type: Recreate" in dep
    assert "runAsNonRoot: true" in dep
    assert "runAsUser: 1000" in dep
    assert "readOnlyRootFilesystem: true" in dep
    assert "allowPrivilegeEscalation: false" in dep
    assert "- ALL" in dep
    assert "mountPath: /run/secrets" in dep
    assert "path: /healthz" in dep

    svc_docs = _split_yaml_docs(
        (K8S_ROOT / "control-plane-service.yaml").read_text(encoding="utf-8")
    )
    assert len(svc_docs) == 2
    sbx_svc = next(d for d in svc_docs if "name: control-plane-sandbox" in d)
    adm_svc = next(d for d in svc_docs if "name: control-plane-admin" in d)
    sbx_spec = sbx_svc.split("spec:", 1)[1]
    adm_spec = adm_svc.split("spec:", 1)[1]
    assert "port: 8000" in sbx_spec and "8080" not in sbx_spec
    assert "port: 8080" in adm_spec and "8000" not in adm_spec

    np_docs = _split_yaml_docs(
        (K8S_ROOT / "agent-sandbox-networkpolicy.yaml").read_text(encoding="utf-8")
    )
    assert len(np_docs) == 2
    sbx_np = next(d for d in np_docs if "name: agent-sandbox-default-deny" in d)
    assert "ingress: []" in sbx_np
    egress_ports = [
        int(p)
        for p in re.findall(r"(?m)^\s*-\s*protocol:\s*(?:TCP|UDP)\s*\n\s*port:\s*(\d+)", sbx_np)
    ]
    assert set(egress_ports) == {8000, 53}, f"Unexpected sandbox egress ports: {egress_ports}"
    assert "8080" not in sbx_np.split("spec:", 1)[1]
    assert "5432" not in sbx_np.split("spec:", 1)[1]
    assert "4222" not in sbx_np.split("spec:", 1)[1]

    secrets_tpl = (K8S_ROOT / "secrets-template.yaml").read_text(encoding="utf-8")
    assert "kind: ExternalSecret" in secrets_tpl
    assert "stringData:" not in secrets_tpl


def test_edge_durable_actor_pack_wrangler_and_worker_contract() -> None:
    """Verify wrangler.jsonc parses cleanly with DO SQLite, Queues, OTel & zero literal secrets."""
    for fname in ("wrangler.jsonc", "src/index.ts", "README.md"):
        assert (EDGE_ROOT / fname).is_file(), f"Missing Edge pack file: {fname}"

    raw_jsonc = (EDGE_ROOT / "wrangler.jsonc").read_text(encoding="utf-8")
    cfg: dict[str, Any] = json.loads(_strip_jsonc_comments(raw_jsonc))

    assert cfg["main"] == "src/index.ts"
    assert cfg["observability"]["enabled"] is True
    assert cfg["observability"]["traces"]["enabled"] is True

    do_classes = {b["class_name"] for b in cfg["durable_objects"]["bindings"]}
    assert "CompanyControlPlaneActor" in do_classes
    sqlite_classes = {cls for mig in cfg["migrations"] for cls in mig.get("new_sqlite_classes", [])}
    assert "CompanyControlPlaneActor" in sqlite_classes

    consumers = cfg["queues"]["consumers"]
    assert consumers and consumers[0]["dead_letter_queue"] == "sourdough-events-dlq"
    assert cfg["vars"]["SOURDOUGH_ALLOW_LIVE_CONNECTORS"] == "false"
    for key in cfg["vars"]:
        assert "SECRET" not in key and "TOKEN" not in key and "PASSWORD" not in key

    worker_ts = (EDGE_ROOT / "src" / "index.ts").read_text(encoding="utf-8")
    assert "export class CompanyControlPlaneActor extends DurableObject<Env>" in worker_ts
    assert "blockConcurrencyWhile" in worker_ts
    assert "async alarm()" in worker_ts
    assert "async queue(" in worker_ts
    assert "/v1/actions" in worker_ts
    assert "/v1/admin/" in worker_ts
    assert "SOURDOUGH_ADMIN_TOKEN" in worker_ts
