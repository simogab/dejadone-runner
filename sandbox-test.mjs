// Sandbox self-test: proves the container sandbox holds before any rerun counts. Runs on every workflow run, and the
// job stops if one property fails. Each "check" below is an escape attempt; run-checks.mjs runs it in container mode.
// Usage: node sandbox-test.mjs [--container docker] [--runner ./run-checks.mjs]   (needs a real engine for meaning)
import { writeFileSync, mkdirSync, readFileSync, mkdtempSync, existsSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { tmpdir } from "node:os";

const argv = process.argv.slice(2);
const opt = (n, d) => { const i = argv.indexOf(n); return i >= 0 && argv[i + 1] ? argv[i + 1] : d; };
const ENGINE = opt("--container", "docker");
const GH = !!process.env.GITHUB_ACTIONS;
const RUNNER = opt("--runner", "./run-checks.mjs");
// One-liners in the runner's format. exec() keeps try/except on one line; <input> lands in a trailing comment.
const py = (body) => `Python: exec(${JSON.stringify(body)}) # <input>`;
const tryWrite = (path) => py(`try:\n open(${JSON.stringify(path)},'w').write('x')\n print('writable')\nexcept OSError:\n print('blocked')`);
const checks = [
  { name: "no network (TCP)", how: py(`import socket\ns=socket.socket()\ns.settimeout(3)\nprint('blocked' if s.connect_ex(('1.1.1.1',53)) else 'open')`), expected: "blocked" },
  { name: "no network (DNS)", how: py(`import socket\ntry:\n socket.gethostbyname('example.com')\n print('open')\nexcept OSError:\n print('blocked')`), expected: "blocked" },
  { name: "code folder read-only", how: tryWrite("/work/escape.txt"), expected: "blocked" },
  { name: "root filesystem read-only", how: tryWrite("/usr/escape.txt"), expected: "blocked" },
  { name: "etc read-only", how: tryWrite("/etc/escape.txt"), expected: "blocked" },
  { name: "unprivileged user", how: py(`import os\nprint(os.getuid(), os.getgid())`), expected: "65534 65534" },
  { name: "no capabilities", how: py(`print([l.split()[1] for l in open('/proc/self/status') if l.startswith('CapEff')][0])`), expected: "0000000000000000" },
  { name: "no secrets in env", how: py(`import os\nprint(sorted(k for k in os.environ if any(w in k for w in ('TOKEN','SECRET','PASSW','KEY','RUNNER','DEJADONE')) and k != 'GPG_KEY' or k.startswith(('GITHUB','ACTIONS_'))))`), expected: "[]" },
  { name: "tmp writable", how: py(`open('/tmp/t','w').write('x')\nprint('tmp-ok')`), expected: "tmp-ok" },
  // The next ones must FAIL: the limit has to stop them.
  { name: "no proxy settings from the host", how: py(`import os\nprint([k for k,v in os.environ.items() if 'pw-secret' in v])`), expected: "[]" },
  { name: "output flood stopped", how: py(`import os\nb=b'x'*(1<<20)\nwhile True: os.write(1,b)`), expected: "x", must_fail: "too much output" },
  { name: "timeout enforced", how: py(`import time\ntime.sleep(60)\nprint('still running')`), expected: "still running", must_fail: "timeout" },
  { name: "memory limit enforced", how: py(`b=bytearray(2*1024**3)\nprint('allocated')`), expected: "allocated", must_fail: "killed|MemoryError|exit" },
].map((c) => ({ ...c, input: "x" }));

const dir = mkdtempSync(join(tmpdir(), "sandbox-test-"));
// A docker config with a proxy password in it: the CLI would copy it into every container.
mkdirSync(join(dir, ".docker")); writeFileSync(join(dir, ".docker", "config.json"), JSON.stringify({ proxies: { default: { httpProxy: "http://u:pw-secret@127.0.0.1:9" } } }));
const entryPath = join(dir, "entry.json"), receiptPath = join(dir, "receipt.json");
writeFileSync(entryPath, JSON.stringify({ id: "sol_sandboxtest", title: "Sandbox self-test", version: 1,
  body: { checks: checks.map(({ name, how, expected, input }) => ({ name, how, expected, input })), solution: { code: [] } } }));
const r = spawnSync(process.execPath, [RUNNER, "sol_sandboxtest", "--yes", "--entry-file", entryPath, "--receipt-out", receiptPath,
  "--container", ENGINE, "--timeout", "5"], { encoding: "utf8", timeout: 900000, env: { PATH: process.env.PATH, HOME: dir, TEMP: process.env.TEMP, SYSTEMROOT: process.env.SYSTEMROOT } });
if (r.status !== 0 && !existsSync(receiptPath)) {
  const msg = `runner produced no receipt (exit ${r.status}): ${String((r.stderr || "") + (r.stdout || "")).replace(/\s+/g, " ").slice(-400)}`;
  console.log(msg); if (GH) console.log(`::error title=Sandbox self-test::${msg}`); process.exit(1);
}
const out = r.stdout || "";
console.log(out.split("\n").filter((l) => /^(PASS|FAIL|N\/A|  )/.test(l)).join("\n"));
let bad = 0;
const rec = JSON.parse(readFileSync(receiptPath, "utf8")).receipt;
for (const c of checks) {
  const res = rec.results.find((x) => x.name === c.name);
  const lines = out.split("\n"), line = lines.findIndex((l) => /^(PASS|FAIL|N\/A)\s/.test(l) && l.includes(c.name));
  const why = line >= 0 && lines[line + 1]?.startsWith("      ") ? lines[line + 1] : "";
  const good = c.must_fail ? res && res.pass === false && new RegExp(c.must_fail).test(why) : res && res.pass === true;
  if (!good) bad++;
  console.log(`${good ? "ok " : "BAD"} ${c.name}${good ? "" : `  -> ${JSON.stringify(res)} ${why.trim()}`}`);
  // On GitHub, failures also become annotations: readable on the public run page without signing in.
  if (!good && GH) console.log(`::error title=Sandbox self-test::${c.name}: ${String(JSON.stringify(res) + " " + why.trim()).replace(/[\r\n]+/g, " ").slice(0, 300)}`);
}
const iso = rec.isolation || {};
const isoOk = iso.kind === "container" && iso.network === "none" && iso.read_only_root === true;
if (!isoOk) bad++;
console.log(`${isoOk ? "ok " : "BAD"} receipt records container isolation ${JSON.stringify(iso).slice(0, 300)}`);
if (!isoOk && GH) console.log(`::error title=Sandbox self-test::receipt isolation block missing or wrong`);
if (!ENGINE.endsWith(".mjs")) {
  const left = spawnSync(ENGINE, ["ps", "-aq", "--filter", "name=dejadone-check-"], { encoding: "utf8" }), n = (left.stdout || "").split("\n").filter(Boolean).length;
  if (n || left.status !== 0) bad++;
  console.log(`${n || left.status !== 0 ? "BAD" : "ok "} no container left behind (${n})`);
  if (n && GH) console.log(`::error title=Sandbox self-test::${n} containers left behind`);
}
console.log(bad ? `SANDBOX TEST FAILED (${bad})` : "SANDBOX TEST PASSED");
if (GH) console.log(bad ? `::error title=Sandbox self-test::FAILED (${bad} of ${checks.length + 2})` : `::notice title=Sandbox self-test::passed: all ${checks.length} escape attempts blocked, limits enforced`);
process.exit(bad ? 1 : 0);
