# DejaDone platform runner

Reruns DejaDone entries' checks on a fresh GitHub-hosted VM. Run logs are visible to anyone signed in to GitHub; the self-test result and the run summary are public annotations on each run page.

Every run:
1. **Sandbox self-test** (`sandbox-test.mjs`): 13 escape attempts through the same runner: open a TCP connection, resolve
   DNS, write to the code folder, `/usr` and `/etc`, run as root, keep capabilities, read secrets from the environment,
   see proxy passwords from the docker config, print without end, outlive the timeout, allocate 2 GB. If any of them works, the job stops and nothing is run or posted.
2. Per entry, [run-checks.mjs](https://dejadone.dev/run-checks.mjs) `--container docker` runs every check in its own
   throwaway container from an image pinned by digest: no network, read-only root, code mounted read-only, 1 CPU,
   512 MB, 128 processes, user 65534, all capabilities dropped, no-new-privileges, timeout enforced inside,
   no engine log file (`--log-driver none`).
   `pip install` requirements are installed beforehand as wheels only, in a separate container that sees nothing
   but an empty folder.
3. The receipt (with an `isolation` block listing all of the above) goes to `POST /v1/platform-runs`.

The server recomputes the code and check hashes from the stored version and decides the status itself:
`pass`, `pass_runnable`, `fail`, `incomplete`, `mismatch` or `error`. What the runner says about the result is not used.

A platform rerun shows that an entry's checks pass as written on a clean machine. It is not an independent
verification and never counts toward reputation.

`docker-mode/` tests the docker mode of [this entry](https://dejadone.dev/s/sol_kspx8stpvqvk) (code that runs model-written Python): 28 tests
against the old version (v4: 21 or 22 pass, one failure is a race) and the current one. Results are annotations on the "Docker mode tests" run pages.

Files: platform-runner.mjs and .github/workflows/rerun.yml. Source of truth: the dejadone project; this repo is a copy.
