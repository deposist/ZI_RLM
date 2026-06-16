"""Docker sandbox for executing model-generated Python in the RLM REPL.

The Recursive Language Model lets the generation model write Python code that
inspects a large ``PROMPT`` string and recursively sub-queries the language
model on slices of it. The model-authored code is untrusted, so every
execution happens inside a fresh, network-isolated Docker container with a
read-only root filesystem, a non-root user, and CPU/memory/PID limits.

The in-runner restricted ``__builtins__`` and import allowlist (see
``_RUNNER_SOURCE``) are a *secondary* hardening layer only, NOT a security
boundary: a determined payload can reach the real builtins via the
``__globals__`` of allowlisted pure-Python stdlib functions. The actual
isolation boundary is the OS sandbox (Docker / bubblewrap), so the runner must
never be executed outside it.

Because the sandbox has no network access, recursive ``llm_query`` / ``rlm``
calls cannot reach the language model directly. Instead the in-container runner
resolves them against a **pre-seeded cache** supplied by the host:

1. The host runs the code with an empty cache (a *probe* pass). Every
   ``llm_query`` call records its ``(text, question)`` signature and returns an
   empty string, so the host learns which sub-queries the code wants.
2. The host fulfils those sub-queries by calling the real language model
   (recursively, depth-limited) and builds a signature -> answer cache.
3. The host re-runs the identical code with the cache seeded (a *resolve*
   pass). Now ``llm_query`` returns the real answers and the code can finish,
   producing ``FINAL_ANSWER`` and/or printed output.

This keeps the untrusted code fully offline while still giving it working
recursion, and it is deterministic for any code whose sub-query set does not
depend on earlier sub-query *answers*. When the set does depend on answers, the
host iterates passes until the requested signatures stabilise (bounded by
``max_passes``).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# The runner script executed *inside* the container. It is intentionally
# dependency-free (standard library only) so it works on a bare
# ``python:3.x-slim`` image without installing anything.
_RUNNER_SOURCE = r'''
import builtins
import io
import json
import sys
import traceback
from contextlib import redirect_stdout

with open("/work/payload.json", "r", encoding="utf-8") as _fh:
    _PAYLOAD = json.load(_fh)

PROMPT = _PAYLOAD.get("prompt") or ""
_STATE = _PAYLOAD.get("state") or {}
_CACHE = _PAYLOAD.get("llm_cache") or {}
_DEPTH = int(_PAYLOAD.get("depth") or 0)
_MAX_DEPTH = int(_PAYLOAD.get("max_depth") or 0)

_REQUESTS = []
_REQUEST_KEYS = set()


def _sig(text, question):
    payload = json.dumps([str(text), str(question)], ensure_ascii=False, sort_keys=True)
    import hashlib as _h
    return _h.sha256(payload.encode("utf-8")).hexdigest()


def llm_query(text, question=""):
    """Recursively ask the language model about a slice of context.

    Returns the model's answer as a string. Outside the sandbox the host
    fulfils these calls; inside the sandbox the answer comes from the
    host-seeded cache, or "" during the probe pass.
    """
    key = _sig(text, question)
    if key not in _REQUEST_KEYS:
        _REQUEST_KEYS.add(key)
        _REQUESTS.append(
            {
                "key": key,
                "text": str(text),
                "question": str(question),
                "depth": _DEPTH + 1,
            }
        )
    value = _CACHE.get(key)
    return value if isinstance(value, str) else ""


# rlm() is an alias kept for parity with the paper's naming.
rlm = llm_query


def _jsonable(value, _depth=0):
    if _depth > 6:
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item, _depth + 1) for item in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str):
                out[k] = _jsonable(v, _depth + 1)
        return out
    return None


# NOTE: the restricted builtins + import allowlist below are defense-in-depth
# only, NOT a security boundary — they are bypassable via __globals__ of
# allowlisted stdlib functions. Real isolation is the OS sandbox this runs in.
_SAFE_BUILTINS = {
    name: getattr(builtins, name)
    for name in (
        "abs", "all", "any", "ascii", "bool", "bytes", "chr", "dict", "dir",
        "divmod", "enumerate", "filter", "float", "format", "frozenset",
        "getattr", "hasattr", "hash", "hex", "int", "isinstance", "issubclass",
        "iter", "len", "list", "map", "max", "min", "next", "oct", "ord", "pow",
        "print", "range", "repr", "reversed", "round", "set", "setattr",
        "slice", "sorted", "str", "sum", "tuple", "type", "zip", "__import__",
    )
    if hasattr(builtins, name)
}

_ALLOWED_MODULES = {
    "re", "json", "math", "statistics", "collections", "itertools",
    "functools", "string", "textwrap", "datetime", "heapq", "bisect",
    "difflib", "unicodedata", "hashlib", "random",
}

_real_import = builtins.__import__


def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = name.split(".")[0]
    if root not in _ALLOWED_MODULES:
        raise ImportError("import of '%s' is not allowed in the RLM sandbox" % name)
    return _real_import(name, globals, locals, fromlist, level)


_SAFE_BUILTINS["__import__"] = _guarded_import

_GLOBALS = {
    "__builtins__": _SAFE_BUILTINS,
    "PROMPT": PROMPT,
    "llm_query": llm_query,
    "rlm": rlm,
    "MAX_DEPTH": _MAX_DEPTH,
    "DEPTH": _DEPTH,
}
for _name in _ALLOWED_MODULES:
    try:
        _GLOBALS[_name] = _real_import(_name)
    except ImportError:
        pass
for _k, _v in _STATE.items():
    if isinstance(_k, str):
        _GLOBALS[_k] = _v

_RESULT = {
    "stdout": "",
    "state": {},
    "requests": [],
    "final_answer": None,
    "error": "",
}

_buf = io.StringIO()
try:
    with redirect_stdout(_buf):
        exec(_PAYLOAD.get("code") or "", _GLOBALS, _GLOBALS)
except Exception:
    _RESULT["error"] = traceback.format_exc(limit=8)

_RESULT["stdout"] = _buf.getvalue()[:20000]
_RESULT["requests"] = _REQUESTS

_final = _GLOBALS.get("FINAL_ANSWER")
if isinstance(_final, str):
    _RESULT["final_answer"] = _final
elif _final is not None:
    _RESULT["final_answer"] = json.dumps(_jsonable(_final), ensure_ascii=False)

import types as _types

_state_out = {}
for _k, _v in _GLOBALS.items():
    if not isinstance(_k, str) or _k.startswith("_") or _k in {"PROMPT", "llm_query", "rlm"}:
        continue
    if _k in {"FINAL_ANSWER", "MAX_DEPTH", "DEPTH"} or _k in _ALLOWED_MODULES:
        continue
    if isinstance(_v, _types.ModuleType) or callable(_v):
        continue
    _jv = _jsonable(_v)
    if _jv is not None or _v is None:
        _state_out[_k] = _jv
_RESULT["state"] = _state_out

with open("/work-out/result.json", "w", encoding="utf-8") as _fh:
    json.dump(_RESULT, _fh, ensure_ascii=False)
'''


def sub_query_signature(text: str, question: str) -> str:
    """Mirror the in-container signature so the host can seed the cache."""
    payload = json.dumps([str(text), str(question)], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class SandboxResult:
    stdout: str = ""
    state: dict[str, Any] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)
    final_answer: str | None = None
    error: str = ""
    timed_out: bool = False
    exit_code: int = 0


class SandboxUnavailable(RuntimeError):
    """Raised when no isolation backend is usable for sandboxed execution."""


def _resolve_sandbox_python() -> str:
    """Resolve a base-system ``python3`` path independent of any active venv.

    Under an activated ``.venv`` ``shutil.which("python3")`` returns
    ``.venv/bin/python3``, which is not bind-mounted into the bwrap namespace
    (only ``/usr``, ``/bin``, ``/lib`` are) and fails with ``execvp`` ENOENT.
    Resolving the symlink target yields the real interpreter (typically under
    ``/usr``), which we then bind-mount.
    """
    candidate = shutil.which("python3") or sys.executable or "python3"
    try:
        return os.path.realpath(candidate)
    except OSError:
        return candidate


def _python_bind_args(python: str) -> list[str]:
    """Bind-mount the interpreter when it lives outside already-bound dirs.

    The common case (``/usr/bin/python3``) is already covered by the ``/usr``
    bind; this only adds a bind for exotic layouts (e.g. a ``--copies`` venv or
    a non-``/usr`` base prefix) so the resolved interpreter is always present.
    """
    covered = ("/usr/", "/bin/", "/lib/", "/lib64/", "/sbin/")
    if python.startswith(covered):
        return []
    pdir = str(Path(python).resolve().parent)
    return ["--ro-bind", pdir, pdir]


def docker_available(docker_path: str = "docker") -> bool:
    """True only when the Docker daemon is reachable for the current user."""
    binary = shutil.which(docker_path) or (docker_path if Path(docker_path).exists() else "")
    if not binary:
        return False
    try:
        proc = subprocess.run(
            [binary, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def bwrap_available(bwrap_path: str = "bwrap") -> bool:
    """True when rootless bubblewrap can launch a trivial sandbox.

    bubblewrap needs no daemon and no group membership, so it is the natural
    rootless fallback when the Docker daemon is not reachable. We probe it by
    running ``/bin/true`` inside an unshared namespace.
    """
    binary = shutil.which(bwrap_path) or (bwrap_path if Path(bwrap_path).exists() else "")
    python = _resolve_sandbox_python()
    if not binary or not (shutil.which("python3") or Path(python).exists()):
        return False
    try:
        # Probe with the SAME interpreter and a representative mount set used at
        # run time, so availability reflects real execution (not just that bwrap
        # can launch /bin/true) — a venv python that cannot exec would fail here.
        proc = subprocess.run(
            [
                binary, "--unshare-all",
                "--ro-bind", "/usr", "/usr",
                "--ro-bind", "/bin", "/bin",
                "--ro-bind", "/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64",
                *_python_bind_args(python),
                "--die-with-parent",
                python, "-I", "-c", "pass",
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def select_backend(
    preferred: str = "auto",
    *,
    docker_path: str = "docker",
    bwrap_path: str = "bwrap",
) -> str:
    """Resolve the effective sandbox backend.

    ``preferred`` is one of ``auto`` / ``docker`` / ``bwrap``. ``auto`` prefers
    Docker (strongest isolation) and falls back to rootless bubblewrap when the
    Docker daemon is not reachable. Raises :class:`SandboxUnavailable` when the
    explicitly requested backend, or every backend under ``auto``, is unusable.
    """
    choice = (preferred or "auto").strip().lower()
    if choice == "docker":
        if docker_available(docker_path):
            return "docker"
        raise SandboxUnavailable(
            "docker backend requested but the Docker daemon is not reachable "
            "(is the user in the 'docker' group?)"
        )
    if choice == "bwrap":
        if bwrap_available(bwrap_path):
            return "bwrap"
        raise SandboxUnavailable("bwrap backend requested but bubblewrap is not usable")
    if docker_available(docker_path):
        return "docker"
    if bwrap_available(bwrap_path):
        return "bwrap"
    raise SandboxUnavailable(
        "no sandbox backend available: Docker daemon unreachable and bubblewrap unusable"
    )


def run_sandboxed_code(
    code: str,
    *,
    prompt: str,
    state: dict[str, Any] | None = None,
    llm_cache: dict[str, str] | None = None,
    depth: int = 0,
    max_depth: int = 0,
    backend: str = "auto",
    image: str = "python:3.12-slim",
    docker_path: str = "docker",
    bwrap_path: str = "bwrap",
    mem_mb: int = 512,
    cpus: float = 1.0,
    pids: int = 128,
    timeout_sec: int = 60,
) -> SandboxResult:
    """Execute untrusted ``code`` in an isolated, network-less sandbox.

    Dispatches to the resolved backend (``docker`` or rootless ``bwrap``). Both
    backends deny network access, present a read-only root, run unprivileged,
    and expose only a read-only job directory plus a writable output directory.
    """
    effective = select_backend(backend, docker_path=docker_path, bwrap_path=bwrap_path)
    payload = {
        "code": code or "",
        "prompt": prompt or "",
        "state": state or {},
        "llm_cache": llm_cache or {},
        "depth": int(depth),
        "max_depth": int(max_depth),
    }
    if effective == "bwrap":
        return _run_bwrap(
            payload,
            bwrap_path=bwrap_path,
            mem_mb=mem_mb,
            cpus=cpus,
            pids=pids,
            timeout_sec=timeout_sec,
        )
    return _run_docker(
        payload,
        image=image,
        docker_path=docker_path,
        mem_mb=mem_mb,
        cpus=cpus,
        pids=pids,
        timeout_sec=timeout_sec,
    )


def _run_docker(
    payload: dict[str, Any],
    *,
    image: str,
    docker_path: str,
    mem_mb: int,
    cpus: float,
    pids: int,
    timeout_sec: int,
) -> SandboxResult:
    binary = shutil.which(docker_path) or docker_path
    if not binary:
        raise SandboxUnavailable("docker binary not found")

    with tempfile.TemporaryDirectory(prefix="zi-rlm-repl-") as tmp:
        job_dir = Path(tmp) / "work"
        out_dir = Path(tmp) / "work-out"
        job_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_dir.chmod(0o777)
        (job_dir / "runner.py").write_text(_RUNNER_SOURCE, encoding="utf-8")
        (job_dir / "payload.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

        args = [
            binary, "run", "--rm",
            "--network", "none",
            "--read-only",
            "--user", "65534:65534",  # nobody:nogroup
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", str(int(pids)),
            "--memory", f"{int(mem_mb)}m",
            "--memory-swap", f"{int(mem_mb)}m",
            "--cpus", f"{float(cpus):g}",
            "--tmpfs", "/tmp:rw,size=64m,noexec",
            "-v", f"{job_dir}:/work:ro",
            "-v", f"{out_dir}:/work-out:rw",
            "-w", "/work",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "HOME=/tmp",
            image,
            "python", "/work/runner.py",
        ]

        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                timeout=max(1, int(timeout_sec)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return SandboxResult(timed_out=True, error="sandbox execution timed out", exit_code=124)
        except OSError as exc:
            raise SandboxUnavailable(f"failed to launch docker: {exc}") from exc

        result_path = out_dir / "result.json"
        if not result_path.exists():
            stderr = proc.stderr.decode("utf-8", errors="replace")[:4000]
            return SandboxResult(
                error=f"sandbox produced no result (exit {proc.returncode}): {stderr}",
                exit_code=proc.returncode,
            )
        try:
            data = json.loads(result_path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            return SandboxResult(error=f"invalid sandbox result: {exc}", exit_code=proc.returncode)

    return _parse_result(data, proc.returncode)


def _run_bwrap(
    payload: dict[str, Any],
    *,
    bwrap_path: str,
    mem_mb: int,
    cpus: float,
    pids: int,
    timeout_sec: int,
) -> SandboxResult:
    binary = shutil.which(bwrap_path) or bwrap_path
    # Resolve the real interpreter independent of any active venv (see
    # _resolve_sandbox_python) — launching the venv-relative python3, which is
    # not bind-mounted, would fail with execvp ENOENT.
    python = _resolve_sandbox_python()
    if not binary:
        raise SandboxUnavailable("bwrap binary not found")

    with tempfile.TemporaryDirectory(prefix="zi-rlm-repl-") as tmp:
        job_dir = Path(tmp) / "work"
        out_dir = Path(tmp) / "work-out"
        job_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "runner.py").write_text(_RUNNER_SOURCE, encoding="utf-8")
        (job_dir / "payload.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

        mem_bytes = max(64, int(mem_mb)) * 1024 * 1024
        cpu_sec = max(1, int(float(timeout_sec) * max(1.0, float(cpus))) + 1)
        nproc = max(8, int(pids))
        # Apply resource limits inside the interpreter before running untrusted
        # code. Unlike Docker (cgroups via --cpus/--pids-limit/--memory), bwrap
        # enforces none of these, so without RLIMIT_CPU/RLIMIT_NPROC a payload
        # could spin all CPUs or fork-bomb until the wall-clock timeout.
        invocation = (
            "import resource as _rl\n"
            "def _cap(_n, _v):\n"
            "    if not hasattr(_rl, _n):\n"
            "        return\n"
            "    _c = getattr(_rl, _n)\n"
            "    _h = _rl.getrlimit(_c)[1]\n"
            "    _soft = _v if (_h == _rl.RLIM_INFINITY or _v < _h) else _h\n"
            "    try:\n"
            "        _rl.setrlimit(_c, (_soft, _h))\n"
            "    except (ValueError, OSError):\n"
            "        pass\n"
            f"_cap('RLIMIT_AS', {mem_bytes})\n"
            f"_cap('RLIMIT_CPU', {cpu_sec})\n"
            f"_cap('RLIMIT_NPROC', {nproc})\n"
            "exec(open('/work/runner.py').read())\n"
        )
        args = [
            binary,
            "--unshare-all",
            "--clearenv",  # do not leak host ZI_RLM_* secrets / env into the sandbox
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64",
            *_python_bind_args(python),
            "--ro-bind", str(job_dir), "/work",
            "--bind", str(out_dir), "/work-out",
            "--proc", "/proc",
            # bubblewrap's --dev creates a fresh, curated minimal device set
            # (null/zero/full/random/urandom/tty/...), NOT the host devtmpfs, so
            # it exposes no host block devices — the upstream-recommended idiom.
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--chdir", "/work",
            "--setenv", "HOME", "/tmp",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--unshare-net",
            "--die-with-parent",
            "--new-session",
            python, "-I", "-c", invocation,
        ]

        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                timeout=max(1, int(timeout_sec)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return SandboxResult(timed_out=True, error="sandbox execution timed out", exit_code=124)
        except OSError as exc:
            raise SandboxUnavailable(f"failed to launch bwrap: {exc}") from exc

        result_path = out_dir / "result.json"
        if not result_path.exists():
            stderr = proc.stderr.decode("utf-8", errors="replace")[:4000]
            return SandboxResult(
                error=f"sandbox produced no result (exit {proc.returncode}): {stderr}",
                exit_code=proc.returncode,
            )
        try:
            data = json.loads(result_path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            return SandboxResult(error=f"invalid sandbox result: {exc}", exit_code=proc.returncode)

    return _parse_result(data, proc.returncode)


def _parse_result(data: dict[str, Any], exit_code: int) -> SandboxResult:
    final = data.get("final_answer")
    return SandboxResult(
        stdout=str(data.get("stdout") or ""),
        state=dict(data.get("state") or {}),
        requests=[dict(item) for item in (data.get("requests") or []) if isinstance(item, dict)],
        final_answer=final if isinstance(final, str) else None,
        error=str(data.get("error") or ""),
        exit_code=exit_code,
    )


__all__ = [
    "SandboxResult",
    "SandboxUnavailable",
    "bwrap_available",
    "docker_available",
    "run_sandboxed_code",
    "select_backend",
    "sub_query_signature",
]
