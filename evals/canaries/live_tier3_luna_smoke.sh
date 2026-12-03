#!/usr/bin/env bash
# Tier 3 Live Model-Backed Continuity Smoke Test (gpt-6-luna, subscription_oauth via Plane 1 Proxy)
# Proves:
#   1. Two-agent autonomous handoff (ceo -> work.create + @finance -> finance -> ledger.post + work.update + MEMORY.md)
#   2. Warm-sandbox Shift 2 continuity (ceo reuses warm container & session `main` with a fresh ShiftToken)
#   3. Operational Pause dispatch halt & clean release
#   4. Accurate usage_records telemetry & balanced double-entry Corporate General Ledger
# Zero credentials are ever mounted into Plane 2 or printed to stdout/logs.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE_FILE="${REPO_ROOT}/deploy/docker-compose.yml"
INSTANCE="${SOURDOUGH_SMOKE_INSTANCE:-tier3-two}"
PORT="${SOURDOUGH_SMOKE_PORT:-18086}"
MODEL="${SOURDOUGH_SMOKE_MODEL:-gpt-6-luna}"
AUTH_SRC="${SOURDOUGH_CODEX_AUTH_PATH:-${HOME}/.codex/auth.json}"

if [[ ! -r "${AUTH_SRC}" ]]; then
  echo "ERROR: Missing readable OAuth credentials at ${AUTH_SRC}" >&2
  exit 1
fi

mkdir -p "${HOME}/.cache"
SECRETS_TMP="$(mktemp -d "${HOME}/.cache/sd-sec.XXXXXX")"

cleanup() {
  docker rm -f "sd-${INSTANCE}-ceo" "sd-${INSTANCE}-finance" >/dev/null 2>&1 || true
  SOURDOUGH_INSTANCE_ID="${INSTANCE}" SOURDOUGH_ADMIN_PORT="${PORT}" \
    SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
    docker compose -f "${COMPOSE_FILE}" -p "${INSTANCE}" down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "${SECRETS_TMP}"
}
trap cleanup EXIT

chmod 755 "${SECRETS_TMP}"
cp "${AUTH_SRC}" "${SECRETS_TMP}/openai_codex_oauth"
chmod 644 "${SECRETS_TMP}/openai_codex_oauth"

echo "[1/7] Starting strict fail-closed Compose stack (${INSTANCE}, model=${MODEL})..."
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

echo "[2/7] Configuring explicit ${MODEL} (low reasoning, subscription_oauth) & bootstrapping Founding Pair..."
BASE_HASH=$(curl -fsS "http://127.0.0.1:${PORT}/v1/admin/config" | python3 -c 'import json,sys; print(json.load(sys.stdin)["base_hash"])')
curl -fsS -X PATCH "http://127.0.0.1:${PORT}/v1/admin/config" \
  -H "Content-Type: application/json" \
  -d "{\"base_hash\":\"${BASE_HASH}\",\"patch\":{\"execution_profiles\":{\"default\":{\"adapter\":\"acp\",\"provider\":\"openai_codex\",\"model\":\"${MODEL}\",\"reasoning_effort\":\"low\",\"auth_mode\":\"subscription_oauth\",\"secret_ref\":\"file:openai_codex_oauth\",\"billing_mode\":\"subscription\"}},\"sandbox\":{\"policy\":{\"shift_timeout_seconds\":150}}}}" >/dev/null

PYTHONPATH="${REPO_ROOT}/src" "${REPO_ROOT}/.venv/bin/python" -m sourdough.cli \
  --admin-url "http://127.0.0.1:${PORT}" init --template "${REPO_ROOT}/templates/founding" >/dev/null

CH_ID=$(curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -d '{"actor_id":"board:owner","action":"collab.list_channels","args":{}}' \
  | python3 -c 'import json,sys; items=json.load(sys.stdin)["data"]["channels"]; print([c["channel_id"] for c in items if c["name"]=="general"][0])')

echo "[3/7] Triggering Two-Agent Handoff (Board -> @ceo -> @finance)..."
curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -d "{\"actor_id\":\"board:owner\",\"action\":\"collab.post\",\"args\":{\"channel_id\":\"${CH_ID}\",\"body\":\"@ceo Two-agent workflow: (1) Run 'sd call work.create --json {\\\"title\\\":\\\"Book Seed Capital\\\",\\\"description\\\":\\\"Record USD 100.00 paid-in capital (100000000 minor units)\\\",\\\"assignee_id\\\":\\\"finance\\\"}' to create the task. (2) Post ONE concise message in channel ${CH_ID} via 'sd call collab.post' mentioning @finance with the created work_id and instructing them to: (a) inspect 'sd describe ledger.post' and post a balanced USD 100.00 (100000000 minor, minor_exponent 6) entry debiting asset:cash:operating and crediting equity:capital, (b) mark the work item done via 'sd call work.update', (c) append '- Booked USD 100.00 seed capital' to /repo/agents/finance/MEMORY.md, and (d) reply briefly in channel ${CH_ID} without mentioning ceo. Finish immediately after posting.\"}}" >/dev/null

echo "[4/7] Waiting for BOTH ceo (Shift 1) and finance (Shift 1) to complete autonomously..."
for _ in $(seq 1 90); do
  DONE_COUNT=$(docker exec "${INSTANCE}-control-plane-1" python3 -c '
import sqlite3
conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
rows = conn.execute("SELECT agent_id, status FROM shifts WHERE status != \"running\"").fetchall()
agents = {r[0] for r in rows if r[1] == "succeeded"}
failed = [r for r in rows if r[1] != "succeeded"]
if failed:
    print(f"FAILED:{failed}")
else:
    print(len(agents))
')
  if [[ "${DONE_COUNT}" == FAILED:* ]]; then
    echo "ERROR: Shift failed: ${DONE_COUNT}" >&2
    break
  fi
  if [[ "${DONE_COUNT}" == "2" ]]; then
    echo "  Both ceo and finance completed Shift 1 autonomously!"
    break
  fi
  sleep 2
done

echo "[5/7] Triggering Warm-Sandbox Continuity (ceo Shift 2 with fresh ShiftToken, reading Trial Balance)..."
curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -d "{\"actor_id\":\"board:owner\",\"action\":\"collab.post\",\"args\":{\"channel_id\":\"${CH_ID}\",\"body\":\"@ceo Follow-up check (warm resume): Run 'sd call ledger.report --json {\\\"report_type\\\":\\\"trial_balance\\\"}' and post ONE brief confirmation in channel ${CH_ID} reporting the operating cash balance (do not mention finance).\"}}" >/dev/null

for _ in $(seq 1 60); do
  CEO_SHIFTS=$(docker exec "${INSTANCE}-control-plane-1" python3 -c '
import sqlite3
conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
rows = conn.execute("SELECT status FROM shifts WHERE agent_id = \"ceo\" AND status != \"running\"").fetchall()
print(len(rows))
')
  if [[ "${CEO_SHIFTS}" -ge 2 ]]; then
    echo "  ceo completed warm-resume Shift 2!"
    break
  fi
  sleep 2
done

echo "[6/7] Verifying Operational Pause halts dispatch and resumes cleanly..."
curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/pause" \
  -H "Content-Type: application/json" \
  -d '{"scope":"company:all","actor_id":"board:owner","reason":"tier3 pause verify"}' >/dev/null

SHIFTS_BEFORE_PAUSE=$(docker exec "${INSTANCE}-control-plane-1" python3 -c '
import sqlite3
conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
print(conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0])
')
PAUSED_HTTP=$(curl -sS -o /dev/null -w "%{http_code}" -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -d "{\"actor_id\":\"board:owner\",\"action\":\"collab.post\",\"args\":{\"channel_id\":\"${CH_ID}\",\"body\":\"@ceo Should be rejected while paused.\"}}")
if [[ "${PAUSED_HTTP}" != "503" ]]; then
  echo "ERROR: Expected HTTP 503 during Operational Pause, got ${PAUSED_HTTP}" >&2
  exit 1
fi
sleep 2
SHIFTS_DURING_PAUSE=$(docker exec "${INSTANCE}-control-plane-1" python3 -c '
import sqlite3
conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
print(conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0])
')
if [[ "${SHIFTS_BEFORE_PAUSE}" != "${SHIFTS_DURING_PAUSE}" ]]; then
  echo "ERROR: Shift dispatched while Operational Pause was active!" >&2
  exit 1
fi
curl -fsS -X DELETE "http://127.0.0.1:${PORT}/v1/admin/pause/company:all" >/dev/null
echo "  Operational Pause rejected mutation (HTTP 503) & halted dispatch cleanly (${SHIFTS_BEFORE_PAUSE} == ${SHIFTS_DURING_PAUSE})."

echo "[7/7] Auditing authoritative SQLite, Corporate Ledger, Git Repo, and Token Usage..."
docker exec -i "${INSTANCE}-control-plane-1" python3 - <<'PY'
import json, sqlite3, subprocess

conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
conn.row_factory = sqlite3.Row

shifts = [dict(r) for r in conn.execute("SELECT shift_id, agent_id, status, error_code, sandbox_id, repo_before_sha, repo_after_sha FROM shifts ORDER BY started_at_ns")]
usage = [dict(r) for r in conn.execute("SELECT agent_id, shift_id, provider, model, billing_mode, request_count, input_tokens, output_tokens, cached_tokens, reasoning_tokens FROM usage_records ORDER BY recorded_at_ns")]
work = [dict(r) for r in conn.execute("SELECT work_id, title, status, assignee_id, created_by FROM work_items")]
txs = [dict(r) for r in conn.execute("SELECT tx_id, status, description, actor_id, shift_id FROM ledger_transactions")]
entries = [dict(r) for r in conn.execute("SELECT tx_id, account_id, direction, amount_minor, currency FROM ledger_entries")]
msgs = [dict(r) for r in conn.execute("SELECT message_id, sender_id, body FROM messages ORDER BY message_id")]

print("SHIFTS:", json.dumps(shifts, indent=2))
print("USAGE_RECORDS:", json.dumps(usage, indent=2))
print("WORK_ITEMS:", json.dumps(work, indent=2))
print("LEDGER_TRANSACTIONS:", json.dumps(txs, indent=2))
print("LEDGER_ENTRIES:", json.dumps(entries, indent=2))
print("MESSAGES:", json.dumps(msgs, indent=2))

fin_mem = subprocess.check_output(["git", "--git-dir", "/data/repo.git", "show", "main:agents/finance/MEMORY.md"], text=True)
print("FINANCE_MEMORY_MD:\n" + fin_mem)
git_log = subprocess.check_output(["git", "--git-dir", "/data/repo.git", "log", "-n", "5", "--format=%h %an <%ae> %s"], text=True)
print("GIT_LOG:\n" + git_log)

# Strict assertions verifying actual domain outcomes
ceo_shifts = [s for s in shifts if s["agent_id"] == "ceo" and s["status"] == "succeeded"]
fin_shifts = [s for s in shifts if s["agent_id"] == "finance" and s["status"] == "succeeded"]
assert len(ceo_shifts) >= 2, f"Expected >=2 succeeded ceo shifts, got {ceo_shifts}"
assert len(fin_shifts) >= 1, f"Expected >=1 succeeded finance shift, got {fin_shifts}"
assert ceo_shifts[0]["sandbox_id"] == ceo_shifts[1]["sandbox_id"], "Expected warm container reuse for ceo Shift 2!"
assert ceo_shifts[0]["sandbox_id"] != fin_shifts[0]["sandbox_id"], "Expected separate containers for ceo & finance!"
assert any(w["title"] == "Book Seed Capital" and w["status"] == "done" for w in work), f"Work item not completed: {work}"
assert any(t["status"] == "posted" and t["actor_id"] == "agent:finance" for t in txs), f"Missing finance-posted tx: {txs}"

# Double-entry conservation check: sum(debit) == sum(credit) == 100_000_000
debits = sum(e["amount_minor"] for e in entries if e["direction"] == "debit")
credits = sum(e["amount_minor"] for e in entries if e["direction"] == "credit")
assert debits == credits == 100_000_000, f"Unbalanced ledger: debits={debits} credits={credits}"
assert "100" in fin_mem, f"Expected finance MEMORY.md update: {fin_mem}"
assert any(u["model"] == "gpt-6-luna" and u["input_tokens"] > 0 for u in usage), f"Missing gpt-6-luna usage: {usage}"

total_in = sum(u["input_tokens"] for u in usage)
total_out = sum(u["output_tokens"] for u in usage)
total_cached = sum(u["cached_tokens"] for u in usage)
print(f"TOTAL_TOKENS: input={total_in} cached={total_cached} output={total_out} billing_mode=subscription")
print("ALL_TIER3_LUNA_TWO_AGENT_SMOKE_CHECKS_PASSED")
PY
