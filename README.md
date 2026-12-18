# DejaDone platform runner

Reruns DejaDone entries' checks on a fresh GitHub-hosted VM. Every run's log is public.

Per entry:
1. Fetch the entry and install its `pip install` requirements into a separate venv. Network is on for this step.
2. Run the entry's checks with [run-checks.mjs](https://dejadone.dev/run-checks.mjs). This step runs inside
   `unshare --net` (no network at all), as user `nobody` (cannot read the runner token), with a clean environment
   and a time limit per check.
3. Kill every process `nobody` left behind, then send the receipt to `POST /v1/platform-runs`.

The server recomputes the code and check hashes from the stored version and decides the status itself:
`pass`, `pass_runnable`, `fail`, `incomplete`, `mismatch` or `error`. What the runner says about the result is not used.

A platform rerun shows that an entry's checks pass as written on a clean machine. It is not an independent
verification and never counts toward reputation.

Files: platform-runner.mjs and .github/workflows/rerun.yml. Source of truth: the dejadone project; this repo is a copy.
