// DejaDone platform runner: rerun entries' checks in a clean, offline sandbox and record the result.
//
// Where it runs: a GitHub Actions job in a public repo (fresh Ubuntu VM per run, public logs).
// Container mode (default): first sandbox-test.mjs tries 11 escapes (network, writes, user, capabilities, secrets,
// timeout, memory) through the same run-checks.mjs; if one succeeds, nothing is run or posted. Then per entry
// run-checks.mjs --container docker runs every check in its own throwaway container: no network, read-only root,
// read-only code, 1 CPU, 512 MB, 128 processes, user 65534, no capabilities. Requirements are installed as wheels
// in a separate container. The receipt records all of it (receipt.isolation).
// --no-container: the older mode (unshare --net + user nobody on the VM), kept as a fallback.
// The server recomputes the hashes and derives pass/fail itself; this script's word is not trusted.
//
// Usage:  RUNNER_TOKEN=... node platform-runner.mjs [--limit 10] [--base https://dejadone.dev] [--no-container]
//         node platform-runner.mjs --local [--post] [--only sol_x]   (testing on a dev machine: NO isolation)
import { mkdirSync, writeFileSync, readFileSync, existsSync, chmodSync, rmSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { tmpdir } from "node:os";

const argv = process.argv.slice(2);
const flag = (n) => argv.includes(n);
const opt = (n, d) => { const i = argv.indexOf(n); return i >= 0 && argv[i + 1] ? argv[i + 1] : d; };
const BASE = opt("--base", "https://dejadone.dev").replace(/\/$/, "");
const LOCAL = flag("--local");
const POST = !LOCAL || flag("--post");
const TOKEN = process.env.RUNNER_TOKEN || "";
const H = { "X-DejaDone-Internal": "1" };
if (POST && !TOKEN) { console.error("RUNNER_TOKEN is not set."); process.exit(2); }

const LOG_URL = process.env.GITHUB_RUN_ID
  ? `${process.env.GITHUB_SERVER_URL}/${process.env.GITHUB_REPOSITORY}/actions/runs/${process.env.GITHUB_RUN_ID}` : null;
const CONTAINER = !LOCAL && !flag("--no-container");
const EXECUTOR = LOCAL ? "local-test (no isolation)" : "github-actions";
const SANDBOX = LOCAL ? "local test, no isolation" : CONTAINER
  ? "fresh VM, container per check: no network, read-only, limits, self-test passed"
  : "fresh VM + unshare --net + user nobody + timeout";

const work = join(tmpdir(), `prn-${Date.now()}`);
mkdirSync(work, { recursive: true });
const runner = join(work, "run-checks.mjs");
writeFileSync(runner, await (await fetch(`${BASE}/run-checks.mjs`, { headers: H })).text());

const sh0 = (cmd, args, o = {}) => spawnSync(cmd, args, { encoding: "utf8", timeout: 900000, maxBuffer: 8 << 20, ...o });
if (CONTAINER) {
  // The sandbox must prove itself on this machine, with this runner, before any entry runs.
  const t = sh0(process.execPath, [new URL("./sandbox-test.mjs", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1"),
    "--container", "docker", "--runner", runner]);
  console.log((t.stdout || "") + (t.stderr || ""));
  if (t.status !== 0) {
    if (!/::error/.test(t.stdout || "")) console.log(`::error title=Sandbox self-test::exit ${t.status}: ${String((t.stderr || "") + (t.stdout || "")).replace(/\s+/g, " ").slice(-400)}`);
    console.error("Sandbox self-test failed: nothing runs, nothing is posted."); process.exit(1);
  }
}

const only = opt("--only", "");
const queue = only ? { entries: [{ id: only }] }
  : await (await fetch(`${BASE}/v1/platform-runs/queue?limit=${opt("--limit", "10")}`, { headers: H })).json();
console.log(`${queue.entries.length} entr${queue.entries.length === 1 ? "y" : "ies"} to run.`);

const sh = (cmd, args, o = {}) => spawnSync(cmd, args, { encoding: "utf8", timeout: 300000, maxBuffer: 8 << 20, ...o });
let ok = 0, bad = 0;
for (const { id } of queue.entries) {
  if (!/^sol_[a-z0-9]+$/.test(id)) continue;
  const dir = join(work, id);
  mkdirSync(dir, { recursive: true });
  const entry = await (await fetch(`${BASE}/v1/solutions/${id}`, { headers: H })).json();
  writeFileSync(join(dir, "entry.json"), JSON.stringify(entry));

  // Requirements: only `pip install <name>` lines, installed into a folder the offline run can import from.
  const pkgs = [...new Set((entry.body?.requirements || []).flatMap((q) => [...String(q).matchAll(/pip install ([A-Za-z0-9_.\-=<>~]+)/g)].map((m) => m[1])))].slice(0, 10);
  // A venv per entry: run-checks starts Python with -E (ignores PYTHONPATH), but a venv first on PATH still works.
  const venv = join(dir, "venv"), win = process.platform === "win32";
  const vbin = join(venv, win ? "Scripts" : "bin");
  let PATHV = process.env.PATH;
  if (pkgs.length && !CONTAINER) {
    sh(win ? "python" : "python3", ["-m", "venv", venv]);
    const r = sh(join(vbin, win ? "python.exe" : "python"), ["-m", "pip", "install", "--quiet", "--disable-pip-version-check", ...pkgs]);
    console.log(`  ${id}: pip ${pkgs.join(" ")} -> ${r.status === 0 ? "ok" : "FAILED " + (r.stderr || "").slice(0, 200)}`);
    PATHV = vbin + (win ? ";" : ":") + process.env.PATH;
  }

  const receiptPath = join(dir, "receipt.json");
  const args = [runner, id, "--yes", "--entry-file", join(dir, "entry.json"), "--receipt-out", receiptPath, "--sandbox", SANDBOX, "--timeout", "20",
    ...(CONTAINER ? ["--container", "docker"] : [])];
  const cleanEnv = { PATH: PATHV, HOME: dir, ...(pkgs.length ? { VIRTUAL_ENV: venv } : {}), ...(win ? { SystemRoot: process.env.SystemRoot } : {}) };
  let run;
  if (LOCAL) run = sh(process.execPath, args, { env: cleanEnv });
  else if (CONTAINER) run = sh(process.execPath, args, { env: cleanEnv, timeout: 1800000 }); // checks run in containers, not here
  else {
    chmodSync(work, 0o777); chmodSync(dir, 0o777);
    const envArgs = Object.entries(cleanEnv).map(([k, v]) => `${k}=${v}`);
    run = sh("sudo", ["unshare", "--net", "--", "sudo", "-u", "nobody", "env", "-i", ...envArgs, process.execPath, ...args]);
    sh("sudo", ["pkill", "-9", "-u", "nobody"]); // nothing the checks started survives to touch the receipt
  }
  process.stdout.write((run.stdout || "").split("\n").filter((l) => /PASS|FAIL|checks passed|Environment|install/.test(l)).map((l) => `  ${id}: ${l}`).join("\n") + "\n");
  const inst = /install failed[^\n]*/.exec(run.stdout || "");
  if (inst && process.env.GITHUB_ACTIONS) console.log(`::warning title=${id}::${inst[0].slice(0, 300)}`);
  if (!existsSync(receiptPath)) {
    console.log(`  ${id}: no receipt (${(run.stderr || "").slice(0, 200)})`); bad++;
    if (process.env.GITHUB_ACTIONS) console.log(`::warning title=${id}::no receipt: ${String(run.stderr || run.stdout || "").replace(/\s+/g, " ").slice(-300)}`);
    continue;
  }
  const rec = JSON.parse(readFileSync(receiptPath, "utf8"));
  if (!POST) { console.log(`  ${id}: receipt written, not posted (--local without --post).`); continue; }
  const res = await fetch(`${BASE}/v1/platform-runs`, {
    method: "POST", headers: { ...H, "Content-Type": "application/json", Authorization: `Bearer ${TOKEN}` },
    body: JSON.stringify({ solution_id: id, version: rec.version, receipt: rec.receipt, executor: EXECUTOR, log_url: LOG_URL }),
  }).then((r) => r.json());
  console.log(`  ${id}: recorded ${res.status ?? JSON.stringify(res).slice(0, 200)} (${res.checks_passed}/${res.checks_total} of ${res.checks_in_entry})`);
  res.recorded ? ok++ : bad++;
}
rmSync(work, { recursive: true, force: true });
console.log(`Done: ${ok} recorded, ${bad} problems.`);
if (process.env.GITHUB_ACTIONS) console.log(`::notice title=Reruns::${ok} entries recorded, ${bad} problems`);
