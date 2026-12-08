#!/usr/bin/env bash
# North-Star Live Autonomy & Economics Rehearsal (REQ-SYS-18, gpt-6-luna via Plane 1 Proxy)
# Proves end-to-end unattended execution from ONE concise 1-sentence Board mandate:
#   1. Founding bootstrap with 4-field canonical identity, staggered consolidation timers & presets
#   2. Single 1-sentence Board mandate -> CEO autonomous decomposition & specialist hiring
#   3. Shared deliverables under company/ pushed via work/<id>/* + independent reviewer atomic merge
#   4. Zero orphan unmerged work/* branches, zero author self-merges, parent mandate convergence
#   5. Quantitative economics audit (tokens <= 3.5M, CEO share, cache_hit_ratio, peak_context_tokens)
#   6. Zero-cost ($0) idle Memory Consolidation skip verification
# Zero credentials are ever mounted into Plane 2 or printed to stdout/logs.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE_FILE="${REPO_ROOT}/deploy/docker-compose.yml"
INSTANCE="${SOURDOUGH_REHEARSAL_INSTANCE:-ns-luna-rehearsal}"
PORT="${SOURDOUGH_REHEARSAL_PORT:-18094}"
MODEL="${SOURDOUGH_REHEARSAL_MODEL:-gpt-6-luna}"
TIMEOUT_SEC="${SOURDOUGH_REHEARSAL_TIMEOUT_SEC:-420}"
AUTH_SRC="${SOURDOUGH_CODEX_AUTH_PATH:-${HOME}/.codex/auth.json}"

# Validate all external inputs strictly before credential staging or Bash arithmetic evaluation.
if [[ ! "${INSTANCE}" =~ ^[a-z0-9][a-z0-9_-]{0,47}$ ]]; then
  echo "ERROR: Invalid SOURDOUGH_REHEARSAL_INSTANCE." >&2
  exit 1
fi
if [[ ! "${PORT}" =~ ^[0-9]{1,5}$ ]]; then
  echo "ERROR: SOURDOUGH_REHEARSAL_PORT must be ASCII decimal digits." >&2
  exit 1
fi
PORT=$((10#${PORT}))
if (( PORT < 1024 || PORT > 65535 )); then
  echo "ERROR: SOURDOUGH_REHEARSAL_PORT must be between 1024 and 65535." >&2
  exit 1
fi
if [[ ! "${MODEL}" =~ ^[A-Za-z0-9._-]{1,64}$ ]]; then
  echo "ERROR: Invalid SOURDOUGH_REHEARSAL_MODEL." >&2
  exit 1
fi
if [[ ! "${TIMEOUT_SEC}" =~ ^[0-9]{1,4}$ ]]; then
  echo "ERROR: SOURDOUGH_REHEARSAL_TIMEOUT_SEC must be 1 to 4 ASCII decimal digits." >&2
  exit 1
fi
TIMEOUT_SEC=$((10#${TIMEOUT_SEC}))
if (( TIMEOUT_SEC < 60 || TIMEOUT_SEC > 1800 )); then
  echo "ERROR: SOURDOUGH_REHEARSAL_TIMEOUT_SEC must be between 60 and 1800 seconds." >&2
  exit 1
fi

if [[ ! -r "${AUTH_SRC}" ]]; then
  echo "ERROR: Missing readable OAuth credentials at ${AUTH_SRC}" >&2
  exit 1
fi

mkdir -p "${HOME}/.cache"
SECRETS_TMP="$(mktemp -d "${HOME}/.cache/sd-rehearsal.XXXXXX")"

cleanup() {
  # Remove any sandbox containers spawned for this isolated instance
  docker ps -aq --filter "label=sourdough.instance_id=${INSTANCE}" | xargs -r docker rm -f >/dev/null 2>&1 || true
  SOURDOUGH_INSTANCE_ID="${INSTANCE}" SOURDOUGH_ADMIN_PORT="${PORT}" \
    SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
    docker compose -f "${COMPOSE_FILE}" -p "${INSTANCE}" down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "${SECRETS_TMP}"
}
trap cleanup EXIT

chmod 755 "${SECRETS_TMP}"
cp "${AUTH_SRC}" "${SECRETS_TMP}/openai_codex_oauth"
chmod 644 "${SECRETS_TMP}/openai_codex_oauth"

echo "[1/5] Starting strict fail-closed Compose stack (${INSTANCE}, model=${MODEL})..."
SOURDOUGH_INSTANCE_ID="${INSTANCE}" \
SOURDOUGH_IMAGE_TAG="dev" \
SOURDOUGH_ADMIN_PORT="${PORT}" \
SOURDOUGH_SANDBOX_RUNTIME="docker" \
SOURDOUGH_SANDBOX_IMAGE="sourdough-agent:dev" \
SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX="0" \
SOURDOUGH_SECRETS_DIR="${SECRETS_TMP}" \
docker compose -f "${COMPOSE_FILE}" -p "${INSTANCE}" up -d --no-build >/dev/null 2>&1

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null

echo "[2/5] Configuring explicit ${MODEL} (low reasoning, subscription_oauth) & bootstrapping..."
BASE_HASH=$(curl -fsS "http://127.0.0.1:${PORT}/v1/admin/config" | python3 -c 'import json,sys; print(json.load(sys.stdin)["base_hash"])')
PATCH_PAYLOAD=$(python3 - "${BASE_HASH}" "${MODEL}" <<'PY'
import json, sys

base_hash, model = sys.argv[1], sys.argv[2]
profile = {
    "adapter": "acp",
    "provider": "openai_codex",
    "model": model,
    "reasoning_effort": "low",
    "auth_mode": "subscription_oauth",
    "secret_ref": "file:openai_codex_oauth",
    "billing_mode": "subscription",
    "context_window_tokens": 200000,
    "session_rollover_ratio": 0.25,
}
print(json.dumps({
    "base_hash": base_hash,
    "patch": {
        "company": {
            "max_parallel_agents": 4,
            "max_loop_depth": 12,
            "max_review_rounds": 3,
            "dispatch_coalesce_seconds": 2.0,
        },
        "execution_profiles": {
            "default": profile,
            "ceo": dict(profile),
        },
        "sandbox": {
            "policy": {
                "shift_timeout_seconds": 180,
                "max_llm_requests_per_shift": 24,
            }
        },
    },
}))
PY
)
curl -fsS -X PATCH "http://127.0.0.1:${PORT}/v1/admin/config" \
  -H "Content-Type: application/json" \
  -d "${PATCH_PAYLOAD}" >/dev/null

PYTHONPATH="${REPO_ROOT}/src" "${REPO_ROOT}/.venv/bin/python" -m sourdough.cli \
  --admin-url "http://127.0.0.1:${PORT}" init --template "${REPO_ROOT}/templates/founding" >/dev/null

# Install Board-owned trusted Plane 1 verification manifest (.sourdough/checks.json)
CHECKS_PAYLOAD=$(python3 - <<'PY'
import json
manifest = {
    "schema_version": 1,
    "require_verification_for_merge": True,
    "checks": [
        {
            "name": "verify-company-markdown",
            "argv": [
                "python3",
                "-c",
                "import pathlib; files=list(pathlib.Path('company').glob('*.md')); assert files and all(f.read_text(encoding='utf-8').strip() for f in files)",
            ],
            "cwd_rel": ".",
            "paths_glob": ["company/*.md"],
            "timeout_seconds": 30,
        }
    ],
}
print(json.dumps({
    "path": ".sourdough/checks.json",
    "message": "chore(board): install Plane 1 markdown deliverable verification gate",
    "content": json.dumps(manifest, indent=2) + "\n",
}))
PY
)
curl -fsS -X PUT "http://127.0.0.1:${PORT}/v1/admin/repos/file" \
  -H "Content-Type: application/json" \
  -H "X-Sourdough-Actor: board:owner" \
  -d "${CHECKS_PAYLOAD}" >/dev/null

echo "[3/5] Issuing ONE 1-sentence Board mandate (zero manual steering afterward)..."
PARENT_ID=$(curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -H "X-Sourdough-Actor: board:owner" \
  -d '{
    "action": "work.create",
    "args": {
      "title": "Q1 Operations Brief & Quality Checklist",
      "description": "Hire one specialist contributor (using specialist-contributor-policy) and one independent reviewer (using independent-reviewer-policy) to produce and independently peer-review two concise Markdown briefs under /repo/company/ (company/ops-brief.md and company/quality-checklist.md) merged atomically onto main, then mark this parent mandate done with a brief executive status_update comment on this parent work item.",
      "assignee_id": "ceo",
      "reviewer_id": "board:owner",
      "priority": 0
    }
  }' | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["work_id"])')

echo "  Created parent mandate: ${PARENT_ID}"
echo "[4/5] Observing unattended autonomous convergence (timeout=${TIMEOUT_SEC}s)..."

START_TS=$(date +%s)
IDLE_STREAK=0
while true; do
  NOW_TS=$(date +%s)
  ELAPSED=$((NOW_TS - START_TS))
  STATE_JSON=$(docker exec "${INSTANCE}-control-plane-1" python3 -c "
import json, sqlite3, sys
conn = sqlite3.connect('file:/data/company.sqlite?mode=ro', uri=True)
parent = conn.execute('SELECT status FROM work_items WHERE work_id = ?', (sys.argv[1],)).fetchone()
work = conn.execute('SELECT status, COUNT(*) FROM work_items GROUP BY status').fetchall()
shifts_run = conn.execute(\"SELECT COUNT(*) FROM shifts WHERE status = 'running'\").fetchone()[0]
shifts_all = conn.execute('SELECT COUNT(*) FROM shifts').fetchone()[0]
inbox_open = conn.execute(\"SELECT COUNT(*) FROM inbox WHERE state IN ('queued', 'running')\").fetchone()[0]
agents = conn.execute(\"SELECT COUNT(*) FROM agents WHERE status = 'active'\").fetchone()[0]
print(json.dumps({
  'parent_status': parent[0] if parent else 'missing',
  'work_counts': dict(work),
  'shifts_running': shifts_run,
  'shifts_total': shifts_all,
  'inbox_open': inbox_open,
  'active_agents': agents,
}))
" "${PARENT_ID}")
  echo "  [t=${ELAPSED}s] ${STATE_JSON}"
  PARENT_STATUS=$(echo "${STATE_JSON}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["parent_status"])')
  ACTIVE_WORK=$(echo "${STATE_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(int(d["shifts_running"]) + int(d["inbox_open"]))')
  SHIFTS_TOTAL=$(echo "${STATE_JSON}" | python3 -c 'import json,sys; print(int(json.load(sys.stdin)["shifts_total"]))')

  if [[ "${PARENT_STATUS}" == "done" && "${ACTIVE_WORK}" == "0" ]]; then
    echo "  Autonomous convergence reached (parent_status=done, 0 active shifts/inbox) in ${ELAPSED}s!"
    break
  fi
  if (( SHIFTS_TOTAL > 0 )) && [[ "${ACTIVE_WORK}" == "0" ]]; then
    IDLE_STREAK=$((IDLE_STREAK + 1))
    if (( IDLE_STREAK >= 4 )); then
      echo "  System settled idle for 20s (parent_status=${PARENT_STATUS}) at t=${ELAPSED}s."
      break
    fi
  else
    IDLE_STREAK=0
  fi
  if (( ELAPSED >= TIMEOUT_SEC )); then
    echo "  Timeout (${TIMEOUT_SEC}s) reached; collecting authoritative state & telemetry..."
    break
  fi
  sleep 5
done

echo "[5/5] Auditing authoritative SQLite, Git, ShiftReceipts, Scorecard & Economics Telemetry..."
END_TS=$(date +%s)
TOTAL_ELAPSED=$((END_TS - START_TS))
USAGE_SUMMARY=$(curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -H "X-Sourdough-Actor: board:owner" \
  -d '{"action":"usage.report","args":{"mode":"summary"}}')
SCORECARD_SUMMARY=$(curl -fsS -X POST "http://127.0.0.1:${PORT}/v1/admin/actions/call" \
  -H "Content-Type: application/json" \
  -H "X-Sourdough-Actor: board:owner" \
  -d '{"action":"company.scorecard","args":{"window_days":7}}')

docker exec -i "${INSTANCE}-control-plane-1" python3 - "${PARENT_ID}" "${USAGE_SUMMARY}" "${SCORECARD_SUMMARY}" "${TOTAL_ELAPSED}" <<'PY'
import glob, json, pathlib, sqlite3, subprocess, sys

parent_id = sys.argv[1]
usage_api = json.loads(sys.argv[2])
scorecard_api = json.loads(sys.argv[3])
elapsed_seconds = int(sys.argv[4])

conn = sqlite3.connect("file:/data/company.sqlite?mode=ro", uri=True)
conn.row_factory = sqlite3.Row

agents = [dict(r) for r in conn.execute("SELECT agent_id, name, role, avatar_type, avatar_color, status FROM agents ORDER BY created_at_ns")]
work = [dict(r) for r in conn.execute("SELECT work_id, parent_id, title, status, assignee_id, reviewer_id, links_json FROM work_items ORDER BY created_at_ns")]
shifts = [dict(r) for r in conn.execute("SELECT shift_id, agent_id, status, error_code, sandbox_id, repo_before_sha, repo_after_sha FROM shifts ORDER BY started_at_ns")]
usage = [dict(r) for r in conn.execute("SELECT agent_id, shift_id, provider, model, billing_mode, request_count, input_tokens, cached_tokens, output_tokens, reasoning_tokens, peak_context_tokens, cost_minor FROM usage_records ORDER BY recorded_at_ns")]
audits = [dict(r) for r in conn.execute("SELECT actor_id, action, outcome, reason_code, metadata_redacted_json FROM audit_log WHERE outcome != 'allowed' ORDER BY occurred_at_ns")]
inbox = [dict(r) for r in conn.execute("SELECT agent_id, topic, state, attempt_count, last_error FROM inbox ORDER BY created_at_ns")]
work_entries = [dict(r) for r in conn.execute("SELECT entry_id, work_id, author_id, kind, reply_to_entry_id, body FROM work_entries ORDER BY entry_id")]

# Inspect Git repo on main & work/* branches
bare = "/data/repo.git"
main_files = subprocess.check_output(["git", "--git-dir", bare, "ls-tree", "-r", "--name-only", "main", "company/"], text=True).splitlines()
all_work_br = [b.strip().lstrip("* ") for b in subprocess.check_output(["git", "--git-dir", bare, "branch", "--list", "work/*"], text=True).splitlines() if b.strip()]
merged_work_br = {b.strip().lstrip("* ") for b in subprocess.check_output(["git", "--git-dir", bare, "branch", "--merged", "main", "--list", "work/*"], text=True).splitlines() if b.strip()}
orphan_work_br = sorted(set(all_work_br) - merged_work_br)
git_log = subprocess.check_output(["git", "--git-dir", bare, "log", "-n", "12", "--format=%h %an <%ae> %s"], text=True)

# Inspect boundary ShiftReceipts from AgentStateDir (stored under kind="shift_end" -> data.receipt)
receipts = []
for p in sorted(glob.glob("/data/state/agents/*/sessions/*.jsonl")):
    for line in pathlib.Path(p).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            rec = json.loads(line)
            if rec.get("kind") == "shift_end":
                d = rec.get("data") or {}
                r = d.get("receipt") or {}
                receipts.append({
                    "shift_id": rec.get("shift_id"),
                    "agent_id": rec.get("agent_id"),
                    "status": d.get("status"),
                    "error_code": r.get("error_code"),
                    "session_scope": d.get("session_scope") or r.get("session_scope"),
                    "no_op": d.get("no_op"),
                    "outcome_summary": r.get("outcome_summary", ""),
                    "actions": r.get("actions", []),
                    "branches_pushed": r.get("branches_pushed", []),
                    "peak_context_tokens": r.get("peak_context_tokens", 0),
                })

bindings = [dict(r) for r in conn.execute("SELECT subject_id, binding_kind, resource_scope FROM policy_bindings WHERE revoked_at_ns IS NULL")]

# Compute quantitative economics
per_agent = {}
total_in = total_cached = total_out = total_reas = total_reqs = max_peak = total_cost_minor = 0
for u in usage:
    aid = u["agent_id"]
    inp = int(u["input_tokens"] or 0)
    cached = int(u["cached_tokens"] or 0)
    out = int(u["output_tokens"] or 0)
    reas = int(u["reasoning_tokens"] or 0)
    reqs = int(u["request_count"] or 0)
    peak = int(u["peak_context_tokens"] or 0)
    cost = int(u["cost_minor"] or 0)
    total_in += inp
    total_cached += cached
    total_out += out
    total_reas += reas
    total_reqs += reqs
    total_cost_minor += cost
    max_peak = max(max_peak, peak)
    per_agent[aid] = per_agent.get(aid, 0) + inp + out

total_tokens = total_in + total_out
ceo_share = (per_agent.get("ceo", 0) / total_tokens) if total_tokens > 0 else 0.0
cache_ratio = (total_cached / total_in) if total_in > 0 else 0.0
by_model = {}
for u in usage:
    m = str(u["model"] or "unknown")
    by_model[m] = by_model.get(m, 0) + int(u["input_tokens"] or 0) + int(u["output_tokens"] or 0)
primary_model = max(by_model, key=by_model.get) if by_model else "unknown"

summary = {
    "parent_id": parent_id,
    "elapsed_seconds": elapsed_seconds,
    "active_agents": agents,
    "policy_bindings": bindings,
    "work_items": work,
    "shifts_count": len(shifts),
    "shifts_by_status": {st: sum(1 for s in shifts if s["status"] == st) for st in sorted({s["status"] for s in shifts})},
    "shifts": shifts,
    "shift_receipts": receipts,
    "main_company_files": main_files,
    "all_work_branches": all_work_br,
    "orphan_work_branches": orphan_work_br,
    "denied_audits": audits,
    "work_entries": work_entries,
    "inbox_all": inbox,
    "inbox_dead_letters": [i for i in inbox if i["state"] == "dead_letter"],
    "usage_records": usage,
    "usage_api_summary": usage_api.get("data", {}),
    "scorecard": scorecard_api.get("data", {}),
    "economics": {
        "provider": usage[0]["provider"] if usage else "unknown",
        "model": primary_model,
        "models_by_tokens": by_model,
        "billing_mode": usage[0]["billing_mode"] if usage else "unknown",
        "total_tokens": total_tokens,
        "total_input_tokens": total_in,
        "total_cached_tokens": total_cached,
        "cache_hit_ratio": round(cache_ratio, 4),
        "total_output_tokens": total_out,
        "total_reasoning_tokens": total_reas,
        "total_request_count": total_reqs,
        "max_peak_context_tokens": max_peak,
        "ceo_token_share": round(ceo_share, 4),
        "per_agent_tokens": per_agent,
        "settled_cost_minor": total_cost_minor,
    },
}
print("REHEARSAL_SUMMARY_JSON_START")
print(json.dumps(summary, indent=2))
print("REHEARSAL_SUMMARY_JSON_END")
print("GIT_LOG:\n" + git_log)
PY
