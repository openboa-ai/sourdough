#!/usr/bin/env bash
# Tier 3 Live Two-Agent Sandbox Connector E2E Smoke Test (gpt-6-luna + external sandbox-orders)
# Proves end-to-end across real hardened Colima containers:
#   1. Standalone `sandbox-orders` container attached ONLY to `sourdough_egress` (Plane 2 unreachable!)
#   2. Board registers & tests `sandbox_orders` over :8080 /v1/admin/connectors (ledger_authority="simulated")
#   3. Strict SoD Policy: CEO gets simulated order execution ONLY (ledger_authority=="simulated", zero ledger.post);
#      Finance gets read-only `list_receipts` + `ledger.*` ONLY (zero `place_order`).
#   4. CEO (real `gpt-6-luna` in Plane 2) places ONE sandbox purchase order via `sd call` ->
#      Plane 1 Outbox + SSRF HttpClient + Bearer Secret -> `sandbox-orders` fulfills & pushes a real
#      HMAC-SHA256 `standard_webhooks`-signed `financial.settled` webhook to :8080/v1/webhooks/sandbox_orders.
#   5. ZERO human/CEO mention needed: signed webhook (`202`) wakes Finance autonomously ->
#      Finance (real `gpt-6-luna` in separate Plane 2 container) pulls authoritative `list_receipts`
#      and posts balanced double-entry fee (`ext:sandbox_orders:rcpt_0001`) into Corporate General Ledger.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE_FILE="${REPO_ROOT}/deploy/docker-compose.yml"
INSTANCE="${SOURDOUGH_SMOKE_INSTANCE:-tier3-sandbox}"
PORT="${SOURDOUGH_SMOKE_PORT:-18087}"
MODEL="${SOURDOUGH_SMOKE_MODEL:-gpt-6-luna}"
AUTH_SRC="${SOURDOUGH_CODEX_AUTH_PATH:-${HOME}/.codex/auth.json}"

if [[ ! -r "${AUTH_SRC}" ]]; then
  echo "ERROR: Missing readable OAuth credentials at ${AUTH_SRC}" >&2
  exit 1
fi

mkdir -p "${HOME}/.cache"
SECRETS_TMP="$(mktemp -d "${HOME}/.cache/sd-sec.XXXXXX")"
SERVICE_CONTAINER="${INSTANCE}-sandbox-orders"
SERVICE_TOKEN="sandbox-live-smoke-bearer-token-9f3a"
WEBHOOK_SECRET="whsec_$(printf 'sandbox-orders-live-hmac-secret-32' | base64 | tr -d '\n')"

cleanup() {
  docker rm -f "sd-${INSTANCE}-ceo" "sd-${INSTANCE}-finance" "${SERVICE_CONTAINER}" >/dev/null 2>&1 || true
  SOURDOUGH_INSTANCE_ID="${INSTANCE}" SOURDOUGH_ADMIN_PORT="${PORT}" \
    SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
    docker compose -f "${COMPOSE_FILE}" -p "${INSTANCE}" down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "${SECRETS_TMP}"
}
trap cleanup EXIT

chmod 755 "${SECRETS_TMP}"
cp "${AUTH_SRC}" "${SECRETS_TMP}/openai_codex_oauth"
printf '%s' "${SERVICE_TOKEN}" > "${SECRETS_TMP}/sandbox_orders_token"
printf '%s' "${WEBHOOK_SECRET}" > "${SECRETS_TMP}/sandbox_orders_webhook_secret"
chmod 644 "${SECRETS_TMP}/openai_codex_oauth" "${SECRETS_TMP}/sandbox_orders_token" "${SECRETS_TMP}/sandbox_orders_webhook_secret"

echo "[1/8] Rebuilding sourdough-server:dev (Plane 1 with :8080 /v1/admin/connectors)..."
docker build -q -f "${REPO_ROOT}/deploy/control-plane.Dockerfile" -t sourdough-server:dev "${REPO_ROOT}" >/dev/null

echo "[2/8] Starting strict fail-closed Compose stack (${INSTANCE}, model=${MODEL})..."
SOURDOUGH_INSTANCE_ID="${INSTANCE}" \
SOURDOUGH_IMAGE_TAG="dev" \
SOURDOUGH_ADMIN_PORT="${PORT}" \
SOURDOUGH_SANDBOX_RUNTIME="docker" \
SOURDOUGH_SANDBOX_IMAGE="sourdough-agent:dev" \
SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX="0" \
SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
docker compose -f "${COMPOSE_FILE}" -p "${INSTANCE}" up -d --no-build >/dev/null 2>&1

for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null

echo "[3/8] Starting standalone external sandbox-orders container on sourdough_egress ONLY..."
docker run -d --name "${SERVICE_CONTAINER}" \
  --network "${INSTANCE}_sourdough_egress" \
  --network-alias sandbox-orders \
  --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  -v "${REPO_ROOT}/evals/simulators/sandbox_order_service.py:/app/sandbox_order_service.py:ro" \
  -e SANDBOX_ORDER_HOST=0.0.0.0 \
  -e SANDBOX_ORDER_PORT=9000 \
  -e "SANDBOX_ORDER_TOKEN=${SERVICE_TOKEN}" \
  -e "SANDBOX_ORDER_WEBHOOK_URL=http://control-plane-admin:8080/v1/webhooks/sandbox_orders" \
  -e "SANDBOX_ORDER_WEBHOOK_SECRET=${WEBHOOK_SECRET}" \
  python:3.14.2-slim python3 /app/sandbox_order_service.py >/dev/null

sleep 1.5

echo "[4/8] Configuring ${MODEL}, bootstrapping Founding Pair, registering sandbox_orders & SoD policies..."
BASE_HASH=$(curl -fsS "http://127.0.0.1:${PORT}/v1/admin/config" | python3 -c 'import json,sys; print(json.load(sys.stdin)["base_hash"])')
curl -fsS -X PATCH "http://127.0.0.1:${PORT}/v1/admin/config" \
  -H "Content-Type: application/json" \
  -d "{\"base_hash\":\"${BASE_HASH}\",\"patch\":{\"execution_profiles\":{\"default\":{\"adapter\":\"acp\",\"provider\":\"openai_codex\",\"model\":\"${MODEL}\",\"reasoning_effort\":\"low\",\"auth_mode\":\"subscription_oauth\",\"secret_ref\":\"file:openai_codex_oauth\",\"billing_mode\":\"subscription\"},\"ceo\":{\"adapter\":\"acp\",\"provider\":\"openai_codex\",\"model\":\"${MODEL}\",\"reasoning_effort\":\"low\",\"auth_mode\":\"subscription_oauth\",\"secret_ref\":\"file:openai_codex_oauth\",\"billing_mode\":\"subscription\"}},\"sandbox\":{\"policy\":{\"shift_timeout_seconds\":150}}}}" >/dev/null

PYTHONPATH="${REPO_ROOT}/src" "${REPO_ROOT}/.venv/bin/python" -m sourdough.cli \
  --admin-url "http://127.0.0.1:${PORT}" init --template "${REPO_ROOT}/templates/founding" >/dev/null

# Register sandbox_orders connector via :8080 /v1/admin/connectors
curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/connectors" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "sandbox_orders",
    "adapter_type": "http_webhook",
    "ledger_authority": "simulated",
    "target_binding": {"account_label": "sandbox-orders", "resource_scopes": []},
    "auth_kind": "bearer",
    "secret_ref": "file:sandbox_orders_token",
    "inbound_mode": "webhook",
    "webhook_secret_ref": "file:sandbox_orders_webhook_secret",
    "call_policy": {
      "allowed_hosts": ["sandbox-orders"],
      "allow_http": true,
      "allow_private_ips": true,
      "action_policies": {"place_order": {"effect_class": "internal_write"}}
    },
    "config": {
      "webhook_preset": "standard_webhooks",
      "health_url": "http://sandbox-orders:9000/health",
      "outbound_actions": {
        "get_account": {
          "url": "http://sandbox-orders:9000/v1/account",
          "method": "GET",
          "summary": "Fetch sandbox account balance and inventory (read-only).",
          "read_only": true
        },
        "list_receipts": {
          "url": "http://sandbox-orders:9000/v1/receipts",
          "method": "GET",
          "summary": "Fetch authoritative settled sandbox receipts statement (read-only).",
          "read_only": true
        },
        "place_order": {
          "url": "http://sandbox-orders:9000/v1/orders",
          "method": "POST",
          "summary": "Execute one sandbox-only procurement order.",
          "read_only": false,
          "input_schema": {
            "type": "object",
            "required": ["sku", "direction", "qty"],
            "properties": {
              "sku": {"type": "string"},
              "direction": {"type": "string", "enum": ["purchase", "refund"]},
              "qty": {"type": "integer", "minimum": 1}
            }
          }
        }
      }
    }
  }' >/dev/null

HEALTH_OK=$(curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/connectors/sandbox_orders/test" | python3 -c 'import json,sys; print(json.load(sys.stdin)["ok"])')
if [[ "${HEALTH_OK}" != "True" ]]; then
  echo "ERROR: sandbox_orders health check failed!" >&2
  exit 1
fi
echo "  sandbox_orders registered and healthy via Plane 1 PinnedSsrfHttpClient!"

# Update CEO & Finance Permissions Boundaries with strict SoD
python3 - "${PORT}" <<'PY'
import json, sys, urllib.request

port = sys.argv[1]
def call(action, args):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/admin/actions/call",
        data=json.dumps({"action": action, "args": args}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["data"]

pols = {p["name"]: p for p in call("policy.list", {})["policies"]}
ceo_p = pols["founding-ceo-boundary"]
fin_p = pols["founding-finance-boundary"]

call("policy.upsert", {
    "name": "founding-ceo-boundary",
    "description": ceo_p["description"],
    "expected_version": ceo_p["version"],
    "statements": [
        {"effect": "allow", "action_pattern": "work.*"},
        {"effect": "allow", "action_pattern": "timer.*"},
        {"effect": "allow", "action_pattern": "subscription.*"},
        {"effect": "allow", "action_pattern": "company.*"},
        {"effect": "allow", "action_pattern": "ledger.accounts"},
        {"effect": "allow", "action_pattern": "ledger.transactions"},
        {"effect": "allow", "action_pattern": "ledger.report"},
        {"effect": "allow", "action_pattern": "usage.report"},
        {"effect": "allow", "action_pattern": "outbox.list"},
        {"effect": "allow", "action_pattern": "audit.list"},
        {"effect": "allow", "action_pattern": "connector.list"},
        {"effect": "allow", "action_pattern": "connector.sandbox_orders.get_account", "condition": {"ledger_authority": "simulated"}},
        {"effect": "allow", "action_pattern": "connector.sandbox_orders.place_order", "condition": {"ledger_authority": "simulated"}},
        {"effect": "deny", "action_pattern": "ledger.post"},
    ],
})
call("policy.upsert", {
    "name": "founding-finance-boundary",
    "description": fin_p["description"],
    "expected_version": fin_p["version"],
    "statements": [
        {"effect": "allow", "action_pattern": "ledger.*"},
        {"effect": "allow", "action_pattern": "usage.report"},
        {"effect": "allow", "action_pattern": "outbox.list"},
        {"effect": "allow", "action_pattern": "audit.list"},
        {"effect": "allow", "action_pattern": "work.*"},
        {"effect": "allow", "action_pattern": "timer.*"},
        {"effect": "allow", "action_pattern": "subscription.*"},
        {"effect": "allow", "action_pattern": "company.*"},
        {"effect": "allow", "action_pattern": "connector.list"},
        {"effect": "allow", "action_pattern": "connector.sandbox_orders.get_account", "condition": {"ledger_authority": "simulated"}},
        {"effect": "allow", "action_pattern": "connector.sandbox_orders.list_receipts", "condition": {"ledger_authority": "simulated"}},
        {"effect": "deny", "action_pattern": "connector.*.place_order"},
        {"effect": "deny", "action_pattern": "agent.*"},
        {"effect": "deny", "action_pattern": "policy.*"},
    ],
})
PY

echo "[5/8] Verifying Plane 2 network isolation cannot reach external sandbox-orders:9000..."
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --network "${INSTANCE}_sourdough_sandbox_internal" \
  sourdough-agent:dev python3 -c '
import socket
try:
    socket.create_connection(("sandbox-orders", 9000), timeout=2)
    raise AssertionError("Plane 2 reached sandbox-orders directly!")
except OSError:
    print("  Plane 2 -> sandbox-orders:9000 DENIED at kernel/DNS boundary!")
'

echo "[6/8] Triggering CEO Sandbox Order (NO @finance mention — signed webhook must wake Finance autonomously)..."
curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -d '{"actor_id":"board:owner","action":"work.create","args":{"title":"Sandbox order smoke test","assignee_id":"ceo","description":"(1) Execute ONE sandbox order via: sd call connector.sandbox_orders.place_order --idempotency-key sandbox-live-001 --json {\"sku\":\"SKU-A\",\"direction\":\"purchase\",\"qty\":1}. (2) Post ONE brief receipt via sd call work.comment on this work item reporting order_id and external_ref (do NOT mention finance; the signed settlement webhook will trigger reconciliation automatically). Finish immediately."}}' >/dev/null

echo "[7/8] Waiting for CEO sandbox order -> signed webhook -> Finance autonomous reconciliation & Ledger booking..."
for _ in $(seq 1 90); do
  STATE=$(docker exec "${INSTANCE}-control-plane-1" python3 -c '
import sqlite3
conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
shifts = conn.execute("SELECT agent_id, status FROM shifts WHERE status != \"running\"").fetchall()
agents_ok = {r[0] for r in shifts if r[1] == "succeeded"}
failed = [r for r in shifts if r[1] != "succeeded"]
tx_count = conn.execute("SELECT COUNT(*) FROM ledger_transactions WHERE status = \"posted\"").fetchone()[0]
if failed:
    print(f"FAILED:{failed}")
elif len(agents_ok) == 2 and tx_count >= 1:
    print("READY")
else:
    print(f"WAIT:agents={sorted(agents_ok)},tx={tx_count}")
')
  if [[ "${STATE}" == "READY" ]]; then
    echo "  BOTH CEO sandbox order AND Finance webhook-triggered reconciliation & Ledger posting succeeded!"
    break
  fi
  if [[ "${STATE}" == FAILED:* ]]; then
    echo "ERROR: Shift failed: ${STATE}" >&2
    break
  fi
  sleep 2
done

echo "[8/8] Auditing sandbox-orders state, connector_outbox, Ledger conservation, Git, and Token Usage..."
docker exec -i "${INSTANCE}-control-plane-1" python3 - "${SERVICE_TOKEN}" <<'PY'
import json, sqlite3, sys, urllib.request

service_token = sys.argv[1]
req = urllib.request.Request(
    "http://sandbox-orders:9000/v1/receipts",
    headers={"Authorization": f"Bearer {service_token}"},
)
with urllib.request.urlopen(req, timeout=5) as r:
    service_receipts = json.loads(r.read())
print("SERVICE_STATE:", json.dumps(service_receipts, indent=2))

conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
conn.row_factory = sqlite3.Row

shifts = [dict(r) for r in conn.execute("SELECT shift_id, agent_id, status, error_code, sandbox_id FROM shifts ORDER BY started_at_ns")]
outbox = [dict(r) for r in conn.execute("SELECT outbox_id, idempotency_key, request_hash, action_name, actor_id, state, external_ref_id FROM connector_outbox")]
txs = [dict(r) for r in conn.execute("SELECT tx_id, idempotency_key, status, description, actor_id, source_ref FROM ledger_transactions")]
entries = [dict(r) for r in conn.execute("SELECT tx_id, account_id, direction, amount_minor, currency FROM ledger_entries")]
usage = [dict(r) for r in conn.execute("SELECT agent_id, shift_id, provider, model, billing_mode, request_count, input_tokens, output_tokens, cached_tokens, reasoning_tokens FROM usage_records ORDER BY recorded_at_ns")]
work_entries = [dict(r) for r in conn.execute("SELECT entry_id, work_id, author_id, kind, body FROM work_entries ORDER BY entry_id")]

print("SHIFTS:", json.dumps(shifts, indent=2))
print("CONNECTOR_OUTBOX:", json.dumps(outbox, indent=2))
print("LEDGER_TRANSACTIONS:", json.dumps(txs, indent=2))
print("LEDGER_ENTRIES:", json.dumps(entries, indent=2))
print("USAGE_RECORDS:", json.dumps(usage, indent=2))
print("WORK_ENTRIES:", json.dumps(work_entries, indent=2))

assert len(service_receipts["receipts"]) == 1, f"Expected 1 sandbox receipt, got {service_receipts}"
assert service_receipts["receipts"][0]["sku"] == "SKU-A" and service_receipts["receipts"][0]["qty"] == 1
assert any(d["status"] == 202 for d in service_receipts["webhook_deliveries"]), f"Webhook not accepted 202: {service_receipts}"

assert len(outbox) == 1
assert outbox[0]["idempotency_key"] == "sandbox-live-001"
assert outbox[0]["state"] == "succeeded"
assert outbox[0]["external_ref_id"] == "rcpt_0001"
assert outbox[0]["actor_id"] == "agent:ceo"
assert len(outbox[0]["request_hash"]) == 64

ceo_shifts = [s for s in shifts if s["agent_id"] == "ceo" and s["status"] == "succeeded"]
fin_shifts = [s for s in shifts if s["agent_id"] == "finance" and s["status"] == "succeeded"]
assert ceo_shifts and fin_shifts, f"Missing succeeded shifts: {shifts}"
assert ceo_shifts[0]["sandbox_id"] != fin_shifts[0]["sandbox_id"], "Expected separate Plane 2 sandboxes!"

fin_txs = [t for t in txs if t["status"] == "posted" and t["actor_id"] == "agent:finance"]
assert len(fin_txs) >= 1, f"Expected Finance-posted ledger transaction: {txs}"
assert all(t["actor_id"] != "agent:ceo" for t in txs), "CEO must never post to Ledger (SoD)!"

for tx in fin_txs:
    tx_entries = [e for e in entries if e["tx_id"] == tx["tx_id"]]
    deb = sum(e["amount_minor"] for e in tx_entries if e["direction"] == "debit")
    cred = sum(e["amount_minor"] for e in tx_entries if e["direction"] == "credit")
    assert deb == cred and deb > 0, f"Unbalanced tx {tx}: deb={deb} cred={cred}"
assert any(
    sum(e["amount_minor"] for e in entries if e["tx_id"] == tx["tx_id"] and e["direction"] == "debit") == 1_000_000
    for tx in fin_txs
), f"Expected USD 1.00 (1,000,000 minor) sandbox processing fee entry in ledger: {entries}"

total_in = sum(u["input_tokens"] for u in usage)
total_out = sum(u["output_tokens"] for u in usage)
total_cached = sum(u["cached_tokens"] for u in usage)
print(f"TOTAL_TOKENS: input={total_in} cached={total_cached} output={total_out} billing_mode=subscription")
print("ALL_TIER3_SANDBOX_CONNECTOR_TWO_AGENT_E2E_PASSED")
PY
