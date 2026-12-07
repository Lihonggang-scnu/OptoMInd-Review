# Explicit recovery of undispatched reading claims

Progressive planning supports `--recover-unpaid-directed-claims MANIFEST.json`
with `--run --resume` in the same output directory. This operational option
does not change prompts, scientific task contracts, retry policy, or budgets.
It releases the specified orphan claims through `DirectedReadingStore.release_task`;
subsequent reading uses the normal model client, accounting, and supervision.

The `directed.unpaid_claim_recovery.v1` manifest binds the review, a hashed
owner process record, a hashed independent gate attestation, and explicit claims.
Each claim includes `task_id`, `task_hash`, `source_hash`, `canonical_paper_id`,
`claim_updated_at`, `gate`, `call_id`, and `request_sha256`. The gate's original
binding/source must match its exited owner. A live owner, changed claim version,
approved request, physical invocation marker, response, or invocation error
blocks recovery. PID reuse is checked by process creation time and binding
command line; recovery never signals processes. The entire set is validated
before release, and each release atomically checks the original claim version.

Receipts live under `<output-dir>/directed_claim_recovery/<manifest-sha256>.json`.
A completed receipt is terminal even after another run claims the task.
Interrupted progress uses the existing native `task_released` events to avoid
releasing a newly claimed task. Original gates, attempts, partial readings, and
task content remain unchanged. Recovery creates no successful reading and
does not recover an unavailable source or authorize a model call.
