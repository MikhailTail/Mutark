"""Persistent local warm Python/OCP worker for Build123d and CadQuery runs.

Pre-imports `build123d` or `cadquery` plus hot `OCP.*` OpenCASCADE submodules
once per worker process so repeated `cadquery_or_build123d_execute` calls skip
the 6-10s cold Python/C++ extension load tax.

Protocol (JSON lines over duplicated private control pipes):
  - Before pre-importing, stdin (fd 0) and stdout (fd 1) are duplicated to
    non-inheritable private descriptors and fd 0/1/2 are redirected to
    `os.devnull`, so OpenCASCADE C++ output or stray `vtk not installed`
    messages can never corrupt the JSON control channel.
  - Persistent `sys.stdout` / `sys.stderr` streams wrap fd 1 and fd 2 directly
    so `logging.StreamHandler` instances stay valid across jobs while OS-level
    `dup2` routes each job's output into its private capture files.
  - Startup emits:
      {"event": "ready", "pid": ..., "engine": ..., "preimport_s": ...,
       "preimported": [...]}
  - Each request line:
      {"job_id": "...", "driver_path": "...", "cwd": "...",
       "stdout_path": "...", "stderr_path": "..."}
    or {"cmd": "shutdown"}.
  - Completion emits:
      {"event": "done", "job_id": "...", "returncode": int, "exec_s": float,
       "recycle": bool}
"""

from __future__ import annotations

import argparse
import contextvars
import ctypes
import gc
import importlib
import json
import linecache
import os
import select
import site
import sys
import threading
import time
import traceback
import types
from typing import Any

_HOT_OCP_MODULES: tuple[str, ...] = (
    "OCP.Bnd",
    "OCP.BRep",
    "OCP.BRepBndLib",
    "OCP.BRepCheck",
    "OCP.BRepGProp",
    "OCP.BRepMesh",
    "OCP.GProp",
    "OCP.IFSelect",
    "OCP.STEPControl",
    "OCP.StlAPI",
    "OCP.TopAbs",
    "OCP.TopExp",
    "OCP.TopoDS",
)


def _install_headless_ivtk_stubs() -> None:
  """Installs minimal IVtk stubs when OCP lacks VTK display bindings."""
  try:
    ivtk_occ = importlib.import_module("OCP.IVtkOCC")
  except Exception:  # pylint: disable=broad-exception-caught
    return

  if not hasattr(ivtk_occ, "IVtkOCC_Shape"):

    class _GemCadHeadlessIVtkStub:

      def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise RuntimeError(
            "VTK display export (toVtkPolyData) requires `vtk` in the"
            " CAD venv; headless B-Rep/STEP/STL modeling works without it."
        )

    setattr(ivtk_occ, "IVtkOCC_Shape", _GemCadHeadlessIVtkStub)
    if not hasattr(ivtk_occ, "IVtkOCC_ShapeMesher"):
      setattr(ivtk_occ, "IVtkOCC_ShapeMesher", _GemCadHeadlessIVtkStub)

  try:
    ivtk_vtk = importlib.import_module("OCP.IVtkVTK")
  except Exception:  # pylint: disable=broad-exception-caught
    ivtk_vtk = types.ModuleType("OCP.IVtkVTK")
    sys.modules["OCP.IVtkVTK"] = ivtk_vtk

  if not hasattr(ivtk_vtk, "IVtkVTK_ShapeData"):

    class _GemCadHeadlessIVtkDataStub:

      def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise RuntimeError(
            "VTK display export (toVtkPolyData) requires `vtk` in the"
            " CAD venv; headless B-Rep/STEP/STL modeling works without it."
        )

    setattr(ivtk_vtk, "IVtkVTK_ShapeData", _GemCadHeadlessIVtkDataStub)


def _preimport_engine(engine: str) -> list[str]:
  """Pre-imports the selected CAD engine and core OCP submodules once."""
  loaded: list[str] = []
  _install_headless_ivtk_stubs()
  eng = (engine or "").strip().lower()
  if eng in ("build123d", "cadquery"):
    try:
      importlib.import_module(eng)
      loaded.append(eng)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  for mod_name in _HOT_OCP_MODULES:
    try:
      importlib.import_module(mod_name)
      loaded.append(mod_name)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return loaded


def _protected_module_prefixes() -> tuple[str, ...]:
  """Returns normalized path prefixes for stdlib/venv packages kept cached."""
  raw_prefixes: list[str] = [
      sys.prefix,
      sys.base_prefix,
      sys.exec_prefix,
      sys.base_exec_prefix,
  ]
  try:
    raw_prefixes.extend(site.getsitepackages())
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    user_site = site.getusersitepackages()
    if isinstance(user_site, str) and user_site:
      raw_prefixes.append(user_site)
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  prefixes: list[str] = []
  for pref in raw_prefixes:
    if not pref:
      continue
    for norm in (os.path.abspath(pref), os.path.realpath(pref)):
      norm_case = os.path.normcase(norm)
      with_sep = norm_case if norm_case.endswith(os.sep) else norm_case + os.sep
      if with_sep not in prefixes:
        prefixes.append(with_sep)
  return tuple(prefixes)


def _is_protected_module_path(
    mod_path: str, protected_prefixes: tuple[str, ...]
) -> bool:
  """Returns True when `mod_path` resides under trusted stdlib/venv prefixes."""
  for norm in (os.path.abspath(mod_path), os.path.realpath(mod_path)):
    norm_case = os.path.normcase(norm)
    with_sep = norm_case if norm_case.endswith(os.sep) else norm_case + os.sep
    for pref in protected_prefixes:
      if norm_case.startswith(pref) or with_sep == pref:
        return True
  return False


def _is_module_protected(
    mod_name: str,
    mod: Any,
    baseline_modules: frozenset[str],
    builtins_set: frozenset[str],
    protected_prefixes: tuple[str, ...],
) -> bool:
  """Returns True if `mod` belongs to stdlib, builtins, or trusted venv paths."""
  if mod_name in baseline_modules or mod_name in builtins_set:
    return True
  mod_file = getattr(mod, "__file__", None)
  if isinstance(mod_file, str) and mod_file:
    return _is_protected_module_path(mod_file, protected_prefixes)
  mod_paths = getattr(mod, "__path__", None)
  if mod_paths is not None:
    try:
      entries = [str(p) for p in mod_paths if isinstance(p, (str, os.PathLike))]
    except Exception:  # pylint: disable=broad-exception-caught
      entries = []
    if entries and all(
        _is_protected_module_path(p, protected_prefixes) for p in entries
    ):
      return True
  return False


def _evict_user_modules(
    baseline_modules: frozenset[str],
    protected_prefixes: tuple[str, ...],
) -> None:
  """Evicts non-venv user modules imported during a job so edits take effect."""
  builtins_set = frozenset(sys.builtin_module_names)
  for mod_name in list(sys.modules):
    if mod_name in baseline_modules or mod_name in builtins_set:
      continue
    mod = sys.modules.get(mod_name)
    if _is_module_protected(
        mod_name, mod, baseline_modules, builtins_set, protected_prefixes
    ):
      continue
    # Preserve dynamic submodules (e.g. `xml.parsers.expat.errors` or pybind11
    # `def_submodule` children) under a protected stdlib/venv ancestor module.
    mod_file = getattr(mod, "__file__", None)
    mod_paths = getattr(mod, "__path__", None)
    if not (isinstance(mod_file, str) and mod_file) and mod_paths is None:
      parts = mod_name.split(".")
      has_protected_ancestor = False
      for idx in range(len(parts) - 1, 0, -1):
        ancestor_name = ".".join(parts[:idx])
        ancestor_mod = sys.modules.get(ancestor_name)
        if ancestor_mod is not None and _is_module_protected(
            ancestor_name,
            ancestor_mod,
            baseline_modules,
            builtins_set,
            protected_prefixes,
        ):
          has_protected_ancestor = True
          break
      if has_protected_ancestor:
        continue
    sys.modules.pop(mod_name, None)


def _restore_environ(baseline_env: dict[str, str]) -> None:
  """Restores process environment variables to their post-startup snapshot."""
  for key in list(os.environ):
    if key not in baseline_env:
      os.environ.pop(key, None)
  for key, val in baseline_env.items():
    if os.environ.get(key) != val:
      os.environ[key] = val


def _flush_c_stdio() -> None:
  """Best-effort flush of C/C++ libc stdio streams (e.g. OpenCASCADE stdout)."""
  if os.name == "nt":
    return
  try:
    libc = ctypes.CDLL(None)
    fflush_fn = getattr(libc, "fflush", None)
    if fflush_fn is not None:
      fflush_fn(None)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _enable_linux_child_subreaper() -> None:
  """Best-effort Linux `PR_SET_CHILD_SUBREAPER` so orphans stay observable."""
  if not sys.platform.startswith("linux"):
    return
  try:
    libc = ctypes.CDLL(None)
    prctl_fn = getattr(libc, "prctl", None)
    if prctl_fn is not None:
      # PR_SET_CHILD_SUBREAPER = 36 on Linux.
      prctl_fn(36, 1, 0, 0, 0)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _has_surviving_children() -> bool:
  """Reaps exited children and returns True if any child process is still alive."""
  if not hasattr(os, "waitpid") or not hasattr(os, "WNOHANG"):
    return False
  while True:
    try:
      pid, _ = os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
      return False
    except OSError:
      return False
    if pid == 0:
      return True


def _open_capture_fd_exclusive(path: str) -> int:
  """Creates a private per-job capture file without following symlinks."""
  flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
  return os.open(path, flags, 0o600)


def _ensure_open_fd_stream(stream: Any, fd: int) -> Any:
  """Returns `stream` if still open, otherwise reopens a wrapper on `fd`."""
  if stream is not None and not getattr(stream, "closed", True):
    return stream
  buffering = 1 if fd == 2 else -1
  return open(
      fd,
      "w",
      buffering=buffering,
      encoding="utf-8",
      errors="replace",
      closefd=False,
  )


def _flush_active_streams(
    persistent_stdout: Any, persistent_stderr: Any
) -> None:
  """Flushes Python and libc stdio streams into their currently bound FDs."""
  for stream in (
      sys.stdout,
      sys.stderr,
      persistent_stdout,
      persistent_stderr,
  ):
    try:
      if stream is not None and not getattr(stream, "closed", False):
        stream.flush()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  _flush_c_stdio()


def _ensure_open_stdin(stream: Any) -> Any:
  """Returns `stream` if still open, otherwise reopens a reader on fd 0."""
  if stream is not None and not getattr(stream, "closed", True):
    return stream
  return open(0, "r", encoding="utf-8", errors="replace", closefd=False)


def _write_stderr_fallback(text: str, persistent_stderr: Any) -> Any:
  """Writes `text` to `sys.stderr` when writable, else falls back to fd 2."""
  target = sys.stderr
  if target is not None and not getattr(target, "closed", False):
    try:
      target.write(text)
      target.flush()
      return persistent_stderr
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  try:
    persistent_stderr = _ensure_open_fd_stream(persistent_stderr, 2)
    persistent_stderr.write(text)
    persistent_stderr.flush()
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return persistent_stderr


def _execute_driver_file(
    *,
    driver_path: str,
    cwd: str,
    stdout_path: str,
    stderr_path: str,
    devnull_r_fd: int,
    devnull_w_fd: int,
    persistent_stdin: Any,
    persistent_stdout: Any,
    persistent_stderr: Any,
    baseline_cwd: str,
    baseline_sys_path: list[str],
    baseline_env: dict[str, str],
    baseline_umask: int | None,
    baseline_modules: frozenset[str],
    protected_prefixes: tuple[str, ...],
) -> tuple[int, Any, Any, Any]:
  """Runs one generated driver script with OS-level FD capture and cleanup."""
  # Drain any buffered pre-import or post-GC output into devnull before dup2.
  _flush_active_streams(persistent_stdout, persistent_stderr)
  out_fd = -1
  err_fd = -1
  try:
    out_fd = _open_capture_fd_exclusive(stdout_path)
    err_fd = _open_capture_fd_exclusive(stderr_path)
    os.dup2(out_fd, 1)
    os.dup2(err_fd, 2)
  except OSError:
    try:
      os.dup2(devnull_w_fd, 1)
      os.dup2(devnull_w_fd, 2)
    except OSError:
      pass
    return 1, persistent_stdin, persistent_stdout, persistent_stderr
  finally:
    if out_fd >= 0:
      try:
        os.close(out_fd)
      except OSError:
        pass
    if err_fd >= 0:
      try:
        os.close(err_fd)
      except OSError:
        pass

  persistent_stdout = _ensure_open_fd_stream(persistent_stdout, 1)
  persistent_stderr = _ensure_open_fd_stream(persistent_stderr, 2)
  sys.stdout = persistent_stdout
  sys.stderr = persistent_stderr

  rc = 0
  try:
    if cwd and os.path.isdir(cwd):
      os.chdir(cwd)
    sys.argv = [driver_path]
    with open(driver_path, "r", encoding="utf-8") as df:
      src = df.read()
    code_obj = compile(src, driver_path, "exec")
    job_globals: dict[str, Any] = {
        "__name__": "__main__",
        "__file__": driver_path,
        "__package__": None,
        "__builtins__": __builtins__,
    }

    def _run_in_ctx() -> None:
      exec(code_obj, job_globals)  # pylint: disable=exec-used

    ctx = contextvars.copy_context()
    try:
      ctx.run(_run_in_ctx)
    except SystemExit as exc:
      if exc.code is None:
        rc = 0
      elif isinstance(exc.code, int):
        rc = int(exc.code)
      else:
        persistent_stderr = _write_stderr_fallback(
            f"{exc.code}\n", persistent_stderr
        )
        rc = 1
    except BaseException:  # pylint: disable=broad-exception-caught
      persistent_stderr = _write_stderr_fallback(
          traceback.format_exc(), persistent_stderr
      )
      rc = 1
  except BaseException:  # pylint: disable=broad-exception-caught
    persistent_stderr = _write_stderr_fallback(
        traceback.format_exc(), persistent_stderr
    )
    rc = 1
  finally:
    _flush_active_streams(persistent_stdout, persistent_stderr)
    try:
      os.dup2(devnull_r_fd, 0)
      os.dup2(devnull_w_fd, 1)
      os.dup2(devnull_w_fd, 2)
    except OSError:
      pass
    persistent_stdin = _ensure_open_stdin(persistent_stdin)
    persistent_stdout = _ensure_open_fd_stream(persistent_stdout, 1)
    persistent_stderr = _ensure_open_fd_stream(persistent_stderr, 2)
    sys.stdin = persistent_stdin
    sys.stdout = persistent_stdout
    sys.stderr = persistent_stderr
    if baseline_umask is not None and hasattr(os, "umask"):
      try:
        os.umask(baseline_umask)
      except OSError:
        pass
    try:
      if baseline_cwd and os.path.isdir(baseline_cwd):
        os.chdir(baseline_cwd)
    except OSError:
      pass
    sys.path[:] = baseline_sys_path
    sys.argv = [__file__]
    _restore_environ(baseline_env)
    _evict_user_modules(baseline_modules, protected_prefixes)
    importlib.invalidate_caches()
    linecache.clearcache()
    gc.collect()
    _flush_active_streams(persistent_stdout, persistent_stderr)
  return rc, persistent_stdin, persistent_stdout, persistent_stderr


def _readline_with_idle_timeout(
    fd: int, buf: bytearray, idle_ttl_s: float
) -> str:
  """Reads one UTF-8 line from raw `fd`, returning `''` on EOF or idle TTL."""
  nl_idx = buf.find(b"\n")
  if nl_idx >= 0:
    raw = bytes(buf[: nl_idx + 1])
    del buf[: nl_idx + 1]
    return raw.decode("utf-8", errors="replace")

  deadline = (
      time.monotonic() + idle_ttl_s
      if (os.name != "nt" and idle_ttl_s > 0.0)
      else None
  )
  while True:
    if deadline is not None:
      rem = deadline - time.monotonic()
      if rem <= 0.0:
        return ""
      try:
        ready_r, _, _ = select.select([fd], [], [], rem)
      except (OSError, ValueError):
        return ""
      if not ready_r:
        return ""
    try:
      chunk = os.read(fd, 4096)
    except OSError:
      return ""
    if not chunk:
      if buf:
        raw = bytes(buf)
        buf.clear()
        return raw.decode("utf-8", errors="replace")
      return ""
    buf.extend(chunk)
    nl_idx = buf.find(b"\n")
    if nl_idx >= 0:
      raw = bytes(buf[: nl_idx + 1])
      del buf[: nl_idx + 1]
      return raw.decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
  """Entry point for the persistent local OCP warm worker."""
  parser = argparse.ArgumentParser(description="GemCAD persistent OCP worker")
  parser.add_argument("--engine", default="build123d")
  parser.add_argument("--idle-ttl-s", type=float, default=0.0)
  args = parser.parse_args(argv)
  engine = str(args.engine or "build123d").strip().lower()
  idle_ttl_s = max(0.0, float(args.idle_ttl_s or 0.0))

  baseline_umask: int | None = None
  if os.name != "nt" and hasattr(os, "umask"):
    try:
      cur_umask = os.umask(0o022)
      os.umask(cur_umask)
      baseline_umask = cur_umask
    except OSError:
      baseline_umask = None

  try:
    sys.stdout.flush()
    sys.stderr.flush()
  except Exception:  # pylint: disable=broad-exception-caught
    pass

  ctrl_in_fd = os.dup(0)
  ctrl_out_fd = os.dup(1)
  os.set_inheritable(ctrl_in_fd, False)
  os.set_inheritable(ctrl_out_fd, False)

  devnull_r_fd = os.open(os.devnull, os.O_RDONLY)
  devnull_w_fd = os.open(os.devnull, os.O_WRONLY)
  os.set_inheritable(devnull_r_fd, False)
  os.set_inheritable(devnull_w_fd, False)

  os.dup2(devnull_r_fd, 0)
  os.dup2(devnull_w_fd, 1)
  os.dup2(devnull_w_fd, 2)
  # Wrap fd 0/1/2 directly (not devnull_w_fd) and keep stdout/stderr open across
  # jobs so `logging.StreamHandler` instances stay valid and follow dup2().
  persistent_stdin = open(
      0, "r", encoding="utf-8", errors="replace", closefd=False
  )
  persistent_stdout = open(
      1, "w", encoding="utf-8", errors="replace", closefd=False
  )
  persistent_stderr = open(
      2, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False
  )
  sys.stdin = persistent_stdin
  sys.stdout = persistent_stdout
  sys.stderr = persistent_stderr

  ctrl_out = os.fdopen(ctrl_out_fd, "w", encoding="utf-8", buffering=1)
  ctrl_in_buf = bytearray()

  try:
    _enable_linux_child_subreaper()
    t0 = time.monotonic()
    preimported = _preimport_engine(engine)
    preimport_s = round(time.monotonic() - t0, 3)
    _flush_active_streams(persistent_stdout, persistent_stderr)

    baseline_cwd = os.getcwd()
    baseline_sys_path = list(sys.path)
    baseline_env = dict(os.environ)
    baseline_modules = frozenset(sys.modules)
    protected_prefixes = _protected_module_prefixes()

    ctrl_out.write(
        json.dumps({
            "event": "ready",
            "pid": os.getpid(),
            "engine": engine,
            "preimport_s": preimport_s,
            "preimported": preimported,
        })
        + "\n"
    )
    ctrl_out.flush()

    while True:
      line = _readline_with_idle_timeout(ctrl_in_fd, ctrl_in_buf, idle_ttl_s)
      if not line:
        break
      line_s = line.strip()
      if not line_s:
        continue
      try:
        req = json.loads(line_s)
      except ValueError:
        continue
      if not isinstance(req, dict):
        continue
      if req.get("cmd") == "shutdown":
        break

      job_id = str(req.get("job_id") or "")
      driver_path = str(req.get("driver_path") or "")
      cwd = str(req.get("cwd") or baseline_cwd)
      stdout_path = str(req.get("stdout_path") or "")
      stderr_path = str(req.get("stderr_path") or "")

      ctrl_out.write(json.dumps({"event": "started", "job_id": job_id}) + "\n")
      ctrl_out.flush()

      t_job = time.monotonic()
      rc, persistent_stdin, persistent_stdout, persistent_stderr = (
          _execute_driver_file(
              driver_path=driver_path,
              cwd=cwd,
              stdout_path=stdout_path,
              stderr_path=stderr_path,
              devnull_r_fd=devnull_r_fd,
              devnull_w_fd=devnull_w_fd,
              persistent_stdin=persistent_stdin,
              persistent_stdout=persistent_stdout,
              persistent_stderr=persistent_stderr,
              baseline_cwd=baseline_cwd,
              baseline_sys_path=baseline_sys_path,
              baseline_env=baseline_env,
              baseline_umask=baseline_umask,
              baseline_modules=baseline_modules,
              protected_prefixes=protected_prefixes,
          )
      )
      exec_s = round(time.monotonic() - t_job, 3)
      needs_recycle = threading.active_count() > 1 or _has_surviving_children()
      ctrl_out.write(
          json.dumps({
              "event": "done",
              "job_id": job_id,
              "returncode": int(rc),
              "exec_s": exec_s,
              "recycle": needs_recycle,
          })
          + "\n"
      )
      ctrl_out.flush()
      if needs_recycle:
        break
  finally:
    # Close `ctrl_in_fd` before `ctrl_out` so any concurrent host write fails
    # cleanly instead of buffering into a shutting-down worker ahead of EOF.
    for raw_fd in (ctrl_in_fd, devnull_r_fd, devnull_w_fd):
      try:
        os.close(raw_fd)
      except OSError:
        pass
    for fh in (
        persistent_stdin,
        persistent_stdout,
        persistent_stderr,
    ):
      try:
        fh.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
      ctrl_out.flush()
      ctrl_out.close()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return 0


if __name__ == "__main__":
  sys.exit(main())
