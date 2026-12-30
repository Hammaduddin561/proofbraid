"""Sandboxed verification: local, optional bubblewrap, or Modal.

Role in the all-partner architecture: Modal is the *execution* partner.
Model-generated code is untrusted code; running its test suite in an
isolated sandbox is strictly safer than running it next to the
developer's real files.

Backends:

- ``local`` (default): disposable temp copy only. Report ``verified_via:
  "local"``.
- ``bwrap``: Linux bubblewrap namespaces when ``bwrap`` is on PATH. Fail
  closed when the binary is missing (no silent host fallthrough).
- ``modal``: Modal Sandbox when configured. Falls back to local with an
  explicit reason when Modal is unavailable — callers that need
  fail-closed apply should refuse separately.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import verify as verify_mod

SANDBOX_CHOICES = ("local", "bwrap", "modal")


def _local(repo_copy: Path, reason: str = "",
           lint_paths: list[str] | None = None,
           base: Path | None = None) -> tuple[list[str], str]:
    via = "local" if not reason else f"local-fallback ({reason})"
    return verify_mod.verify_repo(repo_copy, lint_paths=lint_paths, base=base), via


def bwrap_available() -> bool:
    return shutil.which("bwrap") is not None


def _ro_bind_pairs() -> list[str]:
    """Read-only host binds needed to run Python and the linter in bwrap.

    Paths keep their host names, because the commands name
    ``sys.executable`` and the linter by their host path.
    """
    paths = ["/usr", "/bin", "/lib", "/lib64", "/etc/ld.so.cache"]
    # A venv needs both itself and the installation it was created from.
    paths += [sys.prefix, sys.base_prefix]
    linter = shutil.which("ruff") or shutil.which("flake8")
    if linter:
        # Bind the file only, plus its own venv when a tool manager made one.
        paths.append(linter)
        tool_env = Path(linter).resolve().parent.parent
        if (tool_env / "pyvenv.cfg").is_file():
            paths.append(str(tool_env))
    pairs: list[str] = []
    for path in dict.fromkeys(paths):
        if path != "/" and Path(path).exists() and not (
                path.startswith("/usr/")):
            pairs.extend(["--ro-bind", path, path])
    return pairs


def build_bwrap_command(repo_copy: Path, inner: list[str]) -> list[str]:
    """Fail-closed bubblewrap argv: unshare-all, no net, clearenv, bind repo."""
    extra_env = [
        arg for key, value in
        verify_mod.test_import_path(repo_copy, "/repo").items()
        for arg in ("--setenv", key, value)
    ]
    return [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        *_ro_bind_pairs(),
        "--bind", str(repo_copy.resolve()), "/repo",
        "--chdir", "/repo",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin:" + str(Path(sys.executable).parent),
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1",
        *extra_env,
        "--",
        *inner,
    ]


def _run_bwrap(argv: list[str], timeout: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, verify_mod.plain(proc.stdout + proc.stderr)
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {timeout}s: {' '.join(argv[:6])}"
    except FileNotFoundError as exc:
        return 1, f"command not found: {exc.filename}"


def _bwrap_run(repo_copy: Path, lint_paths: list[str] | None = None,
               base: Path | None = None) -> tuple[list[str], str]:
    if not bwrap_available():
        raise FileNotFoundError("bwrap not found on PATH")

    def runner(tree: Path):
        return lambda inner: _run_bwrap(
            build_bwrap_command(tree, inner), timeout=120)

    run = runner(repo_copy)
    failures = verify_mod.compile_files(repo_copy, run, prefix="/repo/")
    failures.extend(verify_mod.lint(
        repo_copy, run, lint_paths, prefix="/repo/",
        run_base=runner(base) if base else None))
    if verify_mod.has_tests(repo_copy):
        failures.extend(verify_mod.run_tests(
            repo_copy, suite_runner(repo_copy, "bwrap")))
    return failures, "bwrap"


def suite_runner(repo_copy: Path, sandbox: str, timeout: int = 300):
    """Callable that runs one test command in ``sandbox``, like verification."""
    if sandbox == "bwrap":
        return lambda inner: _run_bwrap(
            build_bwrap_command(repo_copy, inner), timeout=timeout)
    if sandbox == "local":
        env = verify_mod.test_env(repo_copy)
        return lambda cmd: verify_mod._run(cmd, cwd=repo_copy, timeout=timeout, env=env)
    raise ValueError(f"cannot measure coverage in sandbox {sandbox!r}")


def _modal_run(repo_copy: Path) -> tuple[list[str], str]:
    """Run the checks inside a Modal sandbox. Raises on any failure so
    the caller can fall back explicitly."""
    import modal

    app = modal.App.lookup("proofbraid-sandbox", create_if_missing=True)
    image = modal.Image.debian_slim().pip_install("pytest")
    sandbox = modal.Sandbox.create(app=app, image=image)
    try:
        for path in sorted(repo_copy.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = str(path.relative_to(repo_copy))
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            proc = sandbox.exec(
                "sh", "-c",
                f"mkdir -p /repo/$(dirname '{rel}') && "
                f"echo {encoded} | base64 -d > /repo/{rel}",
            )
            proc.wait()
        failures: list[str] = []
        for cmd in (
            ["python", "-m", "py_compile"]
            + [f"/repo/{p}" for p in sorted(repo_copy.rglob("*.py"))
               if "__pycache__" not in p.parts],
            ["python", "-m", "pytest", "-q", "/repo"],
        ):
            proc = sandbox.exec(*cmd, workdir="/repo")
            proc.wait()
            out = proc.stdout.read() + proc.stderr.read()
            if proc.returncode != 0:
                failures.append(
                    f"sandbox check failed ({' '.join(cmd[:3])}):\n{out[-2000:]}"
                )
        return failures, "modal-sandbox"
    finally:
        sandbox.terminate()


def verify_in_sandbox(repo_copy: Path, sandbox: str = "local",
                      lint_paths: list[str] | None = None,
                      apply: bool = False,
                      base: Path | None = None) -> tuple[list[str], str]:
    """Verify a repo copy with the requested sandbox backend.

    ``bwrap`` fails closed when the binary is missing. ``modal`` may fall
    back to local when unconfigured unless ``apply`` is true.
    """
    if sandbox == "local":
        return _local(repo_copy, lint_paths=lint_paths, base=base)
    if sandbox == "bwrap":
        if not bwrap_available():
            raise FileNotFoundError(
                "sandbox bwrap requested but bwrap is not on PATH")
        return _bwrap_run(repo_copy, lint_paths=lint_paths, base=base)
    if sandbox == "modal":
        if os.environ.get("MODAL_SANDBOX", "") != "1":
            if apply:
                raise RuntimeError(
                    "sandbox modal requested with --apply but MODAL_SANDBOX "
                    "is not set")
            return _local(repo_copy, "MODAL_SANDBOX unset", lint_paths, base)
        try:
            import modal  # noqa: F401
        except ImportError:
            if apply:
                raise RuntimeError(
                    "sandbox modal requested with --apply but modal package "
                    "is not installed") from None
            return _local(repo_copy, "modal package not installed", lint_paths, base)
        if not (os.environ.get("MODAL_TOKEN_ID")
                and os.environ.get("MODAL_TOKEN_SECRET")):
            if apply:
                raise RuntimeError(
                    "sandbox modal requested with --apply but Modal tokens "
                    "are not set")
            return _local(repo_copy, "Modal tokens not set", lint_paths, base)
        try:
            return _modal_run(repo_copy)
        except Exception as exc:
            if apply:
                raise RuntimeError(
                    f"sandbox modal failed under --apply: {exc}") from exc
            return _local(repo_copy, f"Modal run failed ({exc}); fell back",
                          lint_paths, base)
    raise ValueError(f"unknown sandbox {sandbox!r}")
