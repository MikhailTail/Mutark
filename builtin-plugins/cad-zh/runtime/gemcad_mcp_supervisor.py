"""Auto-reloading stdio supervisor and HEAD fingerprinting for GemCAD MCP.

Owns the parent stdin/stdout pipe in front of `--direct-worker` child
processes so Piper HEAD updates transparently reload idle workers without
dropping the client's MCP connection.
"""

from __future__ import annotations

import collections
from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import os
import pathlib
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any


def canonical_req_id_key(req_id: Any) -> str:
  """Returns a collision-free hashable key for a JSON-RPC request ID."""
  try:
    return json.dumps(req_id, sort_keys=True)
  except TypeError:
    return repr(req_id)


def ensure_utf8_stream(stream: Any) -> None:
  """Reconfigures a stdio text stream to UTF-8 when supported."""
  if stream is None or not callable(getattr(stream, "reconfigure", None)):
    return
  try:
    stream.reconfigure(encoding="utf-8", errors="replace")
  except (OSError, ValueError, AttributeError, TypeError):
    # Test fakes (e.g. io.StringIO) or detached handles cannot reconfigure.
    pass


def _read_version_history_json(path: pathlib.Path) -> str:
  """Reads `current_version` or first entry version from a JSON history file."""
  try:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
      return ""
    cur = str(data.get("current_version") or "").strip()
    if cur:
      return cur
    entries = data.get("entries")
    if isinstance(entries, Sequence) and entries:
      first = entries[0]
      if isinstance(first, Mapping):
        return str(first.get("version") or "").strip()
    return ""
  except (OSError, ValueError, TypeError):
    return ""


DEFAULT_HOT_RELOAD_CHECK_INTERVAL_S = 60.0
_MIN_HOT_RELOAD_CHECK_INTERVAL_S = 0.02
DEFAULT_IDLE_RELOAD_DEBOUNCE_S = 600.0
_ASYNC_JOB_RELOAD_HOLD_TTL_S = 600.0
_ASYNC_JOB_ACTIVE_STATUSES = frozenset({"in_progress", "running"})
SUPERVISOR_RELOAD_REASON_ENV = "GEMCAD_SUPERVISOR_RELOAD_REASON"
_SUPERVISOR_VER_RE = re.compile(
    r"(?m)^(?:MULTICAD_SERVER_VERSION|GEMCAD_VERSION)"
    r"""\s*=\s*['"]([^'"]+)['"]"""
)
_PIPER_CL_PREFIX_RE = re.compile(r"^/nonexistent/files/\d+/")


def _extract_request_async_job_id(msg: Mapping[str, Any]) -> str:
  """Returns non-empty async `job_id`/`cancel_job_id` for a request."""
  if str(msg.get("method") or "") != "tools/call":
    return ""
  params = msg.get("params")
  if not isinstance(params, Mapping):
    return ""
  args = params.get("arguments")
  if not isinstance(args, Mapping):
    return ""
  for key in ("job_id", "cancel_job_id"):
    val = str(args.get(key) or "").strip()
    if val:
      return val
  return ""


def _extract_response_async_job_state(
    msg: Mapping[str, Any],
) -> tuple[str, bool]:
  """Extracts `(job_id, is_active)` from a supervisor JSON-RPC tool response."""
  res = msg.get("result")
  if not isinstance(res, Mapping):
    return "", False
  payload: Mapping[str, Any] | None = None
  sc = res.get("structuredContent")
  if isinstance(sc, Mapping) and sc.get("job_id"):
    payload = sc
  else:
    content = res.get("content")
    if isinstance(content, list) and content:
      first = content[0]
      if isinstance(first, Mapping):
        txt = first.get("text")
        if isinstance(txt, str) and '"job_id"' in txt:
          try:
            parsed = json.loads(txt)
            if isinstance(parsed, Mapping) and parsed.get("job_id"):
              payload = parsed
          except ValueError:
            payload = None
  if payload is None:
    return "", False
  jid = str(payload.get("job_id") or "").strip()
  if not jid:
    return "", False
  st = str(payload.get("status") or "").strip().lower()
  return jid, st in _ASYNC_JOB_ACTIVE_STATUSES


def is_truthy_env_var(name: str) -> bool:
  """Returns True when environment variable `name` is set to a truthy toggle."""
  return os.environ.get(name, "").strip().lower() in (
      "1",
      "true",
      "yes",
      "on",
  )


def resolve_hot_reload_check_interval_s(
    explicit: float | None = None,
) -> float:
  """Returns the supervisor HEAD check interval in seconds."""
  if explicit is not None:
    return max(_MIN_HOT_RELOAD_CHECK_INTERVAL_S, float(explicit))
  raw = os.environ.get("GEMCAD_HOT_RELOAD_CHECK_INTERVAL_S", "").strip()
  if raw:
    try:
      val = float(raw)
      if val > 0.0:
        return max(_MIN_HOT_RELOAD_CHECK_INTERVAL_S, val)
    except ValueError:
      pass
  return DEFAULT_HOT_RELOAD_CHECK_INTERVAL_S


def resolve_idle_reload_debounce_s(
    explicit: float | None = None,
) -> float:
  """Returns the supervisor idle reload debounce window in seconds."""
  if explicit is not None:
    return max(0.0, float(explicit))
  raw = os.environ.get("GEMCAD_IDLE_RELOAD_DEBOUNCE_S", "").strip()
  if raw:
    try:
      val = float(raw)
      if val >= 0.0:
        return val
    except ValueError:
      pass
  return DEFAULT_IDLE_RELOAD_DEBOUNCE_S


def should_use_mcp_supervisor(
    *,
    direct_worker: bool = False,
    script_path: str | None = None,
    external_mode: bool = False,
    server_file: str | None = None,
) -> bool:
  """Returns True when `mcp_stdio` should run behind the reload supervisor."""
  if direct_worker:
    return False
  if external_mode:
    return False
  if is_truthy_env_var("GEMCAD_DIRECT_WORKER"):
    return False
  if is_truthy_env_var("GEMCAD_DISABLE_HOT_RELOAD"):
    return False
  if is_truthy_env_var("GEMCAD_ENABLE_HOT_RELOAD"):
    return True
  if (
      os.environ.get("TEST_TMPDIR")
      or os.environ.get("BAZEL_TEST")
      or os.environ.get("PYTEST_CURRENT_TEST")
  ):
    return False
  fallback_file = __file__ if server_file is None else server_file
  raw_path = (
      script_path if script_path is not None else os.path.abspath(fallback_file)
  )
  argv0_path = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
  return raw_path.startswith(
      "/nonexistent/files/head/"
  ) or argv0_path.startswith("/nonexistent/files/head/")


def resolve_supervised_server_script(
    explicit: pathlib.Path | str | None = None,
    *,
    server_file: str | None = None,
) -> pathlib.Path:
  """Resolves the unresolved launcher path (preserving `/files/head/`)."""
  if explicit is not None and str(explicit).strip():
    return pathlib.Path(os.path.abspath(os.path.expanduser(str(explicit))))
  env_path = os.environ.get("GEMCAD_HOT_RELOAD_SERVER_PATH", "").strip()
  if env_path:
    return pathlib.Path(os.path.abspath(os.path.expanduser(env_path)))
  fallback_file = __file__ if server_file is None else server_file
  raw_self = os.path.abspath(fallback_file)
  if raw_self.startswith("/nonexistent/files/head/"):
    return pathlib.Path(raw_self)
  argv0 = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
  if argv0.startswith("/nonexistent/files/head/"):
    return pathlib.Path(argv0)
  return pathlib.Path(raw_self)


def _read_supervisor_script_version(path: pathlib.Path) -> str:
  """Extracts `MULTICAD_SERVER_VERSION` or `GEMCAD_VERSION` from `path`."""
  try:
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
      chunk = fh.read(16384)
    match = _SUPERVISOR_VER_RE.search(chunk)
    return match.group(1).strip() if match else ""
  except OSError:
    return ""


def _default_supervisor_watch_dirs(
    server_script: pathlib.Path,
) -> tuple[pathlib.Path, ...]:
  """Returns default directories watched by the hot-reload supervisor."""
  parent = server_script.parent
  candidates = [parent]
  sibling_harness = parent.parent / "tool_harness"
  if sibling_harness.is_dir():
    candidates.append(sibling_harness)
  return tuple(candidates)


def compute_head_source_fingerprint(
    server_script: pathlib.Path,
    watch_dirs: Sequence[pathlib.Path | str] | None = None,
    *,
    read_version_fn: Callable[[pathlib.Path], str] | None = None,
) -> tuple[Any, ...] | None:
  """Computes a stable source-revision fingerprint for `server_script`.

  Normalizes `/nonexistent/files/<CL>/` prefixes in `realpath` so unrelated
  global Piper CL ticks do not trigger restarts, while detecting any change to:
    - `GEMCAD_VERSION` / `MULTICAD_SERVER_VERSION` or `version_history.json`
    - `server_script` bytes, mtime, size, or non-Piper symlink target
    - any non-test `*.py` file under `gemcad/` or `tool_harness/`

  Args:
    server_script: Path to the supervised MCP server script.
    watch_dirs: Optional directories whose non-test `*.py` files are watched.
    read_version_fn: Optional reader for `version_history.json`; defaults to
      `_read_version_history_json`.

  Returns:
    Comparable fingerprint tuple, or `None` if `server_script` is transiently
    unreadable.
  """
  try:
    script_bytes = server_script.read_bytes()
    script_stat = server_script.stat()
    raw_real = os.path.realpath(str(server_script))
  except OSError:
    return None

  norm_real = _PIPER_CL_PREFIX_RE.sub("/nonexistent/files/head/", raw_real)
  script_sha = hashlib.sha256(script_bytes).hexdigest()
  script_ver = _read_supervisor_script_version(server_script)

  vh_ver = ""
  vh_path = server_script.parent / "site" / "static" / "version_history.json"
  if vh_path.is_file():
    version_reader = read_version_fn or _read_version_history_json
    vh_ver = version_reader(vh_path)

  dirs_to_scan: list[pathlib.Path] = (
      [pathlib.Path(d) for d in watch_dirs]
      if watch_dirs is not None
      else list(_default_supervisor_watch_dirs(server_script))
  )
  watched_files: list[tuple[str, int, int]] = []
  for root_dir in dirs_to_scan:
    try:
      if not root_dir.is_dir():
        continue
      entries = sorted(root_dir.iterdir(), key=lambda p: p.name)
    except OSError:
      continue
    for entry in entries:
      name = entry.name
      if not name.endswith(".py") or name.endswith("_test.py"):
        continue
      try:
        st = entry.stat()
      except OSError:
        continue
      watched_files.append(
          (f"{root_dir.name}/{name}", int(st.st_mtime_ns), int(st.st_size))
      )

  return (
      norm_real,
      script_ver,
      vh_ver,
      script_sha,
      int(script_stat.st_mtime_ns),
      int(script_stat.st_size),
      tuple(watched_files),
  )


def _terminate_supervised_child(
    proc: subprocess.Popen[str] | None,
    *,
    shutdown_timeout_s: float = 5.0,
) -> None:
  """Closes child stdin and waits cleanly before terminate/kill escalation."""
  if proc is None:
    return
  if proc.stdin is not None:
    try:
      proc.stdin.close()
    except OSError:
      pass
  if proc.poll() is not None:
    return
  try:
    proc.wait(timeout=max(0.2, float(shutdown_timeout_s)))
    return
  except subprocess.TimeoutExpired:
    pass
  try:
    proc.terminate()
  except OSError:
    return
  try:
    proc.wait(timeout=2.0)
    return
  except subprocess.TimeoutExpired:
    pass
  try:
    proc.kill()
    proc.wait(timeout=2.0)
  except (OSError, subprocess.TimeoutExpired):
    pass


def _replay_initialize_sync(
    proc: subprocess.Popen[str],
    init_msg: Mapping[str, Any],
    initialized_notif: Mapping[str, Any] | None,
    *,
    timeout_s: float = 30.0,
) -> bool:
  """Replays cached `initialize` + `notifications/initialized` to a fresh child.

  Consumes the child's `initialize` response without emitting a duplicate
  response to Antigravity's stdout.

  Args:
    proc: Newly spawned worker subprocess.
    init_msg: Cached client `initialize` JSON-RPC request.
    initialized_notif: Optional cached `notifications/initialized` notification.
    timeout_s: Maximum seconds to wait for the child's `initialize` response.

  Returns:
    True when the child acknowledged `initialize` cleanly, False otherwise.
  """
  if proc.stdin is None or proc.stdout is None:
    return False
  init_req_key = canonical_req_id_key(init_msg.get("id"))
  try:
    proc.stdin.write(json.dumps(dict(init_msg)) + "\n")
    proc.stdin.flush()
  except OSError:
    return False

  result_q: queue.Queue[bool] = queue.Queue(maxsize=1)

  def _wait_for_init_reply() -> None:
    proc_stdout = proc.stdout
    if proc_stdout is None:
      result_q.put(False)
      return
    try:
      while True:
        raw_line = proc_stdout.readline()
        if not raw_line:
          result_q.put(False)
          return
        line = raw_line.strip()
        if not line:
          continue
        try:
          parsed = json.loads(line)
        except json.JSONDecodeError:
          continue
        if (
            isinstance(parsed, Mapping)
            and "id" in parsed
            and "method" not in parsed
            and canonical_req_id_key(parsed.get("id")) == init_req_key
        ):
          result_q.put("error" not in parsed)
          return
    except Exception:  # pylint: disable=broad-exception-caught
      result_q.put(False)

  waiter = threading.Thread(
      target=_wait_for_init_reply,
      name="gemcad-supervisor-init-wait",
      daemon=True,
  )
  waiter.start()
  try:
    ok = result_q.get(timeout=max(0.5, float(timeout_s)))
  except queue.Empty:
    return False
  waiter.join(timeout=1.0)
  if not ok:
    return False
  if initialized_notif is not None:
    try:
      proc.stdin.write(json.dumps(dict(initialized_notif)) + "\n")
      proc.stdin.flush()
    except OSError:
      return False
  return True


def _start_child_stderr_pump(
    proc: subprocess.Popen[str],
    tail_buf: collections.deque[str],
) -> threading.Thread | None:
  """Forwards child stderr lines to `sys.stderr` with a bounded tail."""
  stderr_stream = getattr(proc, "stderr", None)
  if stderr_stream is None:
    return None

  def _pump() -> None:
    try:
      while True:
        raw_line = stderr_stream.readline()
        if not raw_line:
          break
        stripped = str(raw_line).strip()
        if stripped:
          tail_buf.append(stripped[:240])
        try:
          sys.stderr.write(str(raw_line))
          sys.stderr.flush()
        except OSError:
          pass
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  pump_thread = threading.Thread(
      target=_pump,
      name="gemcad-supervisor-stderr",
      daemon=True,
  )
  pump_thread.start()
  return pump_thread


def _format_spawn_failure_detail(
    *,
    stage: str,
    rc: int | None,
    stderr_tail: Sequence[str],
    exc: Exception | None = None,
) -> str:
  """Builds a concise, privacy-safe diagnostic string for spawn errors."""
  parts = [f"stage={stage}"]
  if rc is not None:
    parts.append(f"rc={rc}")
  if exc is not None:
    parts.append(f"err={exc}")
  if stderr_tail:
    tail_txt = " | ".join(str(line) for line in list(stderr_tail)[-4:])
    parts.append(f"stderr={tail_txt[:320]}")
  return "; ".join(parts)


def resolve_default_python_executable(
    python_executable: str | None = None,
    *,
    os_name: str | None = None,
    windows_python_resolver: Callable[[], str] | None = None,
) -> str:
  """Resolves the Python interpreter path for supervised worker spawns."""
  if python_executable:
    return python_executable
  if sys.executable:
    return sys.executable
  eff_os = os.name if os_name is None else os_name
  if eff_os == "nt":
    if callable(windows_python_resolver):
      resolved = str(windows_python_resolver() or "").strip()
      if (
          resolved
          and "\\windowsapps\\" not in resolved.replace("/", "\\").lower()
      ):
        return resolved
    found = shutil.which("python")
    if found and "\\windowsapps\\" not in found.replace("/", "\\").lower():
      return found
    return "python"
  return shutil.which("python3") or "python3"


def serve_mcp_stdio_supervised(
    *,
    server_script: pathlib.Path | str | None = None,
    child_argv: Sequence[str] | None = None,
    in_stream: Any = None,
    out_stream: Any = None,
    check_interval_s: float | None = None,
    idle_reload_debounce_s: float | None = None,
    watch_dirs: Sequence[pathlib.Path | str] | None = None,
    python_executable: str | None = None,
    child_env: Mapping[str, str] | None = None,
    init_timeout_s: float = 30.0,
    shutdown_timeout_s: float = 5.0,
    popen_factory: Callable[..., Any] | None = None,
    server_file: str | None = None,
    resolve_default_python_fn: Callable[[str | None], str] | None = None,
    read_version_fn: Callable[[pathlib.Path], str] | None = None,
) -> int:
  """Runs an auto-reloading stdio supervisor in front of `--direct-worker`.

  Owns Antigravity's `stdin`/`stdout` pipe so the MCP connection stays alive across
  Piper HEAD updates. Caches `initialize` and `notifications/initialized`,
  tracks in-flight JSON-RPC request IDs, and transparently restarts the worker
  subprocess only when `len(in_flight) == 0` and HEAD source files change (or
  when a worker crashes unexpectedly).

  Args:
    server_script: Path to the supervised `gemcad_mcp_server.py` entrypoint
      (unresolved `/nonexistent/files/head/...` by default).
    child_argv: Extra CLI arguments appended to the worker command.
    in_stream: Input text stream (defaults to `sys.stdin`).
    out_stream: Output text stream (defaults to `sys.stdout`).
    check_interval_s: HEAD polling interval in seconds (defaults to
      `GEMCAD_HOT_RELOAD_CHECK_INTERVAL_S` or `60.0`).
    idle_reload_debounce_s: Quiet window in seconds before background idle
      reloads fire after HEAD changes (defaults to
      `GEMCAD_IDLE_RELOAD_DEBOUNCE_S` or `600.0`; pass `0.0` for immediate idle
      reload). Active requests bypass this debounce and reload immediately
      before forwarding.
    watch_dirs: Optional override list of directories watched for `*.py` edits.
    python_executable: Python interpreter path (defaults to `sys.executable`).
    child_env: Optional environment mapping for spawned worker processes.
    init_timeout_s: Timeout in seconds for synchronous `initialize` replay.
    shutdown_timeout_s: Graceful shutdown wait timeout in seconds.
    popen_factory: Optional `subprocess.Popen`-compatible factory (primarily for
      hermetic unit tests without a system `python3` binary).
    server_file: Optional path to `gemcad_mcp_server.py` used as fallback when
      `server_script` is omitted.
    resolve_default_python_fn: Optional Python interpreter resolver; defaults to
      `resolve_default_python_executable`.
    read_version_fn: Optional reader for `version_history.json` passed to
      `compute_head_source_fingerprint`.

  Returns:
    Process exit code (`0` on clean EOF).
  """
  target_script = resolve_supervised_server_script(
      server_script, server_file=server_file
  )
  stream_in = sys.stdin if in_stream is None else in_stream
  stream_out = sys.stdout if out_stream is None else out_stream
  ensure_utf8_stream(stream_in)
  ensure_utf8_stream(stream_out)
  ensure_utf8_stream(sys.stderr)
  eff_interval = resolve_hot_reload_check_interval_s(check_interval_s)
  eff_idle_debounce_s = resolve_idle_reload_debounce_s(idle_reload_debounce_s)
  py_resolver = resolve_default_python_fn or resolve_default_python_executable
  py_exe = py_resolver(python_executable)
  spawn_proc = popen_factory or subprocess.Popen
  extra_args = list(child_argv or ())

  lifecycle_lock = threading.RLock()
  state_lock = threading.Lock()
  out_lock = threading.Lock()
  reload_event = threading.Event()

  in_flight_ids: dict[str, Any] = {}
  active_async_jobs: dict[str, float] = {}
  stopping_gens: set[int] = set()

  def _prune_active_async_jobs_locked(now_m: float) -> bool:
    expired = [k for k, exp in active_async_jobs.items() if exp <= now_m]
    for k in expired:
      active_async_jobs.pop(k, None)
    return bool(active_async_jobs)

  cached_init_msg: dict[str, Any] | None = None
  cached_initialized_notif: dict[str, Any] | None = None
  child_proc: subprocess.Popen[str] | None = None
  child_reader: threading.Thread | None = None
  child_gen = 0
  child_fingerprint: tuple[Any, ...] | None = None
  failed_fingerprint: tuple[Any, ...] | None = None
  last_spawn_error = ""
  pending_reload = False
  pending_reload_fp: tuple[Any, ...] | None = None
  pending_since_mono: float | None = None
  needs_respawn = False
  stopping = False
  last_check_mono = time.monotonic()

  def _write_out_line(payload: Mapping[str, Any]) -> bool:
    try:
      with out_lock:
        stream_out.write(json.dumps(payload, default=str) + "\n")
        stream_out.flush()
      return True
    except OSError:
      return False

  def _build_child_env(*, reload_reason: str = "") -> dict[str, str]:
    env = dict(os.environ if child_env is None else child_env)
    env["GEMCAD_DIRECT_WORKER"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if reload_reason:
      env[SUPERVISOR_RELOAD_REASON_ENV] = reload_reason
    else:
      env.pop(SUPERVISOR_RELOAD_REASON_ENV, None)
    script_dir = str(target_script.parent)
    prev_py = env.get("PYTHONPATH", "")
    py_parts = [p for p in prev_py.split(os.pathsep) if p] if prev_py else []
    if not py_parts or py_parts[0] != script_dir:
      env["PYTHONPATH"] = os.pathsep.join([script_dir, *py_parts])
    return env

  def _child_stdout_loop(proc: subprocess.Popen[str], gen: int) -> None:
    nonlocal child_proc, needs_respawn
    stdout = proc.stdout
    if stdout is None:
      return
    try:
      while True:
        raw_line = stdout.readline()
        if not raw_line:
          break
        line = raw_line.strip()
        if not line:
          continue
        try:
          msg = json.loads(line)
        except json.JSONDecodeError:
          continue
        if not isinstance(msg, Mapping):
          continue
        is_response = "id" in msg and "method" not in msg
        _write_out_line(msg)
        if is_response:
          req_key = canonical_req_id_key(msg.get("id"))
          resp_jid, resp_active = _extract_response_async_job_state(msg)
          wake_watchdog = False
          with state_lock:
            if gen == child_gen:
              in_flight_ids.pop(req_key, None)
              now_resp_m = time.monotonic()
              if resp_jid:
                if resp_active:
                  active_async_jobs[resp_jid] = (
                      now_resp_m + _ASYNC_JOB_RELOAD_HOLD_TTL_S
                  )
                else:
                  active_async_jobs.pop(resp_jid, None)
              has_async = _prune_active_async_jobs_locked(now_resp_m)
              if (
                  not in_flight_ids
                  and not has_async
                  and pending_reload
                  and not stopping
              ):
                wake_watchdog = True
          if wake_watchdog:
            reload_event.set()
    finally:
      rc = proc.poll()
      if rc is None:
        try:
          rc = proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
          rc = -1
      orphaned: list[Any] = []
      planned = False
      with state_lock:
        planned = (gen in stopping_gens) or stopping
        if child_gen == gen and child_proc is proc:
          child_proc = None
        if not planned and child_gen == gen:
          orphaned = list(in_flight_ids.values())
          in_flight_ids.clear()
          if orphaned:
            needs_respawn = True
      if not planned:
        if orphaned:
          sys.stderr.write(
              f"[gemcad] MCP worker exited unexpectedly (rc={rc}) with "
              f"{len(orphaned)} in-flight request(s); returning errors and "
              "respawning.\n"
          )
          for orphan_id in orphaned:
            _write_out_line({
                "jsonrpc": "2.0",
                "id": orphan_id,
                "error": {
                    "code": -32000,
                    "message": (
                        f"GemCAD MCP worker exited unexpectedly (rc={rc});"
                        " worker is restarting cleanly."
                    ),
                },
            })
          reload_event.set()
        else:
          sys.stderr.write(
              f"[gemcad] MCP worker exited unexpectedly while idle (rc={rc});"
              " will auto-restart on next request.\n"
          )

  def _spawn_or_reload_locked(
      *,
      reason: str,
      emit_list_changed: bool,
  ) -> bool:
    nonlocal child_proc, child_reader, child_gen, child_fingerprint
    nonlocal failed_fingerprint, last_spawn_error, pending_reload
    nonlocal pending_reload_fp, pending_since_mono, needs_respawn
    nonlocal last_check_mono

    with state_lock:
      old_proc = child_proc
      old_reader = child_reader
      old_gen = child_gen
      init_copy = dict(cached_init_msg) if cached_init_msg is not None else None
      init_notif_copy = (
          dict(cached_initialized_notif)
          if cached_initialized_notif is not None
          else None
      )

    old_alive = old_proc is not None and old_proc.poll() is None
    if old_proc is not None and not old_alive:
      _terminate_supervised_child(
          old_proc, shutdown_timeout_s=shutdown_timeout_s
      )
      if (
          old_reader is not None
          and old_reader is not threading.current_thread()
      ):
        old_reader.join(timeout=2.0)

    new_fp = compute_head_source_fingerprint(
        target_script, watch_dirs, read_version_fn=read_version_fn
    )
    last_check_mono = time.monotonic()
    cmd = [
        py_exe,
        "-B",
        str(target_script),
        "--direct-worker",
        "mcp_stdio",
        *extra_args,
    ]
    reload_env_reason = (
        reason if (reason != "initial_start" and init_copy is not None) else ""
    )
    new_stderr_tail: collections.deque[str] = collections.deque(maxlen=25)
    try:
      new_proc = spawn_proc(  # pylint: disable=consider-using-with
          cmd,
          stdin=subprocess.PIPE,
          stdout=subprocess.PIPE,
          stderr=subprocess.PIPE,
          text=True,
          encoding="utf-8",
          bufsize=1,
          env=_build_child_env(reload_reason=reload_env_reason),
      )
    except OSError as err:
      detail = _format_spawn_failure_detail(
          stage="popen", rc=None, stderr_tail=(), exc=err
      )
      sys.stderr.write(f"[gemcad] Failed to spawn MCP worker ({detail}).\n")
      keep_old = old_alive and old_proc is not None and old_proc.poll() is None
      with state_lock:
        if not keep_old:
          child_proc = None
          child_reader = None
        failed_fingerprint = new_fp
        last_spawn_error = detail
        pending_reload = False
        pending_reload_fp = None
        pending_since_mono = None
        needs_respawn = False
      if keep_old:
        sys.stderr.write(
            "[gemcad] Preserving existing healthy MCP worker after failed"
            f" reload ({reason}).\n"
        )
      return False

    stderr_pump = _start_child_stderr_pump(new_proc, new_stderr_tail)

    if init_copy is not None:
      replayed = _replay_initialize_sync(
          new_proc,
          init_copy,
          init_notif_copy,
          timeout_s=init_timeout_s,
      )
      if not replayed:
        _terminate_supervised_child(new_proc, shutdown_timeout_s=1.0)
        if stderr_pump is not None:
          stderr_pump.join(timeout=0.5)
        detail = _format_spawn_failure_detail(
            stage="initialize_replay",
            rc=new_proc.poll(),
            stderr_tail=new_stderr_tail,
        )
        sys.stderr.write(
            "[gemcad] Failed replaying initialize to restarted MCP worker"
            f" ({detail}).\n"
        )
        keep_old = (
            old_alive and old_proc is not None and old_proc.poll() is None
        )
        with state_lock:
          if not keep_old:
            child_proc = None
            child_reader = None
          failed_fingerprint = new_fp
          last_spawn_error = detail
          pending_reload = False
          pending_reload_fp = None
          pending_since_mono = None
          needs_respawn = False
        if keep_old:
          sys.stderr.write(
              "[gemcad] Preserving existing healthy MCP worker after failed"
              f" reload ({reason}).\n"
          )
        return False

    with state_lock:
      if old_proc is not None and old_alive:
        stopping_gens.add(old_gen)
      child_gen += 1
      active_async_jobs.clear()
      new_gen = child_gen
      child_proc = new_proc
      child_fingerprint = new_fp
      failed_fingerprint = None
      last_spawn_error = ""
      pending_reload = False
      pending_reload_fp = None
      pending_since_mono = None
      needs_respawn = False
      new_reader = threading.Thread(
          target=_child_stdout_loop,
          args=(new_proc, new_gen),
          name=f"gemcad-supervisor-stdout-{new_gen}",
          daemon=True,
      )
      child_reader = new_reader
    new_reader.start()

    if old_proc is not None and old_alive:
      _terminate_supervised_child(
          old_proc, shutdown_timeout_s=shutdown_timeout_s
      )
      if (
          old_reader is not None
          and old_reader is not threading.current_thread()
      ):
        old_reader.join(timeout=2.0)

    if emit_list_changed and init_copy is not None:
      _write_out_line({
          "jsonrpc": "2.0",
          "method": "notifications/tools/list_changed",
      })
    if reason != "initial_start":
      ver_str = str(new_fp[1]) if new_fp and len(new_fp) > 1 else ""
      sys.stderr.write(
          f"[gemcad] Reloaded MCP worker (reason={reason}, pid={new_proc.pid},"
          f" version={ver_str or 'unknown'}).\n"
      )
    return True

  def _watchdog_loop() -> None:
    nonlocal pending_reload, pending_reload_fp, pending_since_mono
    nonlocal last_check_mono
    while True:
      with state_lock:
        wait_timeout = eff_interval
        if (
            pending_reload
            and eff_idle_debounce_s > 0.0
            and pending_since_mono is not None
            and not in_flight_ids
        ):
          remaining_s = eff_idle_debounce_s - (
              time.monotonic() - pending_since_mono
          )
          wait_timeout = min(eff_interval, max(0.01, remaining_s))
      woken = reload_event.wait(timeout=wait_timeout)
      reload_event.clear()
      with state_lock:
        if stopping:
          return
        cur_fp = child_fingerprint
        cur_failed_fp = failed_fingerprint
        cur_needs_respawn = needs_respawn
        cur_pending = pending_reload
        cur_pending_since = pending_since_mono
        cur_in_flight = len(in_flight_ids)
        cur_proc = child_proc

      if cur_needs_respawn and cur_proc is None and cur_in_flight == 0:
        with lifecycle_lock:
          with state_lock:
            do_respawn = (
                not stopping
                and needs_respawn
                and child_proc is None
                and not in_flight_ids
            )
          if do_respawn:
            _spawn_or_reload_locked(
                reason="crash_recovery", emit_list_changed=True
            )
        continue

      now_m = time.monotonic()
      if not woken or (now_m - last_check_mono) >= eff_interval:
        fresh_fp = compute_head_source_fingerprint(
            target_script, watch_dirs, read_version_fn=read_version_fn
        )
        now_m = time.monotonic()
        last_check_mono = now_m
        if fresh_fp is not None and cur_fp is not None:
          if fresh_fp != cur_fp and fresh_fp != cur_failed_fp:
            with state_lock:
              if child_fingerprint == cur_fp:
                if not pending_reload or pending_reload_fp != fresh_fp:
                  pending_reload = True
                  pending_reload_fp = fresh_fp
                  pending_since_mono = now_m
                cur_pending = pending_reload
                cur_pending_since = pending_since_mono
                cur_in_flight = len(in_flight_ids)
          elif fresh_fp == cur_fp:
            with state_lock:
              if child_fingerprint == cur_fp and pending_reload:
                pending_reload = False
                pending_reload_fp = None
                pending_since_mono = None
                cur_pending = False
                cur_pending_since = None

      debounce_elapsed = eff_idle_debounce_s <= 0.0 or (
          cur_pending_since is not None
          and (now_m - cur_pending_since) >= eff_idle_debounce_s
      )
      if cur_pending and cur_in_flight == 0 and debounce_elapsed:
        with lifecycle_lock:
          with state_lock:
            now_reload_m = time.monotonic()
            has_async = _prune_active_async_jobs_locked(now_reload_m)
            debounce_ready = eff_idle_debounce_s <= 0.0 or (
                pending_since_mono is not None
                and (now_reload_m - pending_since_mono) >= eff_idle_debounce_s
            )
            do_reload = (
                not stopping
                and pending_reload
                and not in_flight_ids
                and not has_async
                and debounce_ready
            )
          if do_reload:
            _spawn_or_reload_locked(
                reason="head_updated", emit_list_changed=True
            )

  with lifecycle_lock:
    _spawn_or_reload_locked(reason="initial_start", emit_list_changed=False)

  watchdog = threading.Thread(
      target=_watchdog_loop,
      name="gemcad-supervisor-watchdog",
      daemon=True,
  )
  watchdog.start()

  try:
    for raw_line in stream_in:
      line = str(raw_line).strip()
      if not line:
        continue
      try:
        msg = json.loads(line)
      except json.JSONDecodeError as err:
        sys.stderr.write(
            f"[gemcad] Supervisor ignoring malformed JSON line: {err}\n"
        )
        continue
      if not isinstance(msg, Mapping):
        continue

      method = str(msg.get("method") or "")
      has_id = "id" in msg
      req_id = msg.get("id")
      req_key = canonical_req_id_key(req_id) if has_id else ""

      with lifecycle_lock:
        if method == "initialize" and has_id:
          with state_lock:
            cached_init_msg = dict(msg)
        elif method == "notifications/initialized" and not has_id:
          with state_lock:
            cached_initialized_notif = dict(msg)

        incoming_async_jid = _extract_request_async_job_id(msg)
        with state_lock:
          proc_dead = child_proc is None or child_proc.poll() is not None
          is_idle = not in_flight_ids
          has_async = _prune_active_async_jobs_locked(time.monotonic()) or bool(
              incoming_async_jid
          )
          can_hot_reload = is_idle and not has_async
          should_reload = pending_reload and can_hot_reload
          cur_fp = child_fingerprint
          cur_failed_fp = failed_fingerprint

        if proc_dead:
          spawned = _spawn_or_reload_locked(
              reason="crash_recovery", emit_list_changed=True
          )
          if not spawned:
            if has_id:
              with state_lock:
                err_detail = last_spawn_error
              err_msg = "GemCAD MCP worker could not be started cleanly."
              if err_detail:
                err_msg = f"{err_msg} ({err_detail})"
              _write_out_line({
                  "jsonrpc": "2.0",
                  "id": req_id,
                  "error": {
                      "code": -32000,
                      "message": err_msg,
                  },
              })
            continue
        elif should_reload:
          reloaded = _spawn_or_reload_locked(
              reason="head_updated", emit_list_changed=True
          )
          if not reloaded:
            with state_lock:
              still_alive = child_proc is not None and child_proc.poll() is None
              err_detail = last_spawn_error
            if not still_alive:
              if has_id:
                err_msg = "GemCAD MCP worker could not be started cleanly."
                if err_detail:
                  err_msg = f"{err_msg} ({err_detail})"
                _write_out_line({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32000,
                        "message": err_msg,
                    },
                })
              continue
        elif (
            can_hot_reload
            and (time.monotonic() - last_check_mono) >= eff_interval
        ):
          fresh_fp = compute_head_source_fingerprint(
              target_script, watch_dirs, read_version_fn=read_version_fn
          )
          last_check_mono = time.monotonic()
          if (
              fresh_fp is not None
              and cur_fp is not None
              and fresh_fp != cur_fp
              and fresh_fp != cur_failed_fp
          ):
            reloaded = _spawn_or_reload_locked(
                reason="head_updated", emit_list_changed=True
            )
            if not reloaded:
              with state_lock:
                still_alive = (
                    child_proc is not None and child_proc.poll() is None
                )
                err_detail = last_spawn_error
              if not still_alive:
                if has_id:
                  err_msg = "GemCAD MCP worker could not be started cleanly."
                  if err_detail:
                    err_msg = f"{err_msg} ({err_detail})"
                  _write_out_line({
                      "jsonrpc": "2.0",
                      "id": req_id,
                      "error": {
                          "code": -32000,
                          "message": err_msg,
                      },
                  })
                continue

        encoded_line = json.dumps(dict(msg)) + "\n"
        forwarded = False
        for attempt in range(2):
          with state_lock:
            active_proc = child_proc
            if active_proc is not None and has_id:
              in_flight_ids[req_key] = req_id
          if active_proc is None or active_proc.stdin is None:
            if attempt == 0 and _spawn_or_reload_locked(
                reason="crash_recovery", emit_list_changed=True
            ):
              continue
            break
          try:
            active_proc.stdin.write(encoded_line)
            active_proc.stdin.flush()
            forwarded = True
            break
          except OSError:
            with state_lock:
              if has_id:
                in_flight_ids.pop(req_key, None)
            if attempt == 0 and _spawn_or_reload_locked(
                reason="broken_pipe_recovery", emit_list_changed=True
            ):
              continue
            break

        if not forwarded and has_id:
          with state_lock:
            in_flight_ids.pop(req_key, None)
            err_detail = last_spawn_error
          pipe_err_msg = (
              "GemCAD MCP worker pipe unavailable after restart attempt."
          )
          if err_detail:
            pipe_err_msg = f"{pipe_err_msg} ({err_detail})"
          _write_out_line({
              "jsonrpc": "2.0",
              "id": req_id,
              "error": {
                  "code": -32000,
                  "message": pipe_err_msg,
              },
          })
        elif forwarded and not has_id and method == "notifications/cancelled":
          raw_params = msg.get("params")
          if isinstance(raw_params, Mapping):
            target_cancel_id = (
                raw_params.get("requestId")
                if "requestId" in raw_params
                else raw_params.get("request_id")
            )
            if target_cancel_id is not None:
              cancel_key = canonical_req_id_key(target_cancel_id)
              wake_after_cancel = False
              with state_lock:
                in_flight_ids.pop(cancel_key, None)
                if not in_flight_ids and pending_reload and not stopping:
                  wake_after_cancel = True
              if wake_after_cancel:
                reload_event.set()
  finally:
    with state_lock:
      stopping = True
    reload_event.set()
    with lifecycle_lock:
      with state_lock:
        final_proc = child_proc
        final_reader = child_reader
        if final_proc is not None and final_proc.poll() is None:
          stopping_gens.add(child_gen)
      _terminate_supervised_child(
          final_proc, shutdown_timeout_s=shutdown_timeout_s
      )
      if final_reader is not None:
        final_reader.join(timeout=max(2.0, float(shutdown_timeout_s)))
    watchdog.join(timeout=2.0)
  return 0
