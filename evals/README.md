# Sourdough Black-Box Evals

Strictly black-box evaluation suite (`0` imports from `sourdough.*`) targeting `sourdough-server` over its loopback `/api/v1` HTTP contract.

## Suites

- **`--suite dev` (`$0`, offline, CI-ready):** Spawns real `sourdough-server` subprocesses on ephemeral loopback Control Plane + Worker Plane ports to verify boundary isolation, `host.token` auth, physical `charter/` separation, secret scrubbing, pause/resume, mid-work steering, cancellation, `Signal` routing, and `start == recover` restart continuity.
- **`--suite live` (real frontier harness):** Runs pluggable native harnesses (`codex`, `claude`, `gemini`, `acp`) inside real `sourdough-server` sandboxes against real artifact delivery and natural `exit 0` completion, reporting lossless model/token/cost metrics from `Run` records.

```sh
python -m evals.run_evals --suite dev
python -m evals.run_evals --suite live --harness codex --model gpt-6-luna
```
