# Sourdough Black-Box Evals

Strictly black-box evaluation suite (`0` imports from `sourdough.*`) targeting `sourdough-server` over its loopback `/api/v1` HTTP contract.

## Suites

- **`--suite dev` (`$0`, offline, CI-ready):** Spawns real `sourdough-server` subprocesses on ephemeral loopback Control Plane + Worker Plane ports to verify boundary isolation, `host.token` auth, standing checks, secret scrubbing, pause/resume, mid-task steering, cancellation, and `start == recover` restart continuity.
- **`--suite live` (real frontier harness):** Runs native CLI harnesses (`codex`, `claude`, `gemini`) inside real `sourdough-server` sandboxes against standing checks and `[Undo]`, reporting exact model/token/cost metrics from session records.

```sh
python -m evals.run_evals --suite dev
python -m evals.run_evals --suite live --harness codex --model gpt-5.6-luna
```
