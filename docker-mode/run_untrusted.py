"""Run untrusted (LLM-generated) Python out of process with time, memory, output and
network limits. Choose the mode explicitly: mode="docker" isolates (use it in production), mode="local"
only bounds resources and warns. Any other value raises: a typo must not fall back to local.
Raises SandboxError if the container could not be set up: that is not a result of the code."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import warnings
from pathlib import Path

try:
    import resource                       # POSIX only
except ImportError:
    resource = None

IMAGE = "python:3.12-slim"                # pin a digest (python:3.12-slim@sha256:...) for repeatable runs
MODES = ("local", "docker")
PROXY_VARS = [v for n in ("HTTP", "HTTPS", "FTP", "NO", "ALL") for v in (f"{n}_PROXY", f"{n}_proxy".lower())]


class SandboxError(RuntimeError):
    """The sandbox did not start. Says nothing about the code."""


def _limits(cpu_s, mem_mb, file_mb):
    def apply():                          # runs in the child between fork and exec
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        resource.setrlimit(resource.RLIMIT_AS, (mem_mb << 20, mem_mb << 20))   # enforced on Linux; verify elsewhere
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_mb << 20, file_mb << 20))   # files the code writes
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return apply


class _Capped(threading.Thread):
    """Reads a pipe to its end but keeps only the first `cap` bytes: no full disk, no full memory, no blocked writer."""

    def __init__(self, pipe, cap):
        super().__init__(daemon=True)
        self.pipe, self.cap, self.buf, self.truncated = pipe, cap, bytearray(), False
        self.start()

    def run(self):
        with self.pipe:
            while chunk := self.pipe.read1(65536):
                room = self.cap - len(self.buf)
                self.buf += chunk[:room]
                self.truncated |= len(chunk) > room


def _feed(pipe, data):
    try:
        with pipe:
            pipe.write(data)
    except OSError:                       # the code ended without reading its input
        pass


def docker_create_args(name, main_py, mem_mb):
    return ["docker", "create", "-i", "--name", name, "--pull", "never", "--network", "none", "--read-only",
            "--log-driver", "none",       # the default driver also writes all output to a file on the host, uncapped
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m", "--memory", f"{mem_mb}m", "--memory-swap", f"{mem_mb}m",
            "--cpus", "1", "--pids-limit", "64", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534",
            *[x for v in PROXY_VARS for x in ("-e", f"{v}=")],   # else the CLI copies proxies, passwords too, from its config
            "-v", f"{main_py}:/sbx/main.py:ro", "-w", "/tmp", IMAGE, "python", "-I", "/sbx/main.py"]


def _docker(*args, timeout=60):
    try:
        r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SandboxError(f"docker {args[0]}: {e}") from e
    return r


def run_untrusted(code: str, *, mode: str, timeout_s=10, mem_mb=256, out_mb=1, stdin=""):
    if mode not in MODES:                                  # "dockre" used to run locally without a word
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    if mode == "local":
        warnings.warn("mode='local' is not a security boundary: the code can read your files and use the network",
                      RuntimeWarning, stacklevel=2)
    work = Path(tempfile.mkdtemp(prefix="sbx-"))
    main_py, name, created = work / "main.py", work.name, False
    try:
        main_py.write_text(code, encoding="utf-8")
        if mode == "docker":
            mode_run = "docker"                             # set where it runs, not copied from the argument
            main_py.chmod(0o644)                            # the container user must read it, whatever the umask
            # Create first, then start: a timeout can never hit while the container does not exist yet.
            if _docker("image", "inspect", IMAGE).returncode:
                r = _docker("pull", "-q", IMAGE, timeout=600)
                if r.returncode:
                    raise SandboxError(f"docker pull: {r.stderr.strip()[-300:]}")
            created = True                                  # from here on clean up, even if create itself fails
            r = _docker(*docker_create_args(name, main_py, mem_mb)[1:])
            if r.returncode:
                raise SandboxError(f"docker create: {r.stderr.strip()[-300:]}")
            cmd, kw = ["docker", "start", "-a", "-i", name], {}
        else:
            mode_run = "local"
            cmd = [sys.executable, "-I", str(main_py)]      # -I: ignore PYTHON* env, user site
            env = {"PATH": os.defpath, "PYTHONIOENCODING": "utf-8"}
            if os.name == "nt":
                env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")   # needed to start
            kw = {"cwd": work, "env": env}                  # no inherited secrets in env
            if resource is not None:
                kw.update(preexec_fn=_limits(timeout_s + 1, mem_mb, out_mb), start_new_session=True)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        threading.Thread(target=_feed, args=(proc.stdin, stdin.encode()), daemon=True).start()
        out, err = _Capped(proc.stdout, out_mb << 20), _Capped(proc.stderr, out_mb << 20)
        timed_out = False
        try:
            proc.wait(timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        if mode == "docker":
            state = _docker("inspect", "-f", "{{.State.StartedAt}}", name).stdout
            _docker("rm", "-f", name)                       # stops it if it still runs; killing the CLI would not
            created = False
        elif resource is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)         # whole process group, grandchildren too
            except ProcessLookupError:
                pass
        if timed_out:
            proc.kill()
        proc.wait()
        for t in (out, err):
            t.join(2)                                       # a leftover grandchild (Windows) may keep the pipe open
        if mode == "docker" and not timed_out and state.startswith("0001"):   # zero date: it never started
            raise SandboxError(f"docker start: {bytes(err.buf).decode('utf-8', 'replace').strip()[-300:]}")
        return {"mode_run": mode_run, "exit_code": proc.returncode, "timed_out": timed_out,
                "stdout": bytes(out.buf).decode("utf-8", "replace"), "stderr": bytes(err.buf).decode("utf-8", "replace"),
                "truncated": out.truncated or err.truncated}
    finally:
        if created:
            try:
                _docker("rm", "-f", name)
            except SandboxError:
                pass                                        # keep the first error
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    print(run_untrusted("print(sum(range(10)))", mode="local"))
    r = run_untrusted("while True: pass", mode="local", timeout_s=2)
    print("loop ->", r["timed_out"], r["exit_code"])
    r = run_untrusted("while True: print('x' * 1000)", mode="local", timeout_s=2)
    print("flood ->", len(r["stdout"]), "characters kept, truncated:", r["truncated"])
    if shutil.which("docker"):
        print(run_untrusted("import socket; socket.create_connection(('example.com', 80), 2)", mode="docker"))
