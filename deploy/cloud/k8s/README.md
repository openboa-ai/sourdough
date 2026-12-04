# Sourdough Kubernetes Deployment Pack (`deploy/cloud/k8s/`)

Declarative Kustomize base deploying one isolated Sourdough instance (`1 Instance = 1 Company`, `ADR-01`, `ADR-02`, `ADR-16`) with zero business-logic changes:

- **Plane 1 (`control-plane-deployment.yaml`):** Single-writer `sourdough-server` (`replicas: 1`, `strategy: Recreate`), non-root `1000:1000`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `RuntimeDefault` seccomp, PVC `/data`, and `/run/secrets/*` Secret mount.
- **Dual-Listener Proxy (`control-plane-service.yaml`):** Strictly separate `ClusterIP` Services for `:8000` (`control-plane-sandbox`, Plane 2 only) and `:8080` (`control-plane-admin`, Board Ingress & Webhooks only).
- **Plane 2 Isolation (`agent-sandbox-networkpolicy.yaml`):** Fail-closed `NetworkPolicy` allowing Plane 2 pods (`app.kubernetes.io/component: agent-sandbox`) egress ONLY to `control-plane` TCP `:8000` and `kube-dns` `:53`, denying `:8080`, PostgreSQL `:5432`, NATS `:4222`, and public internet egress.
- **Pluggable Ports:** PostgreSQL 17 (`Port 3: StateStore`), NATS JetStream (`Port 5: EventTransport`), External Secrets `/run/secrets/*` (`Port 4: SecretStore`), OpenShell Kubernetes driver / Agent Sandbox CRD (`Port 1: SandboxRuntime`), and Local bare or GitHub `RepoStore` (`Port 2`).

## Quick Start

1. Provision `sourdough-secrets` and `sourdough-db-credentials` using `secrets-template.yaml` (External Secrets Operator) or your cluster secret manager (never commit secret literals to Git).
2. Pin immutable OCI image digests (`@sha256:...`) in a per-company Kustomize overlay referencing this base and set a distinct `namespace` + `SOURDOUGH_INSTANCE_ID` per co-located company.
3. Apply the pack and verify readiness:

```sh
kubectl apply -k deploy/cloud/k8s
kubectl -n sourdough-main rollout status deployment/control-plane
kubectl -n sourdough-main port-forward svc/control-plane-admin 8080:8080
curl -fsS http://127.0.0.1:8080/healthz
```
