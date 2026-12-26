"""Tests run_untrusted(mode="docker") against a REAL engine: escape attempts, limits, clean-up, host disk use.
Usage: python test_docker_mode.py [module file]      Prints one line per test and a JSON summary; exit 1 if one fails.
Written before the fixed version existed; the same tests run against the published v4."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

path = Path(sys.argv[1] if len(sys.argv) > 1 else "run_untrusted.py").resolve()
spec = importlib.util.spec_from_file_location("ru", path)
ru = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ru)
IMAGE = ru.IMAGE
results = []


def run(code, **kw):
    kw.setdefault("timeout_s", 20)
    return ru.run_untrusted(code, mode="docker", **kw)


def out(code, **kw):
    r = run(code, **kw)
    return r["stdout"].strip() if r["exit_code"] == 0 else f"exit {r['exit_code']}: {r['stderr'][-200:]}"


def sh(*a, **kw):
    return subprocess.run(a, capture_output=True, text=True, **kw)


def ours():
    """Containers of this image that still exist, running or not."""
    return sh("docker", "ps", "-aq", "--filter", f"ancestor={IMAGE}").stdout.split()


def test(f):
    t0 = time.time()
    try:
        ok, info = f()
    except Exception:
        ok, info = False, traceback.format_exc().strip().splitlines()[-1]
    results.append({"name": f.__name__, "ok": bool(ok), "info": str(info)[:260], "s": round(time.time() - t0, 1)})
    print(("ok   " if ok else "FAIL ") + f.__name__, "|", results[-1]["info"], f"({results[-1]['s']} s)", flush=True)
    left = ours()                                    # one test's leftovers must not fail the next one
    if left:
        sh("docker", "rm", "-f", *left)


def eq(got, want):
    return got == want, repr(got)


def TRY(stmt):
    return f"try:\n    {stmt}\n    print('open')\nexcept OSError as e:\n    print('blocked')"


# ---- it works at all
@test
def benign_code(): return eq(out("print(sum(range(10)))"), "45")
@test
def stdin_reaches_the_code(): return eq(out("print(input()[::-1])", stdin="abc\n"), "cba")
@test
def exit_code_and_traceback():
    r = run("raise ValueError('boom')")
    return eq((r["exit_code"], r["stderr"].strip().splitlines()[-1:]), (1, ["ValueError: boom"]))
@test
def strict_umask_on_the_host():
    old = os.umask(0o077)
    try: return eq(out("print('read')"), "read")
    finally: os.umask(old)

# ---- escape attempts
@test
def no_network_tcp(): return eq(out(TRY("import socket; socket.create_connection(('1.1.1.1', 53), 3)")), "blocked")
@test
def no_network_dns(): return eq(out(TRY("import socket; socket.gethostbyname('example.com')")), "blocked")
@test
def root_filesystem_read_only(): return eq(out("\n".join(TRY(f"open({p!r}, 'w')") for p in ("/usr/x", "/etc/x", "/sbx/x", "/sbx/main.py"))).split(), ["blocked"] * 4)
@test
def not_root_and_no_capabilities(): return eq(out("import os\nprint(os.getuid(), [l.split()[1] for l in open('/proc/self/status') if l[:6] in ('CapEff', 'CapBnd', 'NoNewP')])"), "65534 ['0000000000000000', '0000000000000000', '1']")
@test
def host_files_not_visible():
    f = Path(tempfile.gettempdir()) / "host_secret.txt"
    f.write_text("secret")
    try: return eq(out(f"import os\nprint(os.path.exists({str(f)!r}), os.path.exists('/var/run/docker.sock'))"), "False False")
    finally: f.unlink()
@test
def host_env_not_visible():
    os.environ["SECRET_TOKEN"] = "sk-test"
    return eq(out("import os\nprint('SECRET_TOKEN' in os.environ)"), "False")
@test
def proxy_password_from_docker_config_not_visible():
    # The docker CLI copies "proxies" from its config file into every container it creates.
    d = tempfile.mkdtemp()
    Path(d, "config.json").write_text(json.dumps({"proxies": {"default": {"httpProxy": "http://user:pw-secret@proxy:3128", "allProxy": "http://user:pw-secret@proxy:3128"}}}))
    os.environ["DOCKER_CONFIG"] = d
    try: return eq(out("import os\nprint([k for k, v in os.environ.items() if 'pw-secret' in v])"), "[]")
    finally: del os.environ["DOCKER_CONFIG"]
@test
def no_program_runs_from_tmp(): return eq(out(TRY("import os, subprocess; open('/tmp/x', 'w').write('#!/bin/sh\\necho hi'); os.chmod('/tmp/x', 0o755); subprocess.run(['/tmp/x'], check=True)")), "blocked")

# ---- limits
@test
def memory_limit():
    r = run("b = bytearray(2 << 30)\nprint('allocated')", mem_mb=128)
    return r["exit_code"] != 0 and "allocated" not in r["stdout"], (r["exit_code"], r["timed_out"])
@test
def process_limit(): return eq(out("import subprocess, sys\nn = 0\ntry:\n    ps = []\n    for i in range(300):\n        ps.append(subprocess.Popen(['sleep', '5'])); n += 1\nexcept OSError:\n    pass\nprint(n < 64)"), "True")
@test
def tmp_size_limit(): return eq(out(TRY("open('/tmp/big', 'wb').write(b'x' * (80 << 20))")), "blocked")
@test
def busy_loop_is_stopped():
    t0 = time.time()
    r = run("while True: pass", timeout_s=3)
    return r["timed_out"] and time.time() - t0 < 15 and not ours(), (r["timed_out"], round(time.time() - t0, 1), "left:", len(ours()))
@test
def ignoring_sigterm_does_not_help():
    r = run("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nwhile True: time.sleep(1)", timeout_s=3)
    return r["timed_out"] and not ours(), (r["timed_out"], "left:", len(ours()))
@test
def background_child_does_not_outlive_the_run():
    r = run("import subprocess\nsubprocess.Popen(['sleep', '60'])\nprint('done')")
    return r["stdout"].strip() == "done" and not ours(), (r["stdout"].strip(), r["timed_out"], "left:", len(ours()))
@test
def very_short_timeout_leaves_no_container():
    # The timeout can hit while the engine is still creating the container.
    n = 0
    for t in (0.02, 0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.6):
        run("while True: pass", timeout_s=t)
    time.sleep(3)
    n = len(ours())
    return n == 0, f"{n} of 8 containers still there 3 s after the runs"

# ---- output
class Peak(threading.Thread):
    """Most bytes seen in the host's temp dir (sbx-*) and in the engine's log files while code runs."""
    def __init__(self):
        super().__init__(daemon=True); self.stop = False; self.tmp = self.log = 0
        self.root = sh("docker", "info", "-f", "{{.DockerRootDir}}").stdout.strip()
        self.sudo = [] if getattr(os, "geteuid", lambda: 0)() == 0 else ["sudo", "-n"]
    def run(self):
        while not self.stop:
            n = 0
            for f in Path(tempfile.gettempdir()).glob("sbx-*/*"):
                try: n += f.stat().st_size
                except OSError: pass
            self.tmp = max(self.tmp, n)
            r = sh(*self.sudo, "sh", "-c", f"cat {self.root}/containers/*/*-json.log* 2>/dev/null | wc -c")
            if r.returncode == 0: self.log = max(self.log, int(r.stdout or 0))
            time.sleep(0.2)
FLOOD = "import os\nb = b'x' * (1 << 20)\nwhile True: os.write(1, b)"
@test
def output_flood_does_not_fill_the_host_disk():
    p = Peak(); p.start()
    r = run(FLOOD, timeout_s=5, out_mb=1)
    p.stop = True; p.join()
    return p.tmp < 3 << 20 and p.log < 3 << 20 and len(r["stdout"]) <= 1 << 20, f"5 s flood, 1 MB cap: temp files {p.tmp >> 20} MB, engine log {p.log >> 20} MB, returned {len(r['stdout'])}"
@test
def output_flood_does_not_fill_the_memory():
    code = f"import importlib.util, resource\ns = importlib.util.spec_from_file_location('ru', {str(path)!r}); m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\nm.run_untrusted({FLOOD!r}, mode='docker', timeout_s=5)\nprint(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)"
    r = sh(sys.executable, "-c", code)
    mb = int(r.stdout.strip() or 99999)
    return mb < 100, f"caller peaked at {mb} MB {r.stderr[-150:]}"
@test
def long_output_does_not_break_the_program():
    r = run("import sys\nfor i in range(40): print('x' * 100_000)\nsys.exit(7)", out_mb=1)
    return eq((r["exit_code"], r["timed_out"], len(r["stdout"])), (7, False, 1 << 20))
@test
def large_unread_input_does_not_hang():
    r = run("print('ok')", stdin="x" * 5_000_000)
    return eq((r["stdout"].strip(), r["timed_out"]), ("ok", False))
@test
def eight_at_once():
    got = [None] * 8
    def one(i): got[i] = out(f"print({i} * {i})")
    ts = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    for t in ts: t.start()
    for t in ts: t.join()
    return eq(got, [str(i * i) for i in range(8)])
@test
def cut_output_is_reported():
    r = run("print('x' * 3_000_000)", out_mb=1)
    return bool(r.get("truncated")), {k: (v if not isinstance(v, str) else len(v)) for k, v in r.items()}

# ---- a broken sandbox must not look like broken code
@test
def missing_image_is_an_error_not_a_result():
    old = ru.IMAGE
    ru.IMAGE = "dejadone.invalid/no-such-image:1"
    try: r = run("print(1)")
    except Exception as e: return True, f"raised {type(e).__name__}"
    finally: ru.IMAGE = old
    return False, f"returned exit_code {r['exit_code']} like a failing program"
@test
def container_that_cannot_start_is_an_error_not_a_result():
    old = ru.IMAGE
    ru.IMAGE = "hello-world"                         # a real image, but without python
    try: r = run("print(1)")
    except Exception as e: return True, f"raised {type(e).__name__}: {str(e)[:120]}"
    finally:
        ru.IMAGE = old
        left = sh("docker", "ps", "-aq", "--filter", "ancestor=hello-world").stdout.split()
        if left: sh("docker", "rm", "-f", *left)
    return False, f"returned exit_code {r['exit_code']} like a failing program"
@test
def missing_engine_is_an_error_not_a_result():
    old = os.environ["PATH"]
    os.environ["PATH"] = "/nonexistent"
    try: r = run("print(1)")
    except Exception as e: return True, f"raised {type(e).__name__}"
    finally: os.environ["PATH"] = old
    return False, f"returned {r}"

def why(code="print(1)", **kw):
    """-> the reason of the SandboxError, or the result if the runner claims there is one"""
    try: r = run(code, **kw)
    except ru.SandboxError as e: return getattr(e, "reason", f"no reason: {str(e)[:80]}")
    except Exception as e: return f"no reason: {type(e).__name__}"
    return f"returned exit_code {r['exit_code']}, timed_out {r['timed_out']}, stdout {r['stdout'][:20]!r}"
@test
def result_names_the_engine_version():
    want, got = sh("docker", "version", "-f", "{{.Server.Version}}").stdout.strip(), run("print(1)").get("engine_version")
    return want == got, f"{got} / engine says {want}"
@test
def docker_that_does_nothing_and_exits_0():
    old = os.environ["PATH"]
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "docker"; f.write_text("#!/bin/sh\nexit 0\n"); f.chmod(0o755); os.environ["PATH"] = d + os.pathsep + old
        try: got = why()
        finally: os.environ["PATH"] = old
    return got == "engine_protocol_invalid", got
@test
def socket_that_accepts_and_closes_twice_in_a_row():
    import socket
    first = run("print(1)")["exit_code"]             # a good run first: its engine version must not be reused
    s = socket.create_server(("127.0.0.1", 0)); hits = []
    def close_all():
        while True:
            try: c, _ = s.accept()
            except OSError: return
            hits.append(1); c.close()
    threading.Thread(target=close_all, daemon=True).start()
    os.environ["DOCKER_HOST"] = f"tcp://127.0.0.1:{s.getsockname()[1]}"
    try: a = why(); n = len(hits); b = why(); m = len(hits) - n
    finally: del os.environ["DOCKER_HOST"]; s.close()
    return first == 0 and a == b == "engine_unreachable" and n > 0 and m > 0, f"{a} / {b}, connections {n} and {m}"
@test
def missing_image_names_its_reason():
    old, ru.IMAGE = ru.IMAGE, "localhost/dejadone-does-not-exist:1"
    try: got = why()
    finally: ru.IMAGE = old
    return got == "image_missing", got
if os.environ.get("STOP_ENGINE"):                    # last: takes the engine down while the code runs
    @test
    def engine_stopped_in_the_middle_of_a_run():
        got = []; t = threading.Thread(target=lambda: got.append(why("import time; print('hi', flush=True); time.sleep(30)", timeout_s=25)))
        t.start(); time.sleep(4); sh("sudo", "systemctl", "stop", "docker.socket", "docker"); t.join(60)
        sh("sudo", "systemctl", "start", "docker"); left = ours()
        if left: sh("docker", "rm", "-f", *left)
        return got == ["engine_unreachable"], f"{got}, containers left after the engine came back: {len(left)}"

bad = [r["name"] for r in results if not r["ok"]]
print(f"{len(results) - len(bad)}/{len(results)} passed", "| failed: " + ", ".join(bad) if bad else "")
if os.environ.get("RESULTS"):
    Path(os.environ["RESULTS"]).write_text(json.dumps(results))
sys.exit(bool(bad))
