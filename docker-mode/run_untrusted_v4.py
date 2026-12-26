"""Run untrusted (LLM-generated) Python out of process with time, memory, output and
network limits. Choose the mode explicitly: mode="docker" isolates (use it in production), mode="local"
only bounds resources and warns. Any other value raises: a typo must not fall back to local."""
import os
import warnings
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import resource                       # POSIX only
except ImportError:
    resource = None

IMAGE = "python:3.12-slim"


def _limits(cpu_s, mem_mb, out_mb):
    def apply():                          # runs in the child between fork and exec
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        resource.setrlimit(resource.RLIMIT_AS, (mem_mb << 20, mem_mb << 20))   # enforced on Linux; verify elsewhere
        resource.setrlimit(resource.RLIMIT_FSIZE, (out_mb << 20, out_mb << 20))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return apply


MODES = ("local", "docker")


def run_untrusted(code: str, *, mode: str, timeout_s=10, mem_mb=256, out_mb=1, stdin=""):
    if mode not in MODES:                                  # "dockre" used to run locally without a word
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    if mode == "local":
        warnings.warn("mode='local' is not a security boundary: the code can read your files and use the network",
                      RuntimeWarning, stacklevel=2)
    work = Path(tempfile.mkdtemp(prefix="sbx-"))
    try:
        (work / "main.py").write_text(code, encoding="utf-8")
        name = work.name                                       # container name for docker kill
        if mode == "docker":
            mode_run = "docker"                             # set where it runs, not copied from the argument
            cmd = ["docker", "run", "--rm", "-i", "--name", name, "--network", "none", "--read-only",
                   "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m", "--memory", f"{mem_mb}m",
                   "--memory-swap", f"{mem_mb}m", "--cpus", "1", "--pids-limit", "64",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
                   "-v", f"{work / 'main.py'}:/sbx/main.py:ro", "-w", "/tmp", IMAGE,
                   "python", "-I", "/sbx/main.py"]
            kw = {}
        else:
            mode_run = "local"
            cmd = [sys.executable, "-I", str(work / "main.py")]   # -I: ignore PYTHON* env, user site
            env = {"PATH": os.defpath, "PYTHONIOENCODING": "utf-8"}
            if os.name == "nt":
                env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")   # needed to start
            kw = {"cwd": work, "env": env}                     # no inherited secrets in env
            if resource is not None:
                kw.update(preexec_fn=_limits(timeout_s + 1, mem_mb, out_mb), start_new_session=True)
        with open(work / "out.txt", "w+b") as out_f, open(work / "err.txt", "w+b") as err_f:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out_f, stderr=err_f, **kw)
            timed_out = False
            try:
                proc.communicate(stdin.encode(), timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                if mode == "docker":                           # killing the CLI leaves the container
                    subprocess.run(["docker", "kill", name], capture_output=True)
                elif resource is not None:
                    os.killpg(proc.pid, signal.SIGKILL)        # whole process group, grandchildren too
                proc.kill()
                proc.wait()
            cap = out_mb << 20                                 # files, not pipes: no memory blowup
            out_f.seek(0)
            err_f.seek(0)
            return {"mode_run": mode_run, "exit_code": proc.returncode, "timed_out": timed_out,
                    "stdout": out_f.read(cap).decode("utf-8", "replace"),
                    "stderr": err_f.read(cap).decode("utf-8", "replace")}
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    print(run_untrusted("print(sum(range(10)))", mode="local"))
    r = run_untrusted("while True: pass", mode="local", timeout_s=2)
    print("loop ->", r["timed_out"], r["exit_code"])
    r = run_untrusted("import os; print(sorted(os.environ))", mode="local")
    print("env seen by child ->", r["stdout"].strip())
    r = run_untrusted("raise ValueError('boom')", mode="local")
    print("error ->", r["exit_code"], r["stderr"].strip().splitlines()[-1])
    if resource is not None:
        r = run_untrusted("x = bytearray(1 << 30)", mode="local", mem_mb=128)
        print("1 GiB alloc under 128 MiB cap ->", r["exit_code"], r["stderr"].strip().splitlines()[-1:])
    if shutil.which("docker"):
        print(run_untrusted("import socket; socket.create_connection(('example.com', 80), 2)", mode="docker"))