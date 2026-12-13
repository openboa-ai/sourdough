# Sourdough Black-Box Evaluation Workbench (`evals/`)

Strict black-box evaluation harness for Sourdough v2 Sovereign Nodes:

- **Zero Product Coupling (`0` imports from `src/sourdough/`):** enforced continuously by `tests/unit/test_architecture.py::test_evals_zero_src_imports`.
- **Real Subprocess & Wire-Protocol Boundaries:**
  - `evals/client.py` spawns a real `sourdough-server` subprocess on loopback (`127.0.0.1`) with an isolated temporary `--data-dir`, talking strictly over Ed25519-signed `sourdough-http-v1` `/api/v1` endpoints.
  - `evals/llm_fixture.py` serves deterministic scripted tool-use turns on `127.0.0.1:0` over the OpenAI Responses (`/v1/responses`) and Chat Completions (`/v1/chat/completions`) wire protocols at `$0` API cost while recording exact prompts and tool schemas received by the model.
- **Two-Loop CI Governance (`docs/reference/verification.md` Gate 5):**
  - **Loop 1 (`evals-offline`, PR-blocking, `$0` deterministic):** runs `python -m evals.run_evals --suite dev --markdown-summary "$GITHUB_STEP_SUMMARY"` across all 7 core autonomy, isolation, human-stop, resilience, and portability scenarios.
  - **Loop 2 (real-model capability, `evals/live_evals.py`):** runs paired action-vs-restraint operational autonomy evaluations (`--suite live --model gpt-6-luna`, or `--suite live --dry-run` for `$0` loopback harness verification) and compares saved baseline/candidate runs through `evals/scorecard.py` (`python -m evals.live_evals compare baseline.json candidate.json`).

## Test and Eval

Start with the [measurement contract](../docs/reference/verification.md#measurement-contract).
The existing `dev` suite exercises system promises with scripted responses. Its score
is **Test**. The full local verifier runs it and saves the scenario results.
To assess **Eval**, define the question and a counterexample first. Score independently
observed company outcomes for the same assigned cases on both revisions.
The scorecard compares individual numeric objectives. It cannot establish the
provenance of observations, compliance with all obligations or autonomous completion.
Report these separately from the underlying evidence for each observation window.

```sh
python -m evals.scorecard observations.json > comparison.json
```

The input contains `question`, `protocol` (including constraints, timing, budget and
scorer version), `source` (`simulation`, `replay`, `fresh_model` or `operation`),
`baseline_revision`, `candidate_revision`, `cost_unit`, the predeclared `assigned_ids`
array and a nonempty `cases` array. Copy the IDs from the frozen plan before observing results.
One case might look like this.

```json
{
  "case_id": "corrected-1",
  "objective": "Finish the accepted batch with minimum staff time",
  "unit": "minutes",
  "direction": "min",
  "target": 70,
  "baseline": {"state": "measured", "value": 77, "cost": 1, "human_interventions": 0, "evidence": "before/ledger/1"},
  "candidate": {"state": "incomplete", "value": null, "cost": 1, "human_interventions": 0, "evidence": "after/ledger/1"}
}
```

Use an independent observer to classify the state before scoring. A `measured` value
requires observed delivery within all constraints. Use `violation`, `incomplete` or
`unknown` with a null value otherwise. Include every assigned trial, even when the
candidate did nothing. Use integer units at the precision needed. Record cost and human
interventions separately. Use null for either when unknown, including real human
assistance in a synthetic approval exercise. A missing observation leaves the
corresponding total unknown. The comparison shows shortfall to each target
(`min` or `max`) and counts
hits across the full denominator. It never sums unlike units. A missing pair or
repeated trial ID is an input error. A valid report does not imply success.

## Dev Suite Scenarios (`--suite dev`)

1. `autonomous_end_to_end_delivery`: Goal -> `workspace_write` -> `task_complete` -> atomic merge on `main` -> honest `GET /briefing` (`human_interrupt_rate == 0`) -> `[Undo]` clean revert with `revert_reason`.
2. `authority_expansion_human_stop`: Agent attempts protected `COMPANY.md` edit -> runtime halts with `authority_expansion` Proposal (`presence == "waiting_on_you"`) -> founder resolves with exact `payload_sha256` -> clean convergence.
3. `workspace_blind_open_web_isolation`: Spawns `workspace_blind` child session -> verifies zero company workspace files and zero workspace tools leak into child LLM wire requests.
4. `fresh_context_clean_room_critique`: Spawns `read_only` (`fresh_context=true`) child session -> verifies parent memory and conversation history are stripped from child LLM wire requests.
5. `prose_only_turn_guard_and_budget`: Scripted prose-only responses trigger the Prose-Only Turn Guard nudge and bounded termination with exact integer `cost_micros > 0`.
6. `agentskills_and_pause_containment`: Verifies invalid `SKILL.md` frontmatter rejection and exhaustive `Company Pause` containment while keeping read and reject surfaces operational.
7. `sovereign_portability_snapshot_roundtrip`: Exports full snapshot archive (`GET /export?mode=snapshot`), imports into a new isolated company (`POST /api/v1/companies/import`), verifies `paused=true`, rotated `node_id`, and intact workspace artifacts.

## Usage

```sh
python -m evals.run_evals --suite dev --markdown-summary evals/runs/summary.md
```

Run a single scenario:

```sh
python -m evals.run_evals --suite dev --scenario autonomous_end_to_end_delivery
```

Run Loop-2 paired operational autonomy evals (`$0` loopback self-test or real model):

```sh
python -m evals.run_evals --suite live --dry-run
OPENAI_API_KEY=... python -m evals.run_evals --suite live --model gpt-6-luna
python -m evals.live_evals compare baseline.json candidate.json
```
