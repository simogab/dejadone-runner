"""run_untrusted(mode="docker") against engines that lie, stay silent or die. No container engine needed: a stand-in answers instead of docker.
Usage: python test_broken_engine.py [module file]      A result dict for code that never ran is the failure we look for."""
import importlib.util, json, subprocess, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("ru", Path(sys.argv[1] if len(sys.argv) > 1 else "run_untrusted.py").resolve())
ru = importlib.util.module_from_spec(spec); spec.loader.exec_module(ru)
REAL, calls = subprocess.Popen, []
GOOD = {"version": (0, "29.1.0", ""), "image": (0, "[]", ""), "create": (0, "a" * 64, ""), "start": (0, "2", ""), "inspect": (0, "2026-12-26T10:00:00Z", ""), "rm": (0, "", ""), "pull": (0, "", "")}
def engine(answers):
    class Fake(REAL):
        def __init__(self, cmd, *a, **k):
            if isinstance(cmd, list) and cmd[0] == "docker":
                calls.append(cmd[1]); c, o, e = answers[cmd[1]]
                cmd = [sys.executable, "-c", f"import sys; sys.stdout.write({o!r}); sys.stderr.write({e!r}); sys.exit({c})"]
            REAL.__init__(self, cmd, *a, **k)
    subprocess.Popen = Fake
def run(**change):
    calls.clear(); engine({**GOOD, **change})
    try: return ru.run_untrusted("print(1+1)", mode="docker", timeout_s=10)
    except ru.SandboxError as e: return getattr(e, "reason", "no reason: " + str(e)[:80])
    finally: subprocess.Popen = REAL
DOWN = (1, "", "Cannot connect to the Docker daemon"); SILENT = (0, "", "")
CASES = [("healthy stand-in gives a result", {}, lambda r: isinstance(r, dict) and r["stdout"] == "2" and r.get("engine_version") == "29.1.0"),
  ("exits 0, always silent", {k: SILENT for k in GOOD}, lambda r: r == "engine_protocol_invalid"),
  ("daemon down", {k: DOWN for k in GOOD}, lambda r: r == "engine_unreachable"),
  ("version answers nonsense", {"version": (0, "hello", "")}, lambda r: r == "engine_protocol_invalid"),
  ("image cannot be pulled", {"image": DOWN, "pull": (1, "", "not found")}, lambda r: r == "image_missing"),
  ("create fails", {"create": (1, "", "no space left")}, lambda r: r == "container_start_failed"),
  ("create gives no id", {"create": SILENT}, lambda r: r == "engine_protocol_invalid"),
  ("dies after create: start and inspect silent", {"start": SILENT, "inspect": SILENT}, lambda r: r == "engine_protocol_invalid"),
  ("goes away after create: inspect fails", {"start": DOWN, "inspect": DOWN, "rm": DOWN}, lambda r: r == "engine_unreachable"),
  ("container never started (zero date)", {"start": (1, "", "exec failed"), "inspect": (0, "0001-01-01T00:00:00Z", "")}, lambda r: r == "container_start_failed"),
  ("the code itself fails: still a result", {"start": (3, "", "boom")}, lambda r: isinstance(r, dict) and r["exit_code"] == 3)]
bad = 0
for name, change, ok in CASES:
    r = run(**change); good = ok(r); bad += not good; print("ok  " if good else "FAIL", name, "|", json.dumps(r)[:150])
a = run(); b = run(**{k: DOWN for k in GOOD}); c = run(**{k: DOWN for k in GOOD}); good = isinstance(a, dict) and b == c == "engine_unreachable"; bad += not good
print("ok  " if good else "FAIL", "engine dies after a good run: both next runs fail, nothing cached |", b, c)
print(f"{len(CASES) + 1 - bad}/{len(CASES) + 1} passed"); sys.exit(bool(bad))
