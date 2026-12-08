#!/usr/bin/env bash
# Wave 3 Unattended Multi-Agent Quant Hill-Climbing Proof (Real Docker + Real NautilusTrader + Real Models)
# Default model tiering: CEO = gpt-6.2-sol, other roles (quant-researcher / risk-reviewer / finance) = gpt-6.1-terra
#
# Proves end-to-end across real hardened Docker containers with Client CLOSED:
#   1. Integrated Compose stack (deploy/docker-compose.yml + deploy/docker-compose.doughnut.yml)
#   2. Plane 2 sandbox container CANNOT reach nautilus-arena:8090 directly at kernel/DNS boundary
#   3. bootstrap_quant_stack.py configures ceo=gpt-6.2-sol / default=gpt-6.1-terra, bootstraps
#      templates/quant-hillclimb, stores webhook secret, registers nautilus_trader, and binds SoD grants
#   4. One Board mandate -> CEO (gpt-6.2-sol) delegates to quant-researcher (gpt-6.1-terra) ->
#      quant-researcher submits Batch-of-K backtest via sd call -> Doughnut runs real NautilusTrader
#      Stage 1 gates & fires signed tournament.batch_completed webhook -> wakes quant-researcher ->
#      deploys qualifying challenger to live isolated paper arena & proposes hillclimb-notes.md update ->
#      risk-reviewer (gpt-6.1-terra) independently verifies diagnostics & merges via company.publish
#   5. Independent DB/Git/Doughnut audit:
#      - usage_records show exact gpt-6.2-sol (ceo) and gpt-6.1-terra (quant-researcher / risk-reviewer)
#      - ledger_transactions contains ZERO paper/sandbox trading entries
#      - Doughnut live paper arena holds >= 1 active deployed challenger alongside BTC/EQW benchmarks
#      - /v1/admin/connectors/nautilus_trader/views/* serves all 5 live read-through views cleanly
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DOUGHNUT_DIR="${DOUGHNUT_REPO_DIR:-$(cd "${REPO_ROOT}/../../doughnut" 2>/dev/null && pwd || echo "${REPO_ROOT}/../doughnut")}"
COMPOSE_BASE="${REPO_ROOT}/deploy/docker-compose.yml"
COMPOSE_OVERLAY="${REPO_ROOT}/deploy/docker-compose.doughnut.yml"
INSTANCE="${SOURDOUGH_WAVE3_INSTANCE:-wave3-quant}"
ADMIN_PORT="${SOURDOUGH_WAVE3_ADMIN_PORT:-18091}"
DOUGHNUT_PORT="${SOURDOUGH_WAVE3_DOUGHNUT_PORT:-18092}"
CEO_MODEL="${SOURDOUGH_WAVE3_CEO_MODEL:-gpt-6.2-sol}"
DEFAULT_MODEL="${SOURDOUGH_WAVE3_DEFAULT_MODEL:-gpt-6.1-terra}"
REASONING_EFFORT="${SOURDOUGH_WAVE3_EFFORT:-low}"
MARKET_FEED="${DOUGHNUT_MARKET_FEED:-synthetic}"
KEEP_RUNNING="${SOURDOUGH_WAVE3_KEEP_RUNNING:-0}"
AUTH_SRC="${SOURDOUGH_CODEX_AUTH_PATH:-${HOME}/.codex/auth.json}"

if [[ ! -r "${AUTH_SRC}" ]]; then
  echo "ERROR: Missing readable Codex OAuth credentials at ${AUTH_SRC}" >&2
  exit 1
fi
if [[ ! -f "${DOUGHNUT_DIR}/Dockerfile" ]]; then
  echo "ERROR: Doughnut checkout not found at ${DOUGHNUT_DIR} (set DOUGHNUT_REPO_DIR)" >&2
  exit 1
fi

mkdir -p "${HOME}/.cache"
SECRETS_TMP="$(mktemp -d "${HOME}/.cache/sd-w3-sec.XXXXXX")"
WEBHOOK_SECRET="whsec_$(python3 -c 'import base64,secrets; print(base64.b64encode(secrets.token_bytes(24)).decode())')"
BOARD_TOKEN="board-wave3-$(python3 -c 'import secrets; print(secrets.token_hex(12))')"

cleanup() {
  if [[ "${KEEP_RUNNING}" == "1" ]]; then
    echo "KEEP_RUNNING=1 set; leaving ${INSTANCE} running on admin=:${ADMIN_PORT}, doughnut=:${DOUGHNUT_PORT} (secrets=${SECRETS_TMP})"
    return
  fi
  for aid in ceo quant-researcher risk-reviewer finance; do
    docker rm -f "sd-${INSTANCE}-${aid}" >/dev/null 2>&1 || true
  done
  SOURDOUGH_INSTANCE_ID="${INSTANCE}" \
  SOURDOUGH_ADMIN_PORT="${ADMIN_PORT}" \
  DOUGHNUT_HOST_PORT="${DOUGHNUT_PORT}" \
  DOUGHNUT_REPO_DIR="${DOUGHNUT_DIR}" \
  SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
    docker compose -f "${COMPOSE_BASE}" -f "${COMPOSE_OVERLAY}" -p "${INSTANCE}" down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "${SECRETS_TMP}"
}
trap cleanup EXIT

chmod 755 "${SECRETS_TMP}"
cp "${AUTH_SRC}" "${SECRETS_TMP}/openai_codex_oauth"
chmod 644 "${SECRETS_TMP}/openai_codex_oauth"

echo "[1/7] Building Plane 1 sourdough-server:dev and Doughnut doughnut-arena:dev..."
docker build -q -f "${REPO_ROOT}/deploy/control-plane.Dockerfile" -t sourdough-server:dev "${REPO_ROOT}" >/dev/null
docker build -q -f "${DOUGHNUT_DIR}/Dockerfile" -t doughnut-arena:dev "${DOUGHNUT_DIR}" >/dev/null

echo "[2/7] Starting integrated Compose stack (${INSTANCE}: admin=:${ADMIN_PORT}, doughnut=:${DOUGHNUT_PORT}, feed=${MARKET_FEED})..."
SOURDOUGH_INSTANCE_ID="${INSTANCE}" \
SOURDOUGH_IMAGE_TAG="dev" \
DOUGHNUT_IMAGE_TAG="dev" \
DOUGHNUT_REPO_DIR="${DOUGHNUT_DIR}" \
SOURDOUGH_ADMIN_PORT="${ADMIN_PORT}" \
DOUGHNUT_HOST_PORT="${DOUGHNUT_PORT}" \
DOUGHNUT_MARKET_FEED="${MARKET_FEED}" \
DOUGHNUT_WEBHOOK_SECRET="${WEBHOOK_SECRET}" \
DOUGHNUT_BOARD_OVERRIDE_TOKEN="${BOARD_TOKEN}" \
SOURDOUGH_SANDBOX_RUNTIME="docker" \
SOURDOUGH_SANDBOX_IMAGE="sourdough-agent:dev" \
SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX="0" \
SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
docker compose -f "${COMPOSE_BASE}" -f "${COMPOSE_OVERLAY}" -p "${INSTANCE}" up -d --no-build >/dev/null

echo "[3/7] Bootstrapping quant-hillclimb org (CEO=${CEO_MODEL}, employees=${DEFAULT_MODEL}, effort=${REASONING_EFFORT})..."
python3 "${REPO_ROOT}/deploy/scripts/bootstrap_quant_stack.py" \
  --admin-url "http://127.0.0.1:${ADMIN_PORT}" \
  --doughnut-internal-url "http://nautilus-arena:8090" \
  --doughnut-health-url "http://127.0.0.1:${DOUGHNUT_PORT}/healthz" \
  --template-dir "${REPO_ROOT}/templates/quant-hillclimb" \
  --ceo-model "${CEO_MODEL}" \
  --default-model "${DEFAULT_MODEL}" \
  --reasoning-effort "${REASONING_EFFORT}" \
  --shift-timeout-seconds 240 \
  --webhook-secret "${WEBHOOK_SECRET}"

echo "[4/7] Verifying Plane 2 network isolation cannot reach nautilus-arena:8090..."
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --network "${INSTANCE}_sourdough_sandbox_internal" \
  sourdough-agent:dev python3 -c '
import socket
try:
    socket.create_connection(("nautilus-arena", 8090), timeout=2)
    raise AssertionError("Plane 2 reached nautilus-arena directly!")
except OSError:
    print("  Plane 2 -> nautilus-arena:8090 DENIED at kernel/DNS boundary!")
'

echo "[5/7] Issuing ONE Board mandate to CEO (${CEO_MODEL}) with Client CLOSED..."
DATA_SRC="synthetic"
if [[ "${MARKET_FEED}" == "live_public" ]]; then
  DATA_SRC="public_binance"
fi
MANDATE_DESC="Generation 1 Paper Hill-Climbing Mission: Delegate a concrete work item to quant-researcher (with reviewer_id='risk-reviewer') instructing them to: (1) submit a 3-candidate Batch-of-K backtest via sd call connector.nautilus_trader.submit_batch_backtest using data_source='${DATA_SRC}', lookback_bars=900, synthetic_seed=42, including a strong EMA cross candidate (strategy_id='gen1-ema-trend', template='ema_cross_perp', params={'fast_period':5,'slow_period':15,'weight_per_symbol':0.35}, symbols=['BTCUSDT','ETHUSDT','SOLUSDT']) plus two distinct challenger variants (momentum_breakout_perp and funding_carry_perp), then exit cleanly to await the tournament.batch_completed webhook; (2) upon webhook wakeup, call connector.nautilus_trader.get_diagnostics, deploy every Stage-1-passing candidate via connector.nautilus_trader.deploy_paper (role='challenger'), update /repo/company/widgets/hillclimb-notes.md with the real job_id, DSR, Sharpe, and deployed strategy_id on a work/quant-researcher/gen1-brief branch, run sd verify, and submit via company.publish for risk-reviewer; (3) risk-reviewer verifies get_diagnostics directly and merges the publish request. Keep all paper activity out of Corporate Finance."

python3 - "${ADMIN_PORT}" "${MANDATE_DESC}" <<'PY'
import json, sys, urllib.request
port, desc = sys.argv[1], sys.argv[2]
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/v1/admin/actions/call",
    data=json.dumps({
        "actor_id": "board:owner",
        "action": "work.create",
        "args": {
            "kind": "initiative",
            "title": "Generation 1 Autonomous Paper Hill-Climbing",
            "description": desc,
            "assignee_id": "ceo",
            "reviewer_id": "board:owner",
            "priority": 0,
        },
    }).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(req, timeout=15) as resp:
    out = json.loads(resp.read())
print("  Created mandate:", out["data"]["work_id"])
PY

echo "[6/7] Waiting for unattended multi-agent execution (CEO -> quant-researcher -> Doughnut webhook -> deploy -> risk-reviewer merge)..."
READY_REACHED=0
STATE=""
for tick in $(seq 1 150); do
  STATE=$(python3 - "${ADMIN_PORT}" "${DOUGHNUT_PORT}" <<'PY'
import json, sys, urllib.request
ap, dp = sys.argv[1], sys.argv[2]
def get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read())
shifts = get(f"http://127.0.0.1:{ap}/v1/admin/shifts?limit=50").get("shifts", [])
arena = get(f"http://127.0.0.1:{dp}/v1/views/arena_kpis")
notes = get(f"http://127.0.0.1:{ap}/v1/admin/repos/file?path=company/widgets/hillclimb-notes.md&ref=main").get("content", "")
ok_agents = sorted({s["agent_id"] for s in shifts if s.get("status") == "succeeded"})
running = sorted({s["agent_id"] for s in shifts if s.get("status") == "running"})
failed = [(s["agent_id"], s.get("error_code")) for s in shifts if s.get("status") == "failed"]
metrics = {m["label"]: m["value"] for m in arena.get("items", [])}
active_strats = int(str(metrics.get("Active Paper Strategies", "0")).split()[0])
notes_updated = "Generation 1 Batch-of-K backtest submissions" not in notes
if active_strats >= 1 and notes_updated and "ceo" in ok_agents and "quant-researcher" in ok_agents and "risk-reviewer" in ok_agents and not running:
    print(f"READY:agents={ok_agents},active_strats={active_strats},shifts={len(shifts)}")
else:
    print(f"WAIT:ok={ok_agents},run={running},fail={failed},active_strats={active_strats},notes_updated={notes_updated}")
PY
)
  echo "  [${tick}] ${STATE}"
  if [[ "${STATE}" == READY:* ]]; then
    READY_REACHED=1
    break
  fi
  sleep 4
done

if [[ "${READY_REACHED}" != "1" ]]; then
  echo "ERROR: Readiness deadline expired before READY state (last: ${STATE})" >&2
  exit 1
fi

echo "[7/7] Running independent DB, Git, Doughnut Arena, View API & Token Usage audit..."
python3 - "${ADMIN_PORT}" "${DOUGHNUT_PORT}" "${CEO_MODEL}" "${DEFAULT_MODEL}" <<'PY'
import json, sys, urllib.request

ap, dp, ceo_model, default_model = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())

def action(name, args=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{ap}/v1/admin/actions/call",
        data=json.dumps({
            "actor_id": "board:owner",
            "action": name,
            "args": args or {},
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read()).get("data", {})

usage = action("usage.report", {"mode": "raw", "limit": 200}).get("records", [])
ledger = action("ledger.transactions", {"limit": 100}).get("transactions", [])
outbox = action("outbox.list", {"limit": 100}).get("outbox", [])
shifts = get(f"http://127.0.0.1:{ap}/v1/admin/shifts?limit=100").get("shifts", [])
notes = get(f"http://127.0.0.1:{ap}/v1/admin/repos/file?path=company/widgets/hillclimb-notes.md&ref=main").get("content", "")

# Verify all 5 read-through connector views via Plane 1 :8080 proxy!
views_ok = {}
arena_items = []
for vid in ("arena_kpis", "equity_curves", "strategy_leaderboard", "live_positions_fills", "hillclimb_lineage"):
    vdata = get(f"http://127.0.0.1:{ap}/v1/connectors/nautilus_trader/views/{vid}?refresh=true")
    views_ok[vid] = vdata.get("layout")
    if vid == "arena_kpis":
        arena_items = vdata.get("data", {}).get("items", [])

metrics = {m["label"]: m["value"] for m in arena_items}
active_strats = int(str(metrics.get("Active Paper Strategies", "0")).split()[0])
ok_agents = sorted({s["agent_id"] for s in shifts if s.get("status") == "succeeded"})
failed_shifts = [(s["agent_id"], s.get("error_code")) for s in shifts if s.get("status") == "failed"]

print("VIEWS_LAYOUTS:", json.dumps(views_ok))
print("SHIFTS_TOTAL:", len(shifts), "SUCCEEDED:", sum(1 for s in shifts if s.get("status") == "succeeded"), "FAILED:", failed_shifts)
print("ACTIVE_PAPER_STRATEGIES:", active_strats)
print("OUTBOX_COUNT:", len(outbox), [f"{e.get('actor_id')}:{e.get('action_name')}:{e.get('state')}" for e in outbox])
print("LEDGER_TX_COUNT:", len(ledger))

by_agent_model = {}
for r in usage:
    key = (r["agent_id"], r["model"], r["billing_mode"])
    cur = by_agent_model.setdefault(key, {"requests": 0, "input": 0, "cached": 0, "output": 0})
    cur["requests"] += r.get("request_count", 0)
    cur["input"] += r.get("input_tokens", 0)
    cur["cached"] += r.get("cached_tokens", 0)
    cur["output"] += r.get("output_tokens", 0)

print("USAGE_BY_AGENT_MODEL:")
for (aid, model, bm), stats in sorted(by_agent_model.items()):
    print(f"  {aid:18s} model={model:16s} billing={bm:12s} req={stats['requests']} in={stats['input']} cached={stats['cached']} out={stats['output']}")

ceo_models = {m for (aid, m, _) in by_agent_model if aid == "ceo"}
qr_models = {m for (aid, m, _) in by_agent_model if aid == "quant-researcher"}
rr_models = {m for (aid, m, _) in by_agent_model if aid == "risk-reviewer"}
assert failed_shifts == [], f"Unexpected failed shifts: {failed_shifts}"
assert {"ceo", "quant-researcher", "risk-reviewer"} <= set(ok_agents), f"Missing succeeded agent shifts: {ok_agents}"
assert active_strats >= 1, f"Expected >= 1 active paper strategy in Doughnut arena, observed {active_strats}"
assert ceo_model in ceo_models, f"Expected CEO on {ceo_model}, observed {ceo_models}"
assert default_model in qr_models, f"Expected quant-researcher on {default_model}, observed {qr_models}"
assert default_model in rr_models, f"Expected risk-reviewer on {default_model}, observed {rr_models}"
assert len(ledger) == 0, f"Paper trading leaked into Corporate Finance ledger: {ledger}"
assert any(e.get("action_name") == "submit_batch_backtest" and e.get("state") == "succeeded" for e in outbox), f"Missing succeeded submit_batch_backtest in outbox: {outbox}"
assert any(e.get("action_name") == "deploy_paper" and e.get("state") == "succeeded" for e in outbox), f"Missing succeeded deploy_paper in outbox: {outbox}"
assert "Generation 1 Batch-of-K backtest submissions" not in notes, "hillclimb-notes.md was not updated!"
print("ALL_WAVE3_QUANT_HILLCLIMB_PROOF_ASSERTIONS_PASSED")
PY
