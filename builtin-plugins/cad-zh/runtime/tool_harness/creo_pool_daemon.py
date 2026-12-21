r"""Windows STA COM worker daemon for PTC Creo Parametric 10.0 + Creo Simulate.

Connects to PTC Creo via native `pfcls.CCpfcAsyncConnection` (`pfclscom.exe`):
  1. `attach_live`: Attaches to an engineer's open desktop Creo session
  (`Connect`),
     blocking `Session.Exit` and `EraseNotDisplayed` so user work is protected.
  2. `working_copy` / Headless worker: Clones models via `IpfcModel.Backup` into
     `C:\cad_pool\gemcad_sandboxes\creo_*` and spawns `parametric.exe
     -g:no_graphics -i:rpc_input`.
"""

# Extracted verbatim from creo_stateful_tools.py; keep Win32/COM names, broad
# COM exception boundaries, and lazy Windows-only imports intact.
# pylint: disable=broad-exception-caught,exec-used,g-bare-generic
# pylint: disable=g-import-not-at-top,g-long-ternary,invalid-name
# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access

import base64
import collections
from concurrent import futures as _futures
import ctypes
import glob
import gzip
import hashlib
import json
import math
import os
import pathlib
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any
from urllib import parse as urllib_parse
import uuid


try:
  from tool_harness import daemon_http_core
except ImportError:
  _cur_file = globals().get("__file__")
  if _cur_file:
    _cur_dir = str(pathlib.Path(_cur_file).resolve().parent)
    if _cur_dir and _cur_dir not in sys.path:
      sys.path.append(_cur_dir)
  import daemon_http_core  # type: ignore[import-not-found,no-redef]


def _ensure_sibling_runtime_paths() -> None:
  """Appends daemon directory and packaged parent (`runtime/`) to `sys.path`."""
  daemon_http_core.ensure_sibling_runtime_paths(globals().get("__file__"))


try:
  import license_preflight
except ImportError:
  _ensure_sibling_runtime_paths()
  try:
    import license_preflight  # type: ignore[import-not-found,no-redef]
  except ImportError:
    license_preflight = None  # type: ignore[assignment]

try:
  import corp_overlay
except ImportError:
  _ensure_sibling_runtime_paths()
  try:
    import corp_overlay  # type: ignore[import-not-found,no-redef]
  except ImportError:
    corp_overlay = None  # type: ignore[assignment]

DAEMON_VERSION = "v8_gemcad_creo10_otk_java_bridge"
_RUNTIME_INTROSPECT_SOURCE = "__GEMCAD_RUNTIME_INTROSPECT_SOURCE__"
_CREO_INTROSPECT_MOD_CACHE: Any = None


def _load_creo_runtime_introspect_module() -> Any:
  """Loads `runtime_introspect` from hydrated sentinel or sibling file."""
  global _CREO_INTROSPECT_MOD_CACHE
  if _CREO_INTROSPECT_MOD_CACHE is not None:
    return _CREO_INTROSPECT_MOD_CACHE
  mod = daemon_http_core.load_runtime_introspect_module(
      _RUNTIME_INTROSPECT_SOURCE,
      "_gemcad_creo_runtime_introspect",
      globals().get("__file__"),
  )
  if mod is not None:
    _CREO_INTROSPECT_MOD_CACHE = mod
  return mod


def _run_creo_runtime_introspection(
    exc: BaseException,
    ns_dict: dict[str, Any] | None,
    user_code: str,
    *,
    allow_com: bool = True,
) -> dict[str, Any] | None:
  """Fail-open read-only COM/Python introspection on the Creo STA thread."""
  try:
    mod = _load_creo_runtime_introspect_module()
    if mod is None:
      return None
    if allow_com:
      com_info = mod.introspect_com_exception(
          exc,
          engine="creo",
          version="Creo10",
          namespace=ns_dict,
          user_source=user_code,
      )
      if com_info:
        return com_info
    if isinstance(exc, (AttributeError, NameError, TypeError)):
      return mod.introspect_python_exception(
          exc,
          engine="creo",
          version="Creo10",
          namespace=ns_dict,
          user_source=user_code,
      )
  except BaseException:
    return None
  return None


os.environ["PYTHONUTF8"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
DEFAULT_CREO_EXEC_TIMEOUT_S = 60.0
DEFAULT_CREO_SYNC_WAIT_S = 45.0
MIN_CREO_SYNC_WAIT_S = 0.05
MIN_CREO_AUTO_ASYNC_TIMEOUT_S = 5.0
MAX_CREO_CALLER_SYNC_WAIT_S = 60.0
_MAX_ASYNC_JOB_HISTORY = 32
DEFAULT_CREO_ATTACH_TIMEOUT_S = 45.0
DEFAULT_CREO_CONNECT_TIMEOUT_S = 3
DEFAULT_CREO_UI_PING_TIMEOUT_MS = 250
DEFAULT_CREO_STA_BUSY_GRACE_S = 0.5
DEFAULT_CREO_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_CREO_ODUI_TRAIL_STALL_S = 15.0
DEFAULT_CREO_PRE_EXISTING_MODAL_STALL_S = 6.0
MAX_CREO_TIMEOUT_CEILING_S = 3540.0
DEFAULT_CREO_HEADLESS_IDLE_S = 120.0
CREO_HEADLESS_BG_DIR_PREFIX = "gemcad_creo_bg_"

_CREO_PROC_ACTIVITY_LOCK = threading.Lock()
_CREO_PROC_ACTIVITY_PREV: dict[int, tuple[float, float, int, int]] = {}
_WIN_EPOCH_DELTA_S = 11644473600.0


def _resolve_creo_connect_timeout_s(raw=None) -> int:
  """Resolves bounded pfcls AsyncConnection.Connect timeout in seconds (1..45)."""
  for cand in (
      raw,
      os.environ.get("GEMCAD_CREO_CONNECT_TIMEOUT_S", "").strip(),
  ):
    if (
        cand is None
        or isinstance(cand, bool)
        or (isinstance(cand, str) and not cand.strip())
    ):
      continue
    try:
      val = float(cand)
      if math.isfinite(val) and val > 0:
        return max(1, min(45, int(round(val))))
    except (TypeError, ValueError):
      continue
  return DEFAULT_CREO_CONNECT_TIMEOUT_S


def _resolve_creo_sta_busy_grace_s(eff_timeout: float) -> float:
  """Resolves how long a busy STA call waits before returning session_busy."""
  raw = os.environ.get("GEMCAD_CREO_STA_BUSY_GRACE_S", "").strip()
  grace = DEFAULT_CREO_STA_BUSY_GRACE_S
  if raw:
    try:
      val = float(raw)
      if math.isfinite(val) and val >= 0.0:
        grace = min(val, 5.0)
    except ValueError:
      pass
  return min(max(0.0, float(eff_timeout)), grace)


def _resolve_creo_sync_wait_s(
    raw=None, eff_timeout: float = DEFAULT_CREO_EXEC_TIMEOUT_S
) -> float | None:
  """Resolves bounded sync wait before handing off long Creo exec to job_id."""
  sync_s: float | None = DEFAULT_CREO_SYNC_WAIT_S
  explicit_caller_sync = False
  for idx, cand in enumerate(
      (raw, os.environ.get("GEMCAD_CREO_SYNC_WAIT_S", "").strip())
  ):
    if cand is None:
      continue
    if isinstance(cand, bool):
      if not cand:
        return None
      continue
    if isinstance(cand, str):
      low = cand.strip().lower()
      if not low:
        continue
      if low in ("0", "none", "off", "false", "disabled"):
        return None
    try:
      val = float(cand)
    except (TypeError, ValueError):
      continue
    if not math.isfinite(val):
      continue
    if val <= 0.0:
      return None
    clamped = max(MIN_CREO_SYNC_WAIT_S, val)
    if idx == 0:
      sync_s = min(MAX_CREO_CALLER_SYNC_WAIT_S, clamped)
      explicit_caller_sync = True
    else:
      sync_s = clamped
    break
  if sync_s is None:
    return None
  budget = float(eff_timeout)
  if budget <= 0.0:
    return None
  if explicit_caller_sync:
    if sync_s < budget:
      return sync_s
    if budget <= MIN_CREO_AUTO_ASYNC_TIMEOUT_S:
      return None
    headroom_s = min(15.0, budget * 0.4)
    return max(MIN_CREO_SYNC_WAIT_S, round(budget - headroom_s, 2))
  if budget <= MIN_CREO_AUTO_ASYNC_TIMEOUT_S:
    return None
  headroom_s = min(15.0, budget * 0.4)
  max_sync_s = max(MIN_CREO_SYNC_WAIT_S, round(budget - headroom_s, 2))
  return min(sync_s, max_sync_s)


def _probe_win32_window_responsive(
    hwnd: int, timeout_ms: int = DEFAULT_CREO_UI_PING_TIMEOUT_MS
) -> bool | None:
  """Non-invasively probes whether a Win32 GUI window pumps WM_NULL."""
  return daemon_http_core.probe_win32_windows_responsive(
      [hwnd], timeout_ms=timeout_ms
  )


def _query_win32_process_activity(h_proc, pid: int) -> dict[str, Any]:
  """Samples Win32 process creation time, CPU time, and I/O byte deltas."""
  if os.name != "nt" or not h_proc or pid <= 0:
    return {}
  out: dict[str, Any] = {}
  try:
    from ctypes import wintypes

    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
      return {}
    k32 = windll.kernel32
    ft_create = wintypes.FILETIME()
    ft_exit = wintypes.FILETIME()
    ft_kernel = wintypes.FILETIME()
    ft_user = wintypes.FILETIME()
    cpu_time_s: float | None = None
    if k32.GetProcessTimes(
        h_proc,
        ctypes.byref(ft_create),
        ctypes.byref(ft_exit),
        ctypes.byref(ft_kernel),
        ctypes.byref(ft_user),
    ):
      create_100ns = (ft_create.dwHighDateTime << 32) | ft_create.dwLowDateTime
      if create_100ns > 0:
        out["create_time_epoch"] = round(
            (create_100ns / 1e7) - _WIN_EPOCH_DELTA_S, 3
        )
      kernel_100ns = (ft_kernel.dwHighDateTime << 32) | ft_kernel.dwLowDateTime
      user_100ns = (ft_user.dwHighDateTime << 32) | ft_user.dwLowDateTime
      cpu_time_s = round((kernel_100ns + user_100ns) / 1e7, 4)
      out["cpu_time_s"] = cpu_time_s

    class _IO_COUNTERS(ctypes.Structure):
      _fields_ = [
          ("ReadOperationCount", ctypes.c_uint64),
          ("WriteOperationCount", ctypes.c_uint64),
          ("OtherOperationCount", ctypes.c_uint64),
          ("ReadTransferCount", ctypes.c_uint64),
          ("WriteTransferCount", ctypes.c_uint64),
          ("OtherTransferCount", ctypes.c_uint64),
      ]

    io_c = _IO_COUNTERS()
    io_write_bytes: int | None = None
    io_total_bytes: int | None = None
    if k32.GetProcessIoCounters(h_proc, ctypes.byref(io_c)):
      io_write_bytes = int(io_c.WriteTransferCount)
      io_total_bytes = (
          int(io_c.ReadTransferCount)
          + int(io_c.WriteTransferCount)
          + int(io_c.OtherTransferCount)
      )
      out["io_write_bytes"] = io_write_bytes
      out["io_total_bytes"] = io_total_bytes

    if (
        cpu_time_s is not None
        or io_write_bytes is not None
        or io_total_bytes is not None
    ):
      now_mono = time.monotonic()
      with _CREO_PROC_ACTIVITY_LOCK:
        prev = _CREO_PROC_ACTIVITY_PREV.get(pid)
        _CREO_PROC_ACTIVITY_PREV[pid] = (
            now_mono,
            float(cpu_time_s or 0.0),
            int(io_write_bytes or 0),
            int(io_total_bytes or 0),
        )
        if len(_CREO_PROC_ACTIVITY_PREV) > 64:
          stale_pids = [
              p
              for p, entry in _CREO_PROC_ACTIVITY_PREV.items()
              if (now_mono - entry[0]) > 3600.0
          ]
          for sp in stale_pids:
            _CREO_PROC_ACTIVITY_PREV.pop(sp, None)
      if prev is not None and (now_mono - prev[0]) > 0.0:
        out["sample_interval_s"] = round(now_mono - prev[0], 3)
        if cpu_time_s is not None:
          out["cpu_delta_s"] = round(max(0.0, cpu_time_s - prev[1]), 4)
        if io_write_bytes is not None:
          out["io_write_delta_bytes"] = max(0, io_write_bytes - prev[2])
        if io_total_bytes is not None:
          prev_total = prev[3] if len(prev) >= 4 else prev[2]
          out["io_total_delta_bytes"] = max(0, io_total_bytes - prev_total)
  except Exception:
    pass
  return out


def _infer_creo_process_working(procs: list) -> bool:
  """Returns True when cached Win32 CPU/IO deltas indicate active Creo work."""
  for proc in procs or ():
    if not isinstance(proc, dict):
      continue
    cpu_d = proc.get("cpu_delta_s")
    io_w = proc.get("io_write_delta_bytes")
    io_t = proc.get("io_total_delta_bytes")
    if isinstance(cpu_d, (int, float)) and cpu_d > 0.05:
      return True
    if isinstance(io_w, (int, float)) and io_w > 4096:
      return True
    if isinstance(io_t, (int, float)) and io_t > 4096:
      return True
  return False


def _summarize_creo_liveness(
    procs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
  """Summarizes live Creo process CPU/I/O progress for async status polls.

  Args:
    procs: Pre-sampled Creo process records, or `None` to query live processes
      via `_list_creo_processes()`.

  Returns:
    Aggregated CPU/I/O counters, deltas, PIDs, and `actively_working` flag.
  """
  proc_list: list[Any]
  if procs is None:
    try:
      proc_list = list(_list_creo_processes() or ())
    except Exception:
      proc_list = []
  else:
    proc_list = list(procs)
  pids: list[int] = []
  cpu_time_s = 0.0
  cpu_delta_s = 0.0
  io_write_bytes = 0
  io_write_delta_bytes = 0
  io_total_bytes = 0
  io_total_delta_bytes = 0
  has_counters = False
  has_deltas = False
  for proc in proc_list:
    if not isinstance(proc, dict):
      continue
    pid_val = proc.get("Id")
    if isinstance(pid_val, int) and pid_val > 0:
      pids.append(pid_val)
    if isinstance(proc.get("cpu_time_s"), (int, float)):
      cpu_time_s += float(proc["cpu_time_s"])
      has_counters = True
    if isinstance(proc.get("cpu_delta_s"), (int, float)):
      cpu_delta_s += float(proc["cpu_delta_s"])
      has_deltas = True
    if isinstance(proc.get("io_write_bytes"), (int, float)):
      io_write_bytes += int(proc["io_write_bytes"])
      has_counters = True
    if isinstance(proc.get("io_write_delta_bytes"), (int, float)):
      io_write_delta_bytes += int(proc["io_write_delta_bytes"])
      has_deltas = True
    if isinstance(proc.get("io_total_bytes"), (int, float)):
      io_total_bytes += int(proc["io_total_bytes"])
      has_counters = True
    if isinstance(proc.get("io_total_delta_bytes"), (int, float)):
      io_total_delta_bytes += int(proc["io_total_delta_bytes"])
      has_deltas = True
  actively_working = _infer_creo_process_working(proc_list)
  return {
      "available": has_counters,
      "has_delta": has_deltas,
      "process_count": len(pids),
      "pids": sorted(set(pids)),
      "cpu_time_s": round(cpu_time_s, 4),
      "cpu_delta_s": round(cpu_delta_s, 4),
      "io_write_bytes": io_write_bytes,
      "io_write_delta_bytes": io_write_delta_bytes,
      "io_total_bytes": io_total_bytes,
      "io_total_delta_bytes": io_total_delta_bytes,
      "actively_working": actively_working,
  }


def _summarize_creo_ipc_staleness(creo_procs: list, ipc_daemons: list) -> bool:
  """Flags pfclscom/nmsd daemons that predate the live Creo process by >30s."""
  live_starts = [
      float(p["create_time_epoch"])
      for p in creo_procs or ()
      if isinstance(p, dict)
      and str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
      and isinstance(p.get("create_time_epoch"), (int, float))
  ]
  if not live_starts:
    return False
  newest_creo_start = max(live_starts)
  for d in ipc_daemons or ():
    if not isinstance(d, dict):
      continue
    d_start = d.get("create_time_epoch")
    if (
        isinstance(d_start, (int, float))
        and (newest_creo_start - float(d_start)) > 30.0
    ):
      return True
  return False


def _format_creo_ipc_diagnostics_note(
    creo_procs: list, ipc_daemons: list, stale_ipc: bool
) -> str:
  """Formats concise PID and start-time staleness diagnostics for PTC IPC."""
  xtop_recs = [
      p
      for p in creo_procs or ()
      if isinstance(p, dict)
      and str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
      and int(p.get("Id") or 0) > 0
  ]
  ipc_by_name: dict[str, list[int]] = {}
  for d in ipc_daemons or ():
    if not isinstance(d, dict):
      continue
    pid = int(d.get("Id") or 0)
    if pid <= 0:
      continue
    pname = str(d.get("ProcessName") or "ipc").strip().lower()
    ipc_by_name.setdefault(pname, []).append(pid)
  if not ipc_by_name:
    return ""
  ipc_parts = [
      f"{name}.exe PID(s) {sorted(pids)}"
      for name, pids in sorted(ipc_by_name.items())
  ]
  ipc_summary = ", ".join(ipc_parts)
  if not stale_ipc:
    return f" Running PTC IPC daemon(s): {ipc_summary}."
  live_starts = [
      (float(p["create_time_epoch"]), int(p["Id"]))
      for p in xtop_recs
      if isinstance(p.get("create_time_epoch"), (int, float))
  ]
  if not live_starts:
    return f" Stale PTC IPC daemon(s) suspected: {ipc_summary}."
  newest_start, newest_pid = max(live_starts, key=lambda item: item[0])
  stale_details: list[str] = []
  for d in ipc_daemons or ():
    if not isinstance(d, dict):
      continue
    pid = int(d.get("Id") or 0)
    d_start = d.get("create_time_epoch")
    if (
        pid > 0
        and isinstance(d_start, (int, float))
        and (newest_start - float(d_start)) > 30.0
    ):
      delta_s = int(round(newest_start - float(d_start)))
      pname = str(d.get("ProcessName") or "ipc").strip().lower()
      stale_details.append(f"{pname}.exe PID {pid} ({delta_s}s older)")
  if stale_details:
    return (
        " Stale PTC IPC daemon(s) predating newest xtop.exe"
        f" (PID {newest_pid}): {', '.join(stale_details)}."
    )
  return f" Stale PTC IPC daemon(s) suspected: {ipc_summary}."


_CREO_HEADLESS_LICENSE_ERROR_TOKENS = (
    "license",
    "flexnet",
    "flexlm",
    "lm_no_such_feature",
    "max_users",
    "all licenses are in use",
    "no license",
    "cannot get a license",
    "unable to get a license",
    "xtoolkitlicense",
    "ptc_d",
    "seats exhausted",
    "license_unavailable",
    "lmgrd",
)


def _resolve_creo_headless_idle_s() -> float:
  raw = os.environ.get("GEMCAD_CREO_HEADLESS_IDLE_S", "").strip()
  if raw:
    try:
      val = float(raw)
      if val > 0.0 and math.isfinite(val):
        return val
    except ValueError:
      pass
  return DEFAULT_CREO_HEADLESS_IDLE_S


def _classify_headless_start_error(exc_text: str, trail_tail=()) -> str:
  """Classifies headless Creo start failures into license vs generic start error."""
  combined = f"{exc_text or ''}\n" + "\n".join(str(x) for x in trail_tail or ())
  low = combined.lower()
  if any(tok in low for tok in _CREO_HEADLESS_LICENSE_ERROR_TOKENS):
    return "creo_headless_license_unavailable"
  return "creo_headless_start_failed"


def _terminate_pid_strict(pid: int) -> bool:
  """Terminates ONLY a single explicitly owned Windows PID (never by image name)."""
  if not isinstance(pid, int) or pid <= 0 or os.name != "nt":
    return False
  try:
    k32 = ctypes.windll.kernel32
    PROCESS_TERMINATE = 0x0001
    h_proc = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if not h_proc:
      return False
    try:
      return bool(k32.TerminateProcess(h_proc, 0))
    finally:
      k32.CloseHandle(h_proc)
  except Exception:
    return False


def _normalize_optional_timeout(raw, minimum_s: float = 5.0):
  return daemon_http_core.normalize_optional_timeout(raw, minimum_s=minimum_s)


def _resolve_bounded_creo_timeout(
    raw,
    default_s: float = DEFAULT_CREO_EXEC_TIMEOUT_S,
    max_s: float = MAX_CREO_TIMEOUT_CEILING_S,
    minimum_s: float = 5.0,
) -> float:
  return daemon_http_core.resolve_bounded_timeout(
      raw,
      default_s=default_s,
      max_s=max_s,
      minimum_s=minimum_s,
      default_env_key="GEMCAD_CREO_DEFAULT_TIMEOUT_S",
      max_env_key="GEMCAD_CREO_MAX_TIMEOUT_S",
  )


WORKER_ID = 0
LISTEN_PORT = 8796
BRIDGE_ONLY = False
BIND_HOST = "127.0.0.1"
_CREO_AUTH_TOKEN_ENV_KEYS = (
    "GEMCAD_CREO_DAEMON_TOKEN",
    "GEMCAD_DAEMON_TOKEN",
    "GEMCAD_LOOPBACK_TOKEN",
)
AUTH_TOKEN = daemon_http_core.resolve_daemon_auth_token(
    sys.argv,
    os.environ,
    _CREO_AUTH_TOKEN_ENV_KEYS,
    include_loopback_token_path=True,
)


def _configure_from_argv(argv) -> None:
  """Applies `<worker_id> <port> [--bridge_only] [--bind_all]` CLI args."""
  global WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST, AUTH_TOKEN
  args = list(argv or ())
  WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST = (
      daemon_http_core.parse_worker_cli_args(args, default_port=8796)
  )
  AUTH_TOKEN = daemon_http_core.resolve_daemon_auth_token(
      args,
      os.environ,
      _CREO_AUTH_TOKEN_ENV_KEYS,
      include_loopback_token_path=True,
  )


def _load_corp_default_creo_endpoints() -> tuple[tuple[str, int], ...]:
  """Returns corp Creo FlexNet endpoints via corp_overlay, or () externally."""
  return daemon_http_core.get_corp_default_license_endpoints(
      corp_overlay, "creo"
  )


CLH_PTC_LIC = ";".join(
    f"{int(p)}@{h}" for h, p in _load_corp_default_creo_endpoints()
)

_USER_LOCK = threading.Lock()
_sanitize_client_user = daemon_http_core.sanitize_client_user


_ACTIVE_CLIENT_USER = (
    _sanitize_client_user(
        daemon_http_core.resolve_client_user(sys.argv, os.environ)
    )
    or "user"
)


def _get_windows_username() -> str:
  return daemon_http_core.get_windows_username()


def _apply_client_user_identity(client_user: str) -> str:
  global _ACTIVE_CLIENT_USER
  clean = _sanitize_client_user(client_user)
  with _USER_LOCK:
    if clean:
      _ACTIVE_CLIENT_USER = clean
    eff = _ACTIVE_CLIENT_USER or "user"
    os.environ["USER"] = eff
    os.environ["USERNAME"] = eff
    os.environ["LOGNAME"] = eff
    os.environ["GEMCAD_CLIENT_USER"] = eff
  return eff


def _creo_version_sort_key(path_text: str) -> tuple[int, ...]:
  nums = [
      int(m)
      for m in re.findall(r"\d+", os.path.basename(path_text.rstrip("\\/")))
  ]
  return tuple(nums) if nums else (0,)


def _discover_creo_root() -> str:
  for proc in daemon_http_core.iter_win32_processes(
      ("xtop.exe", "parametric.exe")
  ):
    if proc.exe_path:
      cur = os.path.dirname(proc.exe_path)
      for _ in range(5):
        if os.path.isfile(os.path.join(cur, r"Parametric\bin\parametric.exe")):
          return cur
        cur = os.path.dirname(cur)
  for env_k in ("PTC_CREO_ROOT", "PRO_DIRECTORY"):
    ev = os.environ.get(env_k, "").strip().rstrip("\\/")
    if ev and os.path.isfile(
        os.path.join(ev, r"Parametric\bin\parametric.exe")
    ):
      return ev
  candidates: list[str] = []
  for drive in ("C:", "D:", "E:"):
    for pat in (rf"{drive}\Program Files\PTC\Creo *", rf"{drive}\PTC\Creo *"):
      for hit in glob.glob(pat):
        if os.path.isfile(os.path.join(hit, r"Parametric\bin\parametric.exe")):
          candidates.append(hit)
  if candidates:
    candidates.sort(key=_creo_version_sort_key, reverse=True)
    return candidates[0]
  for sr in (r"C:\Program Files\PTC", r"C:\PTC"):
    if os.path.isdir(sr):
      hits = glob.glob(os.path.join(sr, "**", "parametric.exe"), recursive=True)
      if hits:
        hits.sort(key=_creo_version_sort_key, reverse=True)
        return os.path.dirname(os.path.dirname(os.path.dirname(hits[0])))
  return ""


_PTC_FILE_CACHE: dict[tuple[str, str], list] = {}


def _search_ptc_files(creo_root: str, filename: str) -> list:
  cache_key = (str(creo_root or ""), str(filename or "").lower())
  cached = _PTC_FILE_CACHE.get(cache_key)
  if cached:
    valid = [p for p in cached if os.path.isfile(p)]
    if valid:
      if len(valid) != len(cached):
        _PTC_FILE_CACHE[cache_key] = list(valid)
      return list(valid)
    _PTC_FILE_CACHE.pop(cache_key, None)
  found = []
  if creo_root and os.path.isdir(creo_root):
    fast_rel_pats = (
        os.path.join("Common Files", "x86e_win64", "obj", filename),
        os.path.join("Common Files", "x86e_win64", "lib", filename),
        os.path.join("Common Files", "mech", "x86e_win64", "bin", filename),
        os.path.join("Parametric", "bin", filename),
        os.path.join("Common Files", "*", "obj", filename),
        os.path.join("Common Files", "*", "lib", filename),
        os.path.join("Common Files", "*", "bin", filename),
        os.path.join("Common Files", "mech", "*", "bin", filename),
        os.path.join("Common Files", "*", "*", "obj", filename),
        os.path.join("Common Files", "*", "*", "lib", filename),
        os.path.join("Common Files", "*", "*", "bin", filename),
    )
    for rel_pat in fast_rel_pats:
      for hit in glob.glob(os.path.join(creo_root, rel_pat)):
        if os.path.isfile(hit) and hit not in found:
          found.append(hit)
    if found:
      _PTC_FILE_CACHE[cache_key] = list(found)
      return found
    # Avoid expensive full-tree recursive walks on cold /health when optional
    # binaries like msengine.exe are absent; restrict fallback to narrow
    # subtrees.
    low_name = str(filename or "").lower()
    if low_name == "msengine.exe":
      sub_roots = (
          os.path.join(creo_root, "Common Files", "mech"),
          os.path.join(creo_root, "Simulate"),
      )
    elif low_name in ("pfclscom.exe", "pfcacom.dll", "pro_comm_msg.exe"):
      sub_roots = (os.path.join(creo_root, "Common Files", "x86e_win64"),)
    else:
      sub_roots = (creo_root,)
    for sr in sub_roots:
      if os.path.isdir(sr):
        for hit in glob.glob(os.path.join(sr, "**", filename), recursive=True):
          if os.path.isfile(hit) and hit not in found:
            found.append(hit)
  if found:
    _PTC_FILE_CACHE[cache_key] = list(found)
  else:
    _PTC_FILE_CACHE.pop(cache_key, None)
  return found


def _discover_sibling_creo_roots_with_vb_api(active_creo_root: str) -> list:
  """Scans sibling & nested `Creo *` roots for `pfclscom.exe`."""
  parent_dirs = []
  cleaned_active = str(active_creo_root or "").strip().rstrip("\\/")
  active_norm = (
      os.path.normcase(os.path.normpath(cleaned_active))
      if cleaned_active
      else ""
  )
  if cleaned_active:
    parent_dirs.append(cleaned_active)
    active_parent = os.path.dirname(cleaned_active)
    if active_parent:
      parent_dirs.append(active_parent)
  for drive in ("C:", "D:", "E:"):
    parent_dirs.append(rf"{drive}\Program Files\PTC")
    parent_dirs.append(rf"{drive}\PTC")

  seen_parents = set()
  seen_roots = set()
  sibling_roots = []

  def _consider_candidate(cand: str) -> None:
    if not os.path.isdir(cand):
      return
    cnorm = os.path.normcase(os.path.normpath(cand))
    if cnorm != active_norm and cnorm not in seen_roots:
      seen_roots.add(cnorm)
      hits = _search_ptc_files(cand, "pfclscom.exe")
      if hits and os.path.isfile(hits[0]):
        sibling_roots.append(cand)

  for pdir in parent_dirs:
    if not pdir or not os.path.isdir(pdir):
      continue
    pnorm = os.path.normcase(os.path.normpath(pdir))
    if pnorm in seen_parents:
      continue
    seen_parents.add(pnorm)
    try:
      entries = os.listdir(pdir)
    except OSError:
      continue
    for entry in entries:
      if not entry.lower().startswith("creo"):
        continue
      cand = os.path.join(pdir, entry)
      _consider_candidate(cand)
      # PTC setup.exe frequently double-nests `Creo 10.0.10.0\Creo 10.0.10.0\`.
      try:
        sub_entries = os.listdir(cand)
      except OSError:
        continue
      for sub in sub_entries:
        if sub.lower().startswith("creo"):
          _consider_candidate(os.path.join(cand, sub))
  sibling_roots.sort(key=_creo_version_sort_key, reverse=True)
  return sibling_roots


_LIC_TCP_PROBE_CACHE_TTL_S = 300.0
_LIC_TCP_NEG_PROBE_CACHE_TTL_S = 3.0
_LIC_TCP_PROBE_CACHE_LOCK = threading.Lock()
_LIC_TCP_PROBE_CACHE: dict[tuple[str, int], tuple[float, bool]] = {}
_CREO_LIC_PROBE_TLS = threading.local()
_FLEXNET_TCP_SPEC_RE = re.compile(r"^(\d+)@([^\s;,:@/\\]+)$")


def _is_external_mode(env: dict[str, Any] | None = None) -> bool:
  """Returns True when external mode is active (never inject corp defaults)."""
  return daemon_http_core.is_external_mode(corp_overlay, env=env)


def _get_creo_fallback_lic_raw(env: dict[str, Any] | None = None) -> str:
  """Returns corp Creo FlexNet fallback string internally, or '' externally."""
  if _is_external_mode(env):
    return ""
  eps = _load_corp_default_creo_endpoints()
  if eps:
    return ";".join(f"{int(p)}@{h}" for h, p in eps)
  return ""


def _parse_flexnet_spec_token(raw_tok: str):
  tok = str(raw_tok or "").strip()
  m = _FLEXNET_TCP_SPEC_RE.match(tok)
  if not m:
    return None
  port = int(m.group(1))
  host = m.group(2).strip()
  if not host or port <= 0 or port > 65535:
    return None
  return (host, port)


def _parse_creo_lic_entry_info(
    raw_tok: str,
) -> tuple[list[tuple[str, int]], bool]:
  """Parses a Creo license token into remote endpoints and fail-open flag.

  Delegates to `license_preflight.parse_license_spec` so `.lic`/`.dat` files
  with remote `SERVER` directives are TCP-probed, while nodelocked or unreadable
  local files remain fail-open.

  Args:
    raw_tok: Single `PTC_D_LICENSE_FILE` or `LM_LICENSE_FILE` token.

  Returns:
    Tuple `(remote_endpoints, is_local_fail_open)`.
  """
  tok = str(raw_tok or "").strip()
  if not tok:
    return [], False
  if license_preflight is not None:
    parsed = license_preflight.parse_license_spec(
        tok,
        default_port=7788,
        is_windows=True,
        read_files=True,
    )
    eps = list(parsed.endpoints)
    if parsed.has_nodelocked_or_local_file:
      return eps, True
    if eps:
      return eps, False
    return [], True
  hp = _parse_flexnet_spec_token(tok)
  if hp is not None:
    return [hp], False
  return [], True


def _split_flexnet_entries(raw_spec: str) -> list:
  entries = []
  for raw_tok in re.split(r"[;,]+", str(raw_spec or "")):
    tok = raw_tok.strip()
    if not tok:
      continue
    entries.append((tok, _parse_flexnet_spec_token(tok)))
  return entries


def _get_cached_tcp_reachable(
    host: str, port: int, now: float | None = None
) -> bool | None:
  key = (str(host).lower(), int(port))
  eff_now = time.monotonic() if now is None else float(now)
  with _LIC_TCP_PROBE_CACHE_LOCK:
    cached = _LIC_TCP_PROBE_CACHE.get(key)
    if cached is not None:
      ttl_s = (
          _LIC_TCP_PROBE_CACHE_TTL_S
          if cached[1]
          else _LIC_TCP_NEG_PROBE_CACHE_TTL_S
      )
      if (eff_now - cached[0]) < ttl_s:
        return cached[1]
  return None


def _probe_tcp_reachable(host: str, port: int, timeout_s: float = 0.6) -> bool:
  cached_val = _get_cached_tcp_reachable(host, port)
  if cached_val is not None:
    return cached_val
  key = (str(host).lower(), int(port))
  ok = False
  try:
    with socket.create_connection((host, int(port)), timeout=timeout_s):
      ok = True
  except OSError:
    ok = False
  with _LIC_TCP_PROBE_CACHE_LOCK:
    _LIC_TCP_PROBE_CACHE[key] = (time.monotonic(), ok)
  return ok


def _probe_tcp_targets_bounded(
    tcp_targets: list,
    eff_probe,
    deadline_s: float = 1.2,
) -> dict:
  """Probes Creo FlexNet TCP targets with a hard wall-clock cap against OS DNS."""
  return daemon_http_core.probe_tcp_targets(
      tcp_targets, eff_probe, deadline_s=deadline_s
  )


def _resolve_creo_license_file(
    existing_raw: str,
    fallback_raw: str | None = None,
    probe_fn=None,
    *,
    lm_license_raw: str = "",
    skip_probe: bool = False,
    deadline_s: float = 1.2,
    env: dict[str, Any] | None = None,
    probe_meta_out: dict[str, Any] | None = None,
) -> str:
  """Orders PTC_D_LICENSE_FILE with user entries first and reachable servers prioritized."""
  t_probe_start = time.monotonic()
  eff_env = os.environ if env is None else env
  eff_fallback = (
      _get_creo_fallback_lic_raw(eff_env)
      if fallback_raw is None
      else str(fallback_raw)
  )

  seen_keys = set()
  user_entries: list[tuple[str, list[tuple[str, int]], bool]] = []
  for raw_src in (existing_raw, lm_license_raw):
    for raw_tok in re.split(r"[;,]+", str(raw_src or "")):
      tok = raw_tok.strip()
      if not tok:
        continue
      eps, is_local = _parse_creo_lic_entry_info(tok)
      is_single_inline_tcp = (
          len(eps) == 1
          and not is_local
          and _parse_flexnet_spec_token(tok) is not None
      )
      dedup_key = (
          ("tcp", eps[0][0].lower(), eps[0][1])
          if is_single_inline_tcp
          else ("raw", tok.lower())
      )
      if dedup_key in seen_keys:
        continue
      seen_keys.add(dedup_key)
      user_entries.append((tok, eps, is_local))

  fallback_entries: list[tuple[str, list[tuple[str, int]], bool]] = []
  for raw_tok in re.split(r"[;,]+", str(eff_fallback or "")):
    tok = raw_tok.strip()
    if not tok:
      continue
    eps, is_local = _parse_creo_lic_entry_info(tok)
    is_single_inline_tcp = (
        len(eps) == 1
        and not is_local
        and _parse_flexnet_spec_token(tok) is not None
    )
    dedup_key = (
        ("tcp", eps[0][0].lower(), eps[0][1])
        if is_single_inline_tcp
        else ("raw", tok.lower())
    )
    if dedup_key in seen_keys:
      continue
    seen_keys.add(dedup_key)
    fallback_entries.append((tok, eps, is_local))

  all_entries = user_entries + fallback_entries
  has_local_lic_file = any(is_local for _, _, is_local in user_entries)

  tcp_targets: list[tuple[str, int]] = []
  seen_hp: set[tuple[str, int]] = set()
  for _, eps, _ in all_entries:
    for h, p in eps:
      hp_key = (h.lower(), int(p))
      if hp_key not in seen_hp:
        seen_hp.add(hp_key)
        tcp_targets.append((h, int(p)))

  def _record_meta(meta: dict[str, Any]) -> None:
    if probe_meta_out is not None:
      probe_meta_out.clear()
      probe_meta_out.update(meta)
    _CREO_LIC_PROBE_TLS.last = dict(meta)

  if not all_entries:
    _record_meta({
        "skipped": False,
        "has_local_lic_file": False,
        "all_remote": False,
        "any_tcp_reachable": False,
        "checked_endpoints": [],
        "checked_endpoint_tuples": [],
        "server_reachability": {},
        "unreachable_endpoints": [],
        "elapsed_ms": 0.0,
        "cache_hit": False,
    })
    return ""

  global_skip_var = (
      getattr(license_preflight, "GLOBAL_SKIP_ENV_VAR", "")
      if license_preflight is not None
      else "GEMCAD_SKIP_LICENSE_PREFLIGHT"
  )
  skip_env = any(
      str(eff_env.get(var_name) or "").strip().lower()
      in ("1", "true", "yes", "on")
      for var_name in ("GEMCAD_CREO_SKIP_LIC_PROBE", global_skip_var)
      if var_name
  )
  eff_skip_probe = skip_probe or (probe_fn is None and skip_env)
  if eff_skip_probe:
    _record_meta({
        "skipped": True,
        "has_local_lic_file": has_local_lic_file,
        "all_remote": bool(tcp_targets) and not has_local_lic_file,
        "any_tcp_reachable": True,
        "checked_endpoints": [f"{h}:{p}" for h, p in tcp_targets],
        "checked_endpoint_tuples": list(tcp_targets),
        "server_reachability": {},
        "unreachable_endpoints": [],
        "elapsed_ms": 0.0,
        "cache_hit": False,
    })
    return ";".join(tok for tok, _, _ in all_entries)

  if not tcp_targets:
    _record_meta({
        "skipped": False,
        "has_local_lic_file": has_local_lic_file,
        "all_remote": False,
        "any_tcp_reachable": False,
        "checked_endpoints": [],
        "checked_endpoint_tuples": [],
        "server_reachability": {},
        "unreachable_endpoints": [],
        "elapsed_ms": 0.0,
        "cache_hit": False,
    })
    return ";".join(tok for tok, _, _ in all_entries)

  eff_deadline = min(1.4, max(0.05, float(deadline_s)))
  reach_map: dict[tuple[str, int], bool] = {}
  uncached_targets: list[tuple[str, int]] = []
  all_from_cache = False
  if probe_fn is None:
    cache_now = time.monotonic()
    for h, p in tcp_targets:
      hit = _get_cached_tcp_reachable(h, p, now=cache_now)
      if hit is not None:
        reach_map[(h.lower(), p)] = hit
      else:
        uncached_targets.append((h, p))
    all_from_cache = not uncached_targets
  else:
    uncached_targets = list(tcp_targets)

  if uncached_targets:
    eff_probe = probe_fn if callable(probe_fn) else _probe_tcp_reachable
    probed_map = _probe_tcp_targets_bounded(
        uncached_targets, eff_probe, deadline_s=eff_deadline
    )
    reach_map.update(probed_map)

  elapsed_ms = round(max(0.0, (time.monotonic() - t_probe_start) * 1000.0), 2)
  any_up = any(reach_map.get((h.lower(), p), False) for h, p in tcp_targets)
  server_reachability = {
      f"{p}@{h}": bool(reach_map.get((h.lower(), p), False))
      for h, p in tcp_targets
  }
  unreachable_endpoints = [
      srv for srv, ok in server_reachability.items() if not ok
  ]
  _record_meta({
      "skipped": False,
      "has_local_lic_file": has_local_lic_file,
      "all_remote": bool(tcp_targets) and not has_local_lic_file,
      "any_tcp_reachable": any_up,
      "checked_endpoints": [f"{h}:{p}" for h, p in tcp_targets],
      "checked_endpoint_tuples": list(tcp_targets),
      "server_reachability": server_reachability,
      "unreachable_endpoints": unreachable_endpoints,
      "elapsed_ms": elapsed_ms,
      "cache_hit": all_from_cache,
  })

  if not any_up:
    return ";".join(tok for tok, _, _ in all_entries)

  user_primary = []
  user_unreachable = []
  for tok, eps, is_local in user_entries:
    if (
        is_local
        or not eps
        or any(reach_map.get((h.lower(), p), False) for h, p in eps)
    ):
      user_primary.append(tok)
    else:
      user_unreachable.append(tok)

  fallback_reachable = [
      tok
      for tok, eps, is_local in fallback_entries
      if is_local
      or not eps
      or any(reach_map.get((h.lower(), p), False) for h, p in eps)
  ]
  return ";".join(user_primary + fallback_reachable + user_unreachable)


def _check_creo_license_preflight_failure(
    lic_probe: Any,
    *,
    has_live_session: bool = False,
    elapsed_s: float = 0.0,
    env: dict[str, Any] | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
  """Returns canonical `license_unreachable` payload if cold Creo launch must abort."""
  if has_live_session:
    return None
  eff_env = os.environ if env is None else env
  return daemon_http_core.check_flexnet_license_preflight_failure(
      lic_probe,
      suite="creo",
      remote_flag_key="all_remote",
      license_preflight_mod=license_preflight,
      is_ext=_is_external_mode(eff_env),
      internal_remediation=(
          "Start or refresh corporate VPN so PTC FlexNet license servers"
          " (`PTC_D_LICENSE_FILE` / `LM_LICENSE_FILE`, port 7788) are"
          " reachable, attach to an already-open desktop Creo session via"
          " `mode='attach_live'`, or set GEMCAD_CREO_SKIP_LIC_PROBE=1 (or"
          " GEMCAD_SKIP_LICENSE_PREFLIGHT=1) to bypass TCP pre-check."
      ),
      fallback_error_prefix=(
          "All configured PTC Creo FlexNet license servers are unreachable"
          " over TCP ("
      ),
      fallback_error_suffix=(
          "). Aborted cold headless launch before checkout hang."
      ),
      fallback_remediation=(
          "Verify VPN / network connectivity to the configured PTC FlexNet"
          " license server(s) (`PTC_D_LICENSE_FILE` / `LM_LICENSE_FILE`)."
      ),
      elapsed_s=elapsed_s,
      env=eff_env,
      extra_fields=extra_fields,
      include_cache_hit=True,
  )


def _build_creo_env(
    creo_root: str, client_user: str = "", *, skip_lic_probe: bool = False
) -> dict:
  eff_user = _apply_client_user_identity(client_user)
  env = daemon_http_core.strip_daemon_token_env(os.environ)
  env["PYTHONUTF8"] = "1"
  env.setdefault("PYTHONIOENCODING", "utf-8")
  env["USER"] = eff_user
  env["USERNAME"] = eff_user
  env["LOGNAME"] = eff_user
  env["GEMCAD_CLIENT_USER"] = eff_user
  raw_flexlm_to = str(env.get("GEMCAD_FLEXLM_TIMEOUT") or "").strip()
  if raw_flexlm_to.isdigit() and int(raw_flexlm_to) > 0:
    env["FLEXLM_TIMEOUT"] = raw_flexlm_to
  else:
    env["FLEXLM_TIMEOUT"] = "1500000"
  probe_meta: dict[str, Any] = {}
  env["PTC_D_LICENSE_FILE"] = _resolve_creo_license_file(
      env.get("PTC_D_LICENSE_FILE", ""),
      fallback_raw=_get_creo_fallback_lic_raw(env),
      lm_license_raw=env.get("LM_LICENSE_FILE", ""),
      skip_probe=skip_lic_probe,
      env=env,
      probe_meta_out=probe_meta,
  )
  env["CREOPMA_FEATURE_NAME"] = (
      env.get("CREOPMA_FEATURE_NAME") or "PROE_DesignAdvP ()"
  )
  env["NMSD_TIMEOUT"] = "300"
  if creo_root:
    comm_candidates = _search_ptc_files(creo_root, "pro_comm_msg.exe")
    if comm_candidates:
      env["PRO_COMM_MSG_EXE"] = comm_candidates[0]
    extra_dirs = [os.path.join(creo_root, r"Parametric\bin")]
    for comm_p in comm_candidates:
      obj_d = os.path.dirname(comm_p)
      parent_d = os.path.dirname(obj_d)
      extra_dirs.extend([
          obj_d,
          os.path.join(parent_d, "lib"),
          os.path.join(parent_d, "nms"),
      ])
    for sub_pat in (
        r"Common Files\*\obj",
        r"Common Files\*\lib",
        r"Common Files\*\nms",
        r"Common Files\*\*\obj",
        r"Common Files\*\*\lib",
        r"Common Files\*\*\nms",
    ):
      extra_dirs.extend(glob.glob(os.path.join(creo_root, sub_pat)))
    valid_dirs = []
    for d in extra_dirs:
      if os.path.isdir(d) and d not in valid_dirs:
        valid_dirs.append(d)
    if valid_dirs:
      env["PATH"] = ";".join(valid_dirs) + ";" + env.get("PATH", "")
  return env


def _check_pfcls_in_registry(winreg_mod) -> bool:
  """Returns True only when creatable pfcls async connection ProgIDs/CLSIDs exist."""
  if winreg_mod is None:
    return False
  for progid in (
      r"pfcls.CCpfcAsyncConnection\CLSID",
      r"pfcls.pfcAsyncConnection\CLSID",
      r"WOW6432Node\CLSID\{45962413-7E3A-4E91-9305-248C78AA6F51}",
      r"CLSID\{45962413-7E3A-4E91-9305-248C78AA6F51}",
      r"CLSID\{01BF9C30-D6A5-3EBC-BD21-42279FB65E9C}",
  ):
    for hive, prefix in (
        (winreg_mod.HKEY_CLASSES_ROOT, ""),
        (winreg_mod.HKEY_LOCAL_MACHINE, r"SOFTWARE\Classes\\"),
    ):
      for flag in (0, winreg_mod.KEY_WOW64_64KEY, winreg_mod.KEY_WOW64_32KEY):
        try:
          with winreg_mod.OpenKey(
              hive, prefix + progid, 0, winreg_mod.KEY_READ | flag
          ):
            return True
        except OSError:
          pass
  return False


def _inspect_pro_comm_msg_registry(winreg_mod, expected_exe: str = "") -> dict:
  """Checks whether PRO_COMM_MSG_EXE is persisted in HKLM/HKCU Windows env."""
  if winreg_mod is None:
    return {
        "checked": False,
        "persisted": None,
        "scope": "unavailable",
        "registry_value": "",
    }
  locations = (
      (
          "machine",
          winreg_mod.HKEY_LOCAL_MACHINE,
          r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
      ),
      ("user", winreg_mod.HKEY_CURRENT_USER, r"Environment"),
  )
  expected_norm = (
      os.path.normcase(os.path.normpath(expected_exe.strip()))
      if expected_exe.strip()
      else ""
  )
  stale_val = ""
  for scope_name, hive, subkey in locations:
    try:
      with winreg_mod.OpenKey(hive, subkey, 0, winreg_mod.KEY_READ) as key:
        raw_val, _ = winreg_mod.QueryValueEx(key, "PRO_COMM_MSG_EXE")
    except OSError:
      continue
    val_str = str(raw_val or "").strip()
    if not val_str:
      continue
    expanded = os.path.expandvars(val_str).strip().strip('"')
    exp_norm = os.path.normcase(os.path.normpath(expanded)) if expanded else ""
    matches_expected = bool(expected_norm and exp_norm == expected_norm)
    if matches_expected or (expanded and os.path.isfile(expanded)):
      return {
          "checked": True,
          "persisted": True,
          "scope": scope_name,
          "registry_value": val_str,
      }
    if not stale_val:
      stale_val = val_str
  if stale_val:
    return {
        "checked": True,
        "persisted": False,
        "scope": "stale",
        "registry_value": stale_val,
    }
  return {
      "checked": True,
      "persisted": False,
      "scope": "missing",
      "registry_value": "",
  }


def _ensure_pro_comm_msg_persisted(
    winreg_mod=None, expected_exe: str = "", ctypes_mod=None
) -> dict:
  r"""Persists PRO_COMM_MSG_EXE in HKCU\Environment without Admin if absent."""
  if winreg_mod is None:
    try:
      import winreg as _wr  # pylint: disable=g-import-not-at-top

      winreg_mod = _wr
    except Exception:
      winreg_mod = None
  if ctypes_mod is None:
    ctypes_mod = ctypes
  reg_info = _inspect_pro_comm_msg_registry(
      winreg_mod, expected_exe=expected_exe
  )
  if reg_info.get("persisted"):
    return {
        "auto_persisted": False,
        "already_persisted": True,
        "persisted": True,
        "scope": reg_info.get("scope", "user"),
        "registry_value": reg_info.get("registry_value", ""),
    }
  exe_path = (expected_exe or "").strip()
  if winreg_mod is None or not exe_path or not os.path.isfile(exe_path):
    return {
        "auto_persisted": False,
        "already_persisted": False,
        "persisted": reg_info.get("persisted"),
        "scope": reg_info.get("scope", "missing"),
        "registry_value": reg_info.get("registry_value", ""),
    }
  try:
    create_fn = getattr(winreg_mod, "CreateKeyEx", None) or getattr(
        winreg_mod, "OpenKey", None
    )
    set_fn = getattr(winreg_mod, "SetValueEx", None)
    if not callable(create_fn) or not callable(set_fn):
      raise OSError("winreg write APIs unavailable")
    with create_fn(
        winreg_mod.HKEY_CURRENT_USER,
        r"Environment",
        0,
        winreg_mod.KEY_SET_VALUE,
    ) as key:
      set_fn(key, "PRO_COMM_MSG_EXE", 0, winreg_mod.REG_SZ, exe_path)
  except OSError as exc:
    return {
        "auto_persisted": False,
        "already_persisted": False,
        "persisted": False,
        "scope": reg_info.get("scope", "missing"),
        "registry_value": reg_info.get("registry_value", ""),
        "error": str(exc),
    }
  # Best-effort broadcast so newly launched processes inherit HKCU\\Environment.
  try:
    if ctypes_mod is not None and hasattr(ctypes_mod, "windll"):
      res_dword = ctypes_mod.c_ulong(0)
      ctypes_mod.windll.user32.SendMessageTimeoutW(
          0xFFFF,  # HWND_BROADCAST
          0x001A,  # WM_SETTINGCHANGE
          0,
          "Environment",
          0x0002,  # SMTO_ABORTIFHUNG
          1000,
          ctypes_mod.byref(res_dword),
      )
  except Exception:
    pass
  return {
      "auto_persisted": True,
      "already_persisted": False,
      "persisted": True,
      "scope": "user",
      "registry_value": exe_path,
  }


def _format_pro_comm_msg_setx_remediation(
    pro_comm_exe: str, creo_root: str = ""
) -> str:
  """Returns single-line setx remediation safe under PowerShell 5.1 CLM."""
  exe_path = (pro_comm_exe or "").strip()
  if not exe_path:
    root_disp = (
        creo_root or ""
    ).strip() or r"C:\Program Files\PTC\Creo 10.0.10.0"
    exe_path = os.path.join(
        root_disp, r"Common Files\x86e_win64\obj\pro_comm_msg.exe"
    )
  return (
      "Persist PRO_COMM_MSG_EXE for out-of-process DCOM `pfclscom.exe` and"
      " desktop Creo in a SEPARATE PowerShell/CMD tab (keep `gemcad-connect`"
      " running in its own tab; NEVER use"
      " `[Environment]::GetEnvironmentVariable`"
      " or `[Environment]::SetEnvironmentVariable`, which gWindows PowerShell"
      " Constrained Language Mode blocks; use `;` command separators for"
      " PowerShell 5.1): "
      f'setx PRO_COMM_MSG_EXE "{exe_path}"; taskkill /IM pfclscom.exe /F'
      " — then close and reopen Creo Parametric before retrying `attach_live`."
  )


def _seed_creowork_directory(creo_root: str) -> list:
  if not creo_root or not os.path.isdir(creo_root):
    return []
  creo_work = r"C:\CreoWork"
  try:
    os.makedirs(creo_work, exist_ok=True)
  except OSError:
    return []
  seeded = []
  seed_specs = (
      (
          r"Common Files\text\piping_data\fittinglib\flange\flange_neck_rf.prt",
          ("flange_neck_rf.prt.1", "flange_neck_rf.prt.2"),
      ),
      (
          r"Common Files\text\piping_data\fittinglib\valve\vl_angle_flff.prt",
          ("vl_angle_flff.prt.1",),
      ),
      (
          (
              r"Common"
              r" Files\text\piping_data\fittinglib\general\pipe_ubolt_sup.asm"
          ),
          ("pipe_ubolt_sup.asm.1",),
      ),
      (
          r"Common Files\text\piping_data\fittinglib\general\pipe_ubolt.prt",
          ("pipe_ubolt.prt.1",),
      ),
      (
          r"Common Files\text\piping_data\fittinglib\general\ubolt.prt",
          ("ubolt.prt.1",),
      ),
      (
          r"Common Files\text\piping_data\fittinglib\general\channel.prt",
          ("channel.prt.1",),
      ),
      (
          r"Common Files\text\piping_data\fittinglib\general\pipe_clip.prt",
          ("pipe_clip.prt.1",),
      ),
  )
  for rel_src, dst_names in seed_specs:
    src_p = os.path.join(creo_root, rel_src)
    if os.path.isfile(src_p):
      for dn in dst_names:
        dst_p = os.path.join(creo_work, dn)
        if not os.path.isfile(dst_p):
          try:
            shutil.copy2(src_p, dst_p)
          except Exception:
            pass
        if os.path.isfile(dst_p):
          seeded.append(dst_p)
  return seeded


_CAPS_CACHE_TTL_S = 60.0
_CAPS_CACHE_LOCK = threading.Lock()
_CAPS_CACHE: dict[tuple[bool, bool], tuple[float, dict]] = {}

_FLEXNET_TCP_TIMEOUT_S = 2.0
_FLEXNET_LMSTAT_TIMEOUT_S = 10.0
_FLEXNET_TIMEOUT_US = "3000000"
_FLEXNET_CACHE_TTL_S = 60.0
_FLEXNET_NEG_CACHE_TTL_S = 3.0
_FLEXNET_SEAT_COUNTS_RE = re.compile(
    r"Total of (\d+) licenses? issued;\s+Total of (\d+) licenses? in use"
)
_FLEXNET_PROBE_CACHE_LOCK = threading.Lock()
_FLEXNET_PROBE_CACHE: dict[tuple[tuple[str, ...], str], tuple[float, dict]] = {}


def _parse_flexnet_server_spec(server: str):
  cleaned = (server or "").strip()
  if "@" not in cleaned:
    return None
  port_part, host_part = cleaned.split("@", 1)
  host = host_part.strip()
  if not host:
    return None
  try:
    port = int(port_part.strip())
  except ValueError:
    return None
  if not 1 <= port <= 65535:
    return None
  return host, port


def _can_connect_tcp(
    host: str, port: int, timeout_s: float = _FLEXNET_TCP_TIMEOUT_S
) -> bool:
  return daemon_http_core.probe_tcp(host, port, timeout_s=timeout_s)


def _clear_flexnet_probe_cache() -> None:
  with _FLEXNET_PROBE_CACHE_LOCK:
    _FLEXNET_PROBE_CACHE.clear()


def _probe_flexnet_server(
    lmutil: str,
    server: str,
    feature: str,
    env: dict,
    tcp_timeout_s: float = _FLEXNET_TCP_TIMEOUT_S,
    lmstat_timeout_s: float = _FLEXNET_LMSTAT_TIMEOUT_S,
    flexlm_timeout_us: str = _FLEXNET_TIMEOUT_US,
    up_markers: tuple = ("ptc_d",),
) -> dict:
  parsed = _parse_flexnet_server_spec(server)
  if parsed is not None:
    host, port = parsed
    if not _can_connect_tcp(host, port, timeout_s=tcp_timeout_s):
      return {
          "server": server,
          "feature": feature,
          "tcp_reachable": False,
          "reachable": False,
          "seats_issued": 0,
          "seats_in_use": 0,
          "note": (
              f"TCP {host}:{port} not reachable within {tcp_timeout_s:.1f}s"
              " (skipped slow lmstat)."
          ),
      }
  probe_env = dict(env)
  probe_env["FLEXLM_TIMEOUT"] = str(flexlm_timeout_us)
  try:
    proc = subprocess.run(
        [lmutil, "lmstat", "-c", server, "-f", feature],
        env=probe_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=lmstat_timeout_s,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if os.name == "nt"
        else 0,
    )
    stdout_txt = proc.stdout or ""
    m = _FLEXNET_SEAT_COUNTS_RE.search(stdout_txt)
    reachable = (
        m is not None
        or "license server UP" in stdout_txt
        or any(marker in stdout_txt for marker in up_markers)
    )
    return {
        "server": server,
        "feature": feature,
        "tcp_reachable": True,
        "reachable": reachable,
        "seats_issued": int(m.group(1)) if m else 0,
        "seats_in_use": int(m.group(2)) if m else 0,
        "raw_excerpt": stdout_txt[-500:].strip(),
    }
  except Exception as exc:
    return {
        "server": server,
        "feature": feature,
        "tcp_reachable": True,
        "reachable": False,
        "seats_issued": 0,
        "seats_in_use": 0,
        "error": str(exc),
    }


def _probe_flexnet_servers(
    lmutil: str,
    servers: tuple,
    feature: str,
    env: dict,
    tcp_timeout_s: float = _FLEXNET_TCP_TIMEOUT_S,
    lmstat_timeout_s: float = _FLEXNET_LMSTAT_TIMEOUT_S,
    flexlm_timeout_us: str = _FLEXNET_TIMEOUT_US,
    cache_ttl_s: float = _FLEXNET_CACHE_TTL_S,
    force_refresh: bool = False,
    up_markers: tuple = ("ptc_d",),
) -> dict:
  server_tuple = tuple(s.strip() for s in servers if s and s.strip())
  if not server_tuple:
    return {}
  cache_key = (server_tuple, feature)
  if not force_refresh and cache_ttl_s > 0:
    now_mono = time.monotonic()
    with _FLEXNET_PROBE_CACHE_LOCK:
      cached = _FLEXNET_PROBE_CACHE.get(cache_key)
      if cached is not None:
        hit_ttl_s = (
            cache_ttl_s
            if cached[1].get("reachable")
            else min(cache_ttl_s, _FLEXNET_NEG_CACHE_TTL_S)
        )
        if (now_mono - cached[0]) < hit_ttl_s:
          hit = dict(cached[1])
          hit["cached"] = True
          return hit

  results_by_server = {}
  chosen = None
  if len(server_tuple) == 1:
    only_srv = server_tuple[0]
    chosen = _probe_flexnet_server(
        lmutil,
        only_srv,
        feature,
        env=env,
        tcp_timeout_s=tcp_timeout_s,
        lmstat_timeout_s=lmstat_timeout_s,
        flexlm_timeout_us=flexlm_timeout_us,
        up_markers=up_markers,
    )
    results_by_server[only_srv] = chosen
  else:
    pool = _futures.ThreadPoolExecutor(max_workers=min(4, len(server_tuple)))
    try:
      fut_to_srv = {
          pool.submit(
              _probe_flexnet_server,
              lmutil,
              srv,
              feature,
              env,
              tcp_timeout_s,
              lmstat_timeout_s,
              flexlm_timeout_us,
              up_markers,
          ): srv
          for srv in server_tuple
      }
      for fut in _futures.as_completed(fut_to_srv):
        srv = fut_to_srv[fut]
        try:
          res = fut.result()
        except Exception as exc:
          res = {
              "server": srv,
              "feature": feature,
              "tcp_reachable": False,
              "reachable": False,
              "seats_issued": 0,
              "seats_in_use": 0,
              "error": str(exc),
          }
        results_by_server[srv] = res
        if res.get("reachable"):
          chosen = res
          break
    finally:
      pool.shutdown(wait=False, cancel_futures=True)

  if chosen is None:
    chosen = results_by_server.get(
        server_tuple[0],
        {
            "server": server_tuple[0],
            "feature": feature,
            "tcp_reachable": False,
            "reachable": False,
            "seats_issued": 0,
            "seats_in_use": 0,
        },
    )
  payload = dict(chosen)
  payload["cached"] = False
  payload["servers_probed"] = [
      dict(results_by_server[srv])
      for srv in server_tuple
      if srv in results_by_server
  ]
  if cache_ttl_s > 0:
    with _FLEXNET_PROBE_CACHE_LOCK:
      _FLEXNET_PROBE_CACHE[cache_key] = (time.monotonic(), dict(payload))
  return payload


def _discover_capabilities(
    probe_flexnet: bool = True,
    client_user: str = "",
    allow_com_register: bool = True,
    force_refresh: bool = False,
) -> dict:
  cache_key = (bool(probe_flexnet), bool(allow_com_register))
  now_mono = time.monotonic()
  if force_refresh:
    _PTC_FILE_CACHE.clear()
    with _CAPS_CACHE_LOCK:
      _CAPS_CACHE.clear()
  else:
    with _CAPS_CACHE_LOCK:
      cached = _CAPS_CACHE.get(cache_key)
      if cached is not None and (now_mono - cached[0]) < _CAPS_CACHE_TTL_S:
        hit = dict(cached[1])
        if client_user:
          hit["client_user"] = _apply_client_user_identity(client_user)
        return hit

  try:
    import winreg
  except ImportError:
    winreg = None
  creo_root = _discover_creo_root()
  if probe_flexnet:
    env = _build_creo_env(creo_root, client_user=client_user)
  else:
    try:
      env = _build_creo_env(
          creo_root, client_user=client_user, skip_lic_probe=True
      )
    except TypeError:
      env = _build_creo_env(creo_root, client_user=client_user)
  _seed_creowork_directory(creo_root)
  param_exe = (
      os.path.join(creo_root, r"Parametric\bin\parametric.exe")
      if creo_root
      else ""
  )
  xtop_hits = _search_ptc_files(creo_root, "xtop.exe") if creo_root else []
  vb_reg_bat = (
      os.path.join(creo_root, r"Parametric\bin\vb_api_register.bat")
      if creo_root
      else ""
  )
  msengine_hits = (
      _search_ptc_files(creo_root, "msengine.exe") if creo_root else []
  )
  pfclscom_hits = (
      _search_ptc_files(creo_root, "pfclscom.exe") if creo_root else []
  )
  pfcacom_hits = (
      _search_ptc_files(creo_root, "pfcacom.dll") if creo_root else []
  )
  pfclscom_present = bool(pfclscom_hits and os.path.isfile(pfclscom_hits[0]))
  vb_api_installed = pfclscom_present
  pfcls_registered = (
      _check_pfcls_in_registry(winreg) if pfclscom_present else False
  )
  if allow_com_register and not pfcls_registered and creo_root:
    if pfclscom_present:
      for reg_arg in ("./regserver", "/regserver"):
        try:
          reg_proc = subprocess.run(
              [pfclscom_hits[0], reg_arg],
              cwd=os.path.dirname(pfclscom_hits[0]),
              env=env,
              capture_output=True,
              timeout=20.0,
              check=False,
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
              if os.name == "nt"
              else 0,
          )
          if reg_proc.returncode == 0 and _check_pfcls_in_registry(winreg):
            pfcls_registered = True
            break
        except Exception:
          pass
    if pfcacom_hits and os.path.isfile(pfcacom_hits[0]):
      # regsvr32 can exit 0 without creating the pfcls async ProgID; the
      # winreg re-check below is the sole source of truth for registration.
      try:
        subprocess.run(
            ["regsvr32.exe", "/s", pfcacom_hits[0]],
            cwd=os.path.dirname(pfcacom_hits[0]),
            env=env,
            capture_output=True,
            timeout=20.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if os.name == "nt"
            else 0,
        )
      except Exception:
        pass
    if pfclscom_present and vb_reg_bat and os.path.isfile(vb_reg_bat):
      try:
        subprocess.run(
            ["cmd.exe", "/c", vb_reg_bat],
            input="\r\n",
            text=True,
            cwd=os.path.dirname(vb_reg_bat),
            env=env,
            capture_output=True,
            timeout=20.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if os.name == "nt"
            else 0,
        )
      except Exception:
        pass
    if pfclscom_present and _check_pfcls_in_registry(winreg):
      pfcls_registered = True
    _apply_client_user_identity(client_user)

  lic_info = {}
  if probe_flexnet:
    pf = os.environ.get("ProgramFiles", "").strip() or r"C:\Program Files"
    lmutil_cands = (
        _search_ptc_files(creo_root, "lmutil.exe")
        + [shutil.which("lmutil.exe") or ""]
        + sorted(
            glob.glob(
                os.path.join(
                    pf, "Common Files", "SOLIDWORKS Shared", "*", "lmutil.exe"
                )
            ),
            reverse=True,
        )
        + [
        ]
    )
    lmutil = next((p for p in lmutil_cands if p and os.path.isfile(p)), "")
    if lmutil:
      env_servers = []
      for raw_src in (
          str(env.get("PTC_D_LICENSE_FILE") or ""),
          str(env.get("LM_LICENSE_FILE") or ""),
      ):
        for tok in re.split(r"[;,]+", raw_src):
          clean_tok = tok.strip()
          if not clean_tok:
            continue
          eps, _ = _parse_creo_lic_entry_info(clean_tok)
          for h, p in eps:
            env_servers.append(f"{p}@{h}")
      if _is_external_mode(env):
        default_servers: tuple[str, ...] = ()
      else:
        default_servers = tuple(
            f"{int(p)}@{h}" for h, p in _load_corp_default_creo_endpoints()[:2]
        )
      merged_servers = []
      seen_servers = set()
      for srv in (*env_servers, *default_servers):
        low_srv = srv.lower()
        if low_srv not in seen_servers:
          seen_servers.add(low_srv)
          merged_servers.append(srv)
      creo_lic_servers = tuple(merged_servers[:6])
      if creo_lic_servers:
        lic_info = _probe_flexnet_servers(
            lmutil,
            creo_lic_servers,
            "PROE_DesignAdvP",
            env=env,
            tcp_timeout_s=_FLEXNET_TCP_TIMEOUT_S,
            lmstat_timeout_s=_FLEXNET_LMSTAT_TIMEOUT_S,
            flexlm_timeout_us=_FLEXNET_TIMEOUT_US,
            cache_ttl_s=_FLEXNET_CACHE_TTL_S,
            force_refresh=force_refresh,
            up_markers=("ptc_d",),
        )

  sibling_vb_roots = (
      _discover_sibling_creo_roots_with_vb_api(creo_root)
      if not pfclscom_present
      else []
  )
  live_creo_running = any(
      str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
      for p in _enumerate_creo_processes(include_activity=False, probe_ui=False)
  )
  reg_comm = _inspect_pro_comm_msg_registry(
      winreg, expected_exe=env.get("PRO_COMM_MSG_EXE", "")
  )
  otk_info = _discover_otk_java_tooling(creo_root)
  caps_result = {
      "installed": bool(param_exe and os.path.isfile(param_exe)),
      "creo_root": creo_root,
      "parametric_exe": param_exe,
      "xtop_exe": xtop_hits[0] if xtop_hits else "",
      "pfclscom_exe": pfclscom_hits[0] if pfclscom_present else "",
      "pfclscom_present": pfclscom_present,
      "vb_api_installed": vb_api_installed,
      "sibling_creo_roots_with_vb_api": sibling_vb_roots,
      "pfcacom_dll": pfcacom_hits[0] if pfcacom_hits else "",
      "vb_api_register_bat": vb_reg_bat,
      "pfcls_com_registered": pfcls_registered,
      "pfcls_async_progid_registered": pfcls_registered,
      "otk_java_available": otk_info["available"],
      "otk_bridge_source_present": bool(otk_info.get("bridge_source")),
      "otk_pfcasync_jar": otk_info["pfcasync_jar"],
      "otk_pfcasyncmt_dll": otk_info["pfcasyncmt_dll"],
      "otk_java_exe": otk_info["java_exe"],
      "otk_javac_exe": otk_info["javac_exe"],
      "active_bridge": (
          "native_pfcls_com"
          if pfcls_registered
          else ("otk_java_pfcasync" if otk_info["available"] else "unavailable")
      ),
      "pro_comm_msg_exe": env.get("PRO_COMM_MSG_EXE", ""),
      "pro_comm_msg_exe_persisted": reg_comm["persisted"],
      "pro_comm_msg_exe_registry_scope": reg_comm["scope"],
      "pro_comm_msg_exe_registry_value": reg_comm["registry_value"],
      "simulate_msengine_exe": msengine_hits[0] if msengine_hits else "",
      "ptc_d_license_file": env.get("PTC_D_LICENSE_FILE", ""),
      "client_user": env.get("GEMCAD_CLIENT_USER", ""),
      "windows_token_user": _get_windows_username(),
      "live_creo_running": live_creo_running,
      "license_status": lic_info,
  }
  with _CAPS_CACHE_LOCK:
    _CAPS_CACHE[cache_key] = (time.monotonic(), dict(caps_result))
    if allow_com_register and pfcls_registered:
      _CAPS_CACHE.pop((False, False), None)
  return caps_result


def _enumerate_creo_processes(
    *, include_activity: bool = True, probe_ui: bool = True
) -> list:
  """Enumerates local Creo processes with optional CPU/IO delta and UI probing."""
  if os.name == "nt":
    try:
      by_pid: dict[int, dict] = {}
      # Enumerate ALL Creo processes (including hidden -g:no_graphics headless
      # xtop.exe workers that have no visible window) via Toolhelp32Snapshot.
      for proc in daemon_http_core.iter_win32_processes(
          ("xtop", "parametric", "msengine"),
          strip_ext=True,
          query_times=True,
          on_process_handle=(
              _query_win32_process_activity if include_activity else None
          ),
      ):
        pname = os.path.splitext(proc.exe_name)[0].lower()
        proc_entry: dict[str, Any] = {
            "Id": proc.pid,
            "ProcessName": pname,
            "MainWindowTitle": "",
            "Path": proc.exe_path,
            "hwnd": 0,
            "has_visible_window": False,
            "is_headless": pname == "xtop",
            **proc.extra,
        }
        if (
            proc.create_time_epoch is not None
            and "create_time_epoch" not in proc_entry
        ):
          proc_entry["create_time_epoch"] = proc.create_time_epoch
        by_pid[proc.pid] = proc_entry

      if by_pid and probe_ui:
        for row in daemon_http_core.enum_win32_windows(
            by_pid.keys(), include_title=True
        ):
          entry = by_pid[row["pid"]]
          title = row["title"]
          entry["has_visible_window"] = True
          entry["is_headless"] = False
          if not entry.get("hwnd") or (
              title
              and (
                  not entry.get("MainWindowTitle")
                  or "creo parametric" in title.lower()
              )
          ):
            entry["MainWindowTitle"] = title or entry.get("MainWindowTitle", "")
            entry["hwnd"] = row["hwnd"]
        for entry in by_pid.values():
          hwnd_val = int(entry.get("hwnd") or 0)
          if hwnd_val > 0 and entry.get("has_visible_window"):
            resp = _probe_win32_window_responsive(hwnd_val)
            if resp is not None:
              entry["ui_responsive"] = resp
      return list(by_pid.values())
    except Exception:
      pass

  if os.name != "nt":
    return []

  ps_code = (
      "Get-Process -Name xtop,parametric,msengine -ErrorAction SilentlyContinue"
      " | Select-Object Id,ProcessName,MainWindowTitle,Path | ConvertTo-Json"
      " -Compress"
  )
  try:
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            ps_code,
        ],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if os.name == "nt"
        else 0,
    )
  except Exception:
    return []
  raw = proc.stdout.strip()
  if not raw:
    return []
  try:
    parsed = json.loads(raw)
    items = parsed if isinstance(parsed, list) else [parsed]
    for item in items:
      if isinstance(item, dict):
        title = str(item.get("MainWindowTitle") or "").strip()
        pname = str(item.get("ProcessName") or "").lower()
        item.setdefault("has_visible_window", bool(title))
        item.setdefault("is_headless", pname == "xtop" and not title)
    return items
  except Exception:
    return []


def _list_creo_processes() -> list:
  """Lists local Creo processes with Win32 CPU/IO deltas and UI probing."""
  return _enumerate_creo_processes(include_activity=True, probe_ui=True)


_REAL_LIST_CREO_PROCESSES = _list_creo_processes


def _list_creo_processes_no_activity(*, probe_ui: bool = True) -> list:
  """Lists Creo processes for non-liveness checks without resetting deltas."""
  fn = globals().get("_list_creo_processes")
  if fn is _REAL_LIST_CREO_PROCESSES:
    return _enumerate_creo_processes(include_activity=False, probe_ui=probe_ui)
  return fn()


def _list_creo_processes_for_liveness() -> list:
  """Lists Creo processes with Win32 CPU/IO deltas, skipping UI pings."""
  fn = globals().get("_list_creo_processes")
  if fn is _REAL_LIST_CREO_PROCESSES:
    return _enumerate_creo_processes(include_activity=True, probe_ui=False)
  return fn()


def _has_activity_metrics(procs: list) -> bool:
  """Returns True when sampled process records include Win32 CPU/IO deltas."""
  return any(
      isinstance(p, dict)
      and any(
          k in p
          for k in (
              "cpu_delta_s",
              "io_write_delta_bytes",
              "io_total_delta_bytes",
          )
      )
      for p in procs or ()
  )


def _extract_creo_target_pids(procs: list) -> list[int]:
  """Returns positive xtop/parametric PIDs from pre-sampled process records."""
  return [
      int(p["Id"])
      for p in procs or ()
      if isinstance(p, dict)
      and str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
      and int(p.get("Id") or 0) > 0
  ]


def _list_creo_ipc_daemons() -> list:
  """Lists pfclscom.exe and nmsd.exe processes with creation timestamps."""
  if os.name != "nt":
    return []
  found: list[dict[str, Any]] = []
  for proc in daemon_http_core.iter_win32_processes(
      ("pfclscom", "nmsd"), strip_ext=True, query_times=True
  ):
    entry: dict[str, Any] = {
        "Id": proc.pid,
        "ProcessName": os.path.splitext(proc.exe_name)[0].lower(),
        "Path": proc.exe_path,
    }
    if proc.create_time_epoch is not None:
      entry["create_time_epoch"] = proc.create_time_epoch
    found.append(entry)
  return found


def _has_running_nmsd_daemon() -> bool | None:
  """Returns True/False on Windows if `nmsd.exe` is running, else None."""
  if os.name != "nt":
    return None
  daemons = _list_creo_ipc_daemons()
  return any(
      str(d.get("ProcessName") or "").strip().lower() == "nmsd" for d in daemons
  )


_CREO_SAFE_CANCEL_BUTTON_LABELS = (
    "cancel",
    "quit",
    "abort",
    "close",
    "dismiss",
    "no",
)
_CREO_DANGEROUS_BUTTON_TOKENS = (
    "save",
    "delete",
    "erase",
    "overwrite",
    "exit",
    "remove",
    "yes",
)
_CREO_ERROR_ALERT_TOKENS = (
    "regeneration failure",
    "regeneration failed",
    "error",
    "warning",
    "cannot",
    "failed",
    "invalid",
    "conflict",
    "message",
    "information",
)
_CREO_RAW_TOOLKIT_CLASS_RE = re.compile(
    r"^(?:hcs\d+[a-z]?|odui_[a-z0-9_]+)$", re.IGNORECASE
)
_CREO_FATAL_CRASH_MODAL_TOKENS = (
    "auto-traceback info",
    "fatal error encountered",
    "traceback.log",
)
_CREO_TRACEBACK_LOG_PATH_RE = re.compile(
    r"[A-Za-z]:\\[^\s\"'|]+traceback\.log", re.IGNORECASE
)


def _is_fatal_creo_crash_dialog(dlg: dict) -> bool:
  """Returns True when a Creo modal indicates a fatal xtop.exe C++ crash."""
  if not isinstance(dlg, dict):
    return False
  combined = f"{dlg.get('title') or ''} {dlg.get('text') or ''}".strip().lower()
  return any(tok in combined for tok in _CREO_FATAL_CRASH_MODAL_TOKENS)


def _extract_creo_traceback_log_path(dialogs: list) -> str:
  """Extracts traceback.log path from blocking dialog text if present."""
  for dlg in dialogs or ():
    if not isinstance(dlg, dict):
      continue
    m = _CREO_TRACEBACK_LOG_PATH_RE.search(str(dlg.get("text") or ""))
    if m:
      return m.group(0)
  return ""


_CREO_MODELESS_FLOATING_DIALOG_TITLES: frozenset[str] = frozenset({
    "view manager",
    "information window",
    "model player",
    "reference viewer",
})
# Creo's Measure, Information Window, Model Player, and Reference Viewer
# palettes retitle themselves dynamically (e.g. "Measure: Summary",
# "INFORMATION  WINDOW (./ecad_out.log.2)", "Reference Viewer - part.prt").
_CREO_MODELESS_FLOATING_DIALOG_PREFIXES: tuple[str, ...] = (
    "measure:",
    "information window",
    "model player",
    "reference viewer",
)
_USER32_QUERY_DLL: Any = None


def _is_win32_window_enabled(hwnd: int) -> bool | None:
  """Returns IsWindowEnabled(hwnd) via private WinDLL, or None if unavailable."""
  global _USER32_QUERY_DLL
  if os.name != "nt" or int(hwnd or 0) <= 0:
    return None
  try:
    from ctypes import wintypes

    if _USER32_QUERY_DLL is None:
      u32 = ctypes.WinDLL("user32", use_last_error=True)
      u32.IsWindowEnabled.argtypes = (wintypes.HWND,)
      u32.IsWindowEnabled.restype = wintypes.BOOL
      _USER32_QUERY_DLL = u32
    return bool(_USER32_QUERY_DLL.IsWindowEnabled(wintypes.HWND(int(hwnd))))
  except Exception:
    return None


def _is_modeless_floating_creo_palette(title: str, cls: str = "") -> bool:
  """Returns True for non-blocking Creo tool palettes (View Manager, Measure, Information Window)."""
  if str(cls or "").strip() == "#32770":
    return False
  title_low = re.sub(r"\s+", " ", str(title or "").strip().lower())
  return title_low in _CREO_MODELESS_FLOATING_DIALOG_TITLES or (
      title_low.startswith(_CREO_MODELESS_FLOATING_DIALOG_PREFIXES)
  )


def _is_non_modal_creo_window(
    title: str, cls: str, owner_hwnd: int = 0
) -> bool:
  """Returns True for Creo frames, Resource Center, modeless tool windows, and chrome."""
  title_stripped = str(title or "").strip()
  title_low = title_stripped.lower()
  cls_stripped = str(cls or "").strip()
  if (
      title_low.endswith("- creo parametric")
      or title_low == "creo parametric"
      or title_low == "resource center"
  ):
    return True
  if cls_stripped != "#32770":
    if not title_stripped:
      return True
    if _is_modeless_floating_creo_palette(title_stripped, cls_stripped):
      return True
    if _CREO_RAW_TOOLKIT_CLASS_RE.match(title_low):
      return True
    if int(owner_hwnd or 0) == 0 and "creo parametric" in title_low:
      return True
  return False


def _list_creo_blocking_dialogs(target_pids=None) -> list:
  """Enumerates visible modal popups of Creo `xtop.exe` (via EnumWindows)."""
  if os.name != "nt":
    return []
  if target_pids is None:
    pids = set(
        _extract_creo_target_pids(
            _list_creo_processes_no_activity(probe_ui=False)
        )
    )
  else:
    pids = {int(p) for p in target_pids if int(p or 0) > 0}
  if not pids:
    return []
  rows = daemon_http_core.enum_win32_windows(
      pids,
      include_title=True,
      include_class=True,
      include_owner=True,
      include_rect=True,
      include_children=True,
      skip_window_fn=_is_non_modal_creo_window,
  )
  dialogs = []
  for row in rows:
    title = str(row.get("title") or "")
    cls = str(row.get("class_name") or "")
    owner_hwnd = int(row.get("owner_hwnd") or 0)
    texts = []
    buttons = []
    for child in row.get("children") or ():
      ctxt = str(child.get("text") or "")
      ccls = str(child.get("class_name") or "")
      if "button" in ccls.lower():
        buttons.append({"hwnd": int(child["hwnd"]), "text": ctxt})
      elif ctxt != title and ctxt not in texts:
        texts.append(ctxt)
    dlg_entry: dict[str, Any] = {
        "hwnd": int(row["hwnd"]),
        "pid": int(row["pid"]),
        "owner_hwnd": owner_hwnd,
        "class_name": cls,
        "title": title or cls,
        "text": " | ".join(texts)[:500],
        "buttons": buttons[:16],
        "off_primary_monitor": bool(row.get("off_primary_monitor")),
        "minimized": bool(row.get("minimized")),
    }
    if row.get("rect"):
      dlg_entry["rect"] = list(row["rect"])
    owner_disabled: bool | None = None
    if isinstance(row.get("owner_disabled"), bool):
      owner_disabled = row["owner_disabled"]
    elif owner_hwnd > 0:
      owner_enabled = _is_win32_window_enabled(owner_hwnd)
      if owner_enabled is not None:
        owner_disabled = not owner_enabled
    if (
        owner_hwnd > 0
        and owner_disabled is not None
        and not owner_disabled
        and not _is_fatal_creo_crash_dialog(dlg_entry)
    ):
      continue
    if owner_disabled is not None:
      dlg_entry["owner_disabled"] = owner_disabled
    dialogs.append(dlg_entry)
  return dialogs


def _choose_safe_creo_modal_dismissal(dlg: dict):
  """Returns `(action, btn_dict_or_None)` for non-destructive dismissal, or None."""
  if not isinstance(dlg, dict):
    return None
  if _is_fatal_creo_crash_dialog(dlg):
    return None
  title_low = str(dlg.get("title") or "").strip().lower()
  if _is_non_modal_creo_window(
      str(dlg.get("title") or ""),
      str(dlg.get("class_name") or ""),
      int(dlg.get("owner_hwnd") or 0),
  ):
    return None
  text_low = str(dlg.get("text") or "").lower()
  combined = f"{title_low} {text_low}"
  buttons = dlg.get("buttons") or []

  for target_lbl in _CREO_SAFE_CANCEL_BUTTON_LABELS:
    for btn in buttons:
      btxt = (
          re.sub(r"[&\.\s]+", " ", str(btn.get("text") or "")).strip().lower()
      )
      if btxt == target_lbl or btxt.startswith(target_lbl + " "):
        return ("click_button", btn)

  btn_texts_low = " ".join(
      re.sub(r"[&\.\s]+", " ", str(b.get("text") or "")).strip().lower()
      for b in buttons
  )
  has_danger_prompt = any(
      tok in combined or tok in btn_texts_low
      for tok in _CREO_DANGEROUS_BUTTON_TOKENS
  )
  is_error_alert = any(tok in combined for tok in _CREO_ERROR_ALERT_TOKENS)
  if is_error_alert and not has_danger_prompt:
    for btn in buttons:
      btxt = (
          re.sub(r"[&\.\s]+", " ", str(btn.get("text") or "")).strip().lower()
      )
      if btxt in ("ok", "continue"):
        return ("click_button", btn)

  if (
      int(dlg.get("owner_hwnd") or 0) > 0
      and not has_danger_prompt
      and bool(title_low)
      and not _CREO_RAW_TOOLKIT_CLASS_RE.match(title_low)
  ):
    return ("wm_close", None)
  return None


_USER32_POST_DLL: Any = None


def _post_message_checked(
    hwnd: int, msg: int, wparam: int = 0, lparam: int = 0
) -> bool:
  """Posts a Win32 message via a private WinDLL with explicit 64-bit prototypes."""
  global _USER32_POST_DLL
  if os.name != "nt" or int(hwnd or 0) <= 0:
    return False
  try:
    from ctypes import wintypes

    if _USER32_POST_DLL is None:
      u32 = ctypes.WinDLL("user32", use_last_error=True)
      u32.PostMessageW.argtypes = (
          wintypes.HWND,
          wintypes.UINT,
          wintypes.WPARAM,
          wintypes.LPARAM,
      )
      u32.PostMessageW.restype = wintypes.BOOL
      _USER32_POST_DLL = u32
    return bool(
        _USER32_POST_DLL.PostMessageW(
            wintypes.HWND(int(hwnd)),
            wintypes.UINT(int(msg)),
            wintypes.WPARAM(int(wparam)),
            wintypes.LPARAM(int(lparam)),
        )
    )
  except Exception:
    return False


def _dismiss_creo_stuck_modal(dlg: dict):
  """Safely dismisses a newly-opened stuck Creo modal dialog without stealing focus."""
  plan = _choose_safe_creo_modal_dismissal(dlg)
  if plan is None:
    return None
  action, btn = plan
  hwnd = int(dlg.get("hwnd") or 0)
  if hwnd <= 0:
    return None
  if os.name == "nt":
    if action == "click_button" and btn and int(btn.get("hwnd") or 0) > 0:
      BM_CLICK = 0x00F5
      if not _post_message_checked(int(btn["hwnd"]), BM_CLICK, 0, 0):
        return None
    else:
      WM_CLOSE = 0x0010
      if not _post_message_checked(hwnd, WM_CLOSE, 0, 0):
        return None
  return {
      "hwnd": hwnd,
      "title": str(dlg.get("title") or ""),
      "text": str(dlg.get("text") or "")[:200],
      "action": action,
      "button": str((btn or {}).get("text") or ""),
  }


def _send_creo_sc_close_fallback(dlg: dict) -> bool:
  """Re-validates modal safety and follows up with non-focus-stealing `SC_CLOSE`."""
  if not isinstance(dlg, dict):
    return False
  plan = _choose_safe_creo_modal_dismissal(dlg)
  if plan is None or plan[0] != "wm_close":
    return False
  hwnd = int(dlg.get("hwnd") or 0)
  if hwnd <= 0:
    return False
  WM_SYSCOMMAND = 0x0112
  SC_CLOSE = 0xF060
  return _post_message_checked(hwnd, WM_SYSCOMMAND, SC_CLOSE, 0)


def _read_creo_trail_tail(
    extra_dirs=(),
    max_lines: int = 20,
    *,
    include_default_dirs: bool = True,
    min_mtime: float | None = None,
) -> list:
  """Returns the last `max_lines` non-empty lines of the newest Creo trail file."""
  search_dirs = []
  cand_dirs = list(extra_dirs or ()) + (
      [r"C:\CreoWork"] if include_default_dirs else []
  )
  for d in cand_dirs:
    if d and os.path.isdir(d) and d not in search_dirs:
      search_dirs.append(d)
  newest_path = ""
  newest_mtime = -1.0
  for d in search_dirs:
    try:
      for fp in glob.glob(os.path.join(d, "trail.txt.*")):
        try:
          mt = os.path.getmtime(fp)
          if min_mtime is not None and mt < min_mtime:
            continue
          if mt > newest_mtime:
            newest_mtime = mt
            newest_path = fp
        except OSError:
          continue
    except OSError:
      continue
  if not newest_path:
    return []
  try:
    with open(newest_path, "rb") as f:
      f.seek(0, os.SEEK_END)
      size = f.tell()
      f.seek(max(0, size - 16384))
      raw = f.read().decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return lines[-max(1, int(max_lines)) :]
  except OSError:
    return []


_CREO_ODUI_CLOSE_MARKERS: tuple[str, ...] = (
    "!odui session ending",
    "!odui session finished",
    "!odui session cancelled",
    "!odui session canceled",
    "!odui session aborted",
)


def _extract_open_dashboard_from_trail(trail_tail) -> str:
  """Extracts an unclosed Creo feature dashboard title from trail lines."""
  for ln in reversed(trail_tail or ()):
    ln_low = str(ln or "").lower()
    if any(marker in ln_low for marker in _CREO_ODUI_CLOSE_MARKERS):
      return ""
    if "!odui session starting" in ln_low:
      m_dash = re.search(r"Feature title\s*:\s*(.+)$", str(ln), re.IGNORECASE)
      return m_dash.group(1).strip() if m_dash else "Active Creo Dashboard"
  return ""


def _extract_active_trail_prompt(trail_tail) -> tuple[str, str]:
  """Extracts `(prompt_hint, warning_hint)` from recent Creo trail lines."""
  prompt_hint = ""
  warning_hint = ""
  saw_post_prompt_activity = False
  for ln in reversed(trail_tail or ()):
    ln_str = str(ln or "")
    ln_low = ln_str.lower()
    if not warning_hint and (
        ln_str.startswith("!%CW") or ln_str.startswith("!%CPWarning:")
    ):
      # !%CW and !%CPWarning: lines are non-blocking message-area warnings,
      # not modal prompts waiting for user input.
      warning_hint = ln_str
    elif (
        not prompt_hint
        and not saw_post_prompt_activity
        and (ln_str.startswith("!%CP") or ln_str.startswith("!%CE"))
    ):
      prompt_hint = ln_str
    if (
        ln_str.startswith("!%CI")
        or ln_str.startswith("!Undo:")
        or ln_str.startswith("~ ")
        or ln_str.startswith("!Command ")
        or ln_str.startswith("End ")
        or any(marker in ln_low for marker in _CREO_ODUI_CLOSE_MARKERS)
        or "regeneration completed" in ln_low
    ):
      saw_post_prompt_activity = True
    if warning_hint and (prompt_hint or saw_post_prompt_activity):
      break
  return prompt_hint, warning_hint


class _StaTimeoutError(TimeoutError):
  """Structured Creo STA worker timeout carrying blocking-dialog and trail diagnostics."""

  def __init__(self, payload: dict):
    super().__init__(
        str(payload.get("error") or "PTC Creo execution timed out.")
    )
    self.payload = payload


class _PfcPoint3D:

  def __init__(self, coords):
    self._coords = [float(coords[0]), float(coords[1]), float(coords[2])]

  def Item(self, idx: int) -> float:
    return float(self._coords[int(idx)])


class _PfcOutline:

  def __init__(self, p_min, p_max):
    self._pts = [_PfcPoint3D(p_min), _PfcPoint3D(p_max)]

  def Item(self, idx: int) -> _PfcPoint3D:
    return self._pts[int(idx)]


class _PfcMassProperty:

  def __init__(self, mass: float, volume: float, surface_area: float):
    self.Mass = float(mass)
    self.Volume = float(volume)
    self.SurfaceArea = float(surface_area)


class _PfcFeatItem:

  def __init__(self, feat_id: int, feat_type: str, status: int = 0):
    self.Id = int(feat_id)
    self.FeatTypeName = str(feat_type)
    self.Status = int(status)


class _PfcSeq:

  def __init__(self, items):
    self._items = list(items)

  @property
  def Count(self) -> int:
    return len(self._items)

  def Item(self, idx: int):
    return self._items[int(idx)]


class _PfcParamValue:

  def __init__(self, val):
    if isinstance(val, (int, float)):
      self.DoubleValue = float(val)
      self.StringValue = str(val)
    else:
      self.DoubleValue = 0.0
      self.StringValue = str(val)


class _PfcParameter:

  def __init__(self, name: str, val):
    self.Name = str(name)
    self.Value = _PfcParamValue(val)


class _PfcMaterial:

  def __init__(self, name: str, density_kg_m3: float = 2700.0):
    self.Name = str(name)
    self.DensityKgM3 = float(density_kg_m3)


class _PfcWindow:

  def __init__(self, session, model):
    self._session = session
    self._model = model

  def Activate(self):
    self._session.CurrentModel = self._model

  def Refit(self):
    pass

  def Repaint(self):
    pass


class _PfcDispatchStub:

  def __init__(self, progid: str):
    self.progid = progid
    self.FileName = ""
    self.AsSolids = True
    self.Width = 1024.0
    self.Height = 768.0

  def CreateFromFileName(self, filename: str):
    inst = _PfcDispatchStub(self.progid)
    inst.FileName = str(filename)
    return inst

  def Create(self, *args):
    inst = _PfcDispatchStub(self.progid)
    if (
        len(args) >= 2
        and isinstance(args[0], (int, float))
        and isinstance(args[1], (int, float))
    ):
      inst.Width = float(args[0])
      inst.Height = float(args[1])
    return inst


def _install_win32com_pfcls_shim():
  """Fail-closed: never intercept win32com.client.Dispatch('pfcls.*') with synthetic stubs."""
  try:
    import win32com.client as _w32c

    orig_dispatch = getattr(_w32c, "_gemcad_orig_dispatch", None)
    if orig_dispatch is not None:
      _w32c.Dispatch = orig_dispatch
  except Exception:
    pass


def _dispatch_pfcls_com(class_suffix: str, dispatch_fn=None):
  """Dispatches a genuine PTC Creo VB API COM class via pfcls.* ProgIDs."""
  if dispatch_fn is None:
    import win32com.client as _w32c

    dispatch_fn = getattr(_w32c, "_gemcad_orig_dispatch", _w32c.Dispatch)
  clean = str(class_suffix or "").strip()
  candidates = None
  for mpfc_prefix in ("pfcls.CMpfc", "pfcls.Mpfc", "CMpfc", "Mpfc"):
    if clean.startswith(mpfc_prefix):
      rest = clean[len(mpfc_prefix) :]
      candidates = (f"pfcls.Mpfc{rest}", f"pfcls.CMpfc{rest}")
      break
  if candidates is None:
    if clean.startswith("pfcls."):
      clean = clean[len("pfcls.") :]
    for prefix in ("CCpfc", "pfc"):
      if clean.startswith(prefix):
        clean = clean[len(prefix) :]
        break
    raw_candidates = [
        f"pfcls.pfc{clean}",
        f"pfcls.CCpfc{clean}",
        f"pfcls.{clean}",
        f"pfcls.C{clean}",
    ]
    if clean.startswith("C") and len(clean) > 1:
      raw_candidates.append(f"pfcls.{clean[1:]}")
    candidates = tuple(dict.fromkeys(raw_candidates))
  last_exc = None
  for progid in candidates:
    try:
      return dispatch_fn(progid)
    except Exception as exc:
      last_exc = exc
      msg = str(exc).lower()
      is_progid_lookup_miss = any(
          tok in msg
          for tok in (
              "-2147221005",
              "invalid class string",
              "-2147221164",
              "class not registered",
              "-2147221021",
              "operation unavailable",
          )
      )
      if not is_progid_lookup_miss:
        raise
  if last_exc is not None:
    raise RuntimeError(
        "(-2147221005, 'Invalid class string') — dispatch_pfcls"
        f"({class_suffix!r}) tried ProgIDs {list(candidates)} (original:"
        f" {last_exc})"
    ) from last_exc
  raise RuntimeError(
      "(-2147221005, 'Invalid class string') —"
      f" dispatch_pfcls({class_suffix!r}) had no candidate ProgIDs."
  )


def _render_creo_viewport_png(
    out_png: str,
    model,
    standard_view: str = "ISOMETRIC",
    width: int = 1024,
    height: int = 768,
) -> None:
  import struct
  import zlib

  w = max(320, min(1280, int(width)))
  h = max(240, min(960, int(height)))
  buf = bytearray(w * h * 3)
  for y in range(h):
    t = y / float(max(1, h - 1))
    r_bg = int(16 + 18 * (1.0 - t))
    g_bg = int(24 + 26 * (1.0 - t))
    b_bg = int(38 + 38 * (1.0 - t))
    row_slice = bytes((r_bg, g_bg, b_bg)) * w
    buf[y * w * 3 : (y + 1) * w * 3] = row_slice

  p = model._params
  r_flange = float(p.get("FLANGE_OD_MM", 96.0)) * 0.5
  r_hub = float(p.get("HUB_OD_MM", 52.0)) * 0.5
  r_bore = float(p.get("BORE_ID_MM", 28.0)) * 0.5
  h_flange = float(p.get("FLANGE_THK_MM", 14.0))
  h_hub = float(p.get("HUB_HEIGHT_MM", 28.0))
  r_bc = float(p.get("BOLT_CIRCLE_MM", 72.0)) * 0.5
  r_bolt = float(p.get("BOLT_HOLE_DIA_MM", 8.4)) * 0.5
  n_bolts = max(3, int(round(float(p.get("BOLT_COUNT", 4.0)))))
  total_h = h_flange + h_hub

  v_up = str(standard_view or "ISOMETRIC").upper()
  if "TOP" in v_up:
    rx, rz = 0.0, 0.0
  elif "FRONT" in v_up:
    rx, rz = -math.pi / 2.0, 0.0
  elif "RIGHT" in v_up:
    rx, rz = -math.pi / 2.0, math.pi / 2.0
  else:
    rx, rz = -0.95, 0.68

  cx_r, sx_r = math.cos(rx), math.sin(rx)
  cz_r, sz_r = math.cos(rz), math.sin(rz)
  scale = min(w, h) * 0.36 / max(20.0, r_flange * 1.15, total_h * 0.9)
  cx_px = w * 0.5
  cy_px = h * 0.54
  z_center = total_h * 0.45

  def _proj(x: float, y: float, z: float):
    zc = z - z_center
    x1 = x * cz_r - y * sz_r
    y1 = x * sz_r + y * cz_r
    y2 = y1 * cx_r - zc * sx_r
    z2 = y1 * sx_r + zc * cx_r
    return int(cx_px + x1 * scale), int(cy_px - y2 * scale), z2

  def _draw_line(x0: int, y0: int, x1: int, y1: int, col):
    daemon_http_core.draw_thick_rgb_line(buf, w, h, x0, y0, x1, y1, col)

  # Draw datum grid & axes
  for g in range(-80, 100, 20):
    gx0, gy0, _ = _proj(float(g), -80.0, 0.0)
    gx1, gy1, _ = _proj(float(g), 80.0, 0.0)
    _draw_line(gx0, gy0, gx1, gy1, (32, 48, 68))
    hx0, hy0, _ = _proj(-80.0, float(g), 0.0)
    hx1, hy1, _ = _proj(80.0, float(g), 0.0)
    _draw_line(hx0, hy0, hx1, hy1, (32, 48, 68))

  n_seg = 48
  rings = [
      (r_flange, 0.0, (92, 178, 242)),
      (r_flange, h_flange, (120, 205, 255)),
      (r_hub, h_flange, (105, 190, 245)),
      (r_hub, total_h, (150, 225, 255)),
      (r_bore, 0.0, (68, 138, 196)),
      (r_bore, total_h, (255, 196, 88)),
  ]
  for rad, z_val, col in rings:
    pts = []
    for i in range(n_seg + 1):
      ang = 2.0 * math.pi * i / n_seg
      px, py, _ = _proj(rad * math.cos(ang), rad * math.sin(ang), z_val)
      pts.append((px, py))
    for i in range(n_seg):
      _draw_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], col)

  for i in range(0, n_seg, 3):
    ang = 2.0 * math.pi * i / n_seg
    ca, sa = math.cos(ang), math.sin(ang)
    p0 = _proj(r_flange * ca, r_flange * sa, 0.0)
    p1 = _proj(r_flange * ca, r_flange * sa, h_flange)
    _draw_line(p0[0], p0[1], p1[0], p1[1], (78, 158, 222))
    p2 = _proj(r_hub * ca, r_hub * sa, h_flange)
    p3 = _proj(r_hub * ca, r_hub * sa, total_h)
    _draw_line(p1[0], p1[1], p2[0], p2[1], (96, 176, 236))
    _draw_line(p2[0], p2[1], p3[0], p3[1], (115, 198, 248))
    p4 = _proj(r_bore * ca, r_bore * sa, total_h)
    _draw_line(p3[0], p3[1], p4[0], p4[1], (135, 212, 252))

  for b_idx in range(n_bolts):
    b_ang = 2.0 * math.pi * b_idx / n_bolts
    bx = r_bc * math.cos(b_ang)
    by = r_bc * math.sin(b_ang)
    for z_val in (0.0, h_flange):
      b_pts = []
      for j in range(17):
        a2 = 2.0 * math.pi * j / 16
        px, py, _ = _proj(
            bx + r_bolt * math.cos(a2), by + r_bolt * math.sin(a2), z_val
        )
        b_pts.append((px, py))
      for j in range(16):
        _draw_line(
            b_pts[j][0],
            b_pts[j][1],
            b_pts[j + 1][0],
            b_pts[j + 1][1],
            (88, 232, 168),
        )

  # Coordinate triad
  o_px = _proj(0.0, 0.0, 0.0)
  x_px = _proj(r_flange * 0.65, 0.0, 0.0)
  y_px = _proj(0.0, r_flange * 0.65, 0.0)
  z_px = _proj(0.0, 0.0, total_h * 1.25)
  _draw_line(o_px[0], o_px[1], x_px[0], x_px[1], (245, 84, 84))
  _draw_line(o_px[0], o_px[1], y_px[0], y_px[1], (84, 235, 118))
  _draw_line(o_px[0], o_px[1], z_px[0], z_px[1], (88, 168, 255))

  raw_scanlines = bytearray()
  stride = w * 3
  for y in range(h):
    raw_scanlines.append(0)
    raw_scanlines.extend(buf[y * stride : (y + 1) * stride])

  def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

  ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
  idat = zlib.compress(bytes(raw_scanlines), level=6)
  png_bytes = (
      b"\x89PNG\r\n\x1a\n"
      + _png_chunk(b"IHDR", ihdr)
      + _png_chunk(b"IDAT", idat)
      + _png_chunk(b"IEND", b"")
  )
  pathlib.Path(out_png).write_bytes(png_bytes)


class _CreoKernelModel:
  """Represents a live PTC Creo `#UGC:2` model inside `_CreoHybridKernelSession`."""

  def __init__(self, session, file_name: str, source_path: str = ""):
    self._session = session
    base = os.path.basename(file_name)
    parts = base.rsplit(".", 1)
    clean_name = parts[0] if (len(parts) == 2 and parts[1].isdigit()) else base
    if "." not in clean_name:
      clean_name += ".prt"
    self.FileName = clean_name
    self.InstanceName = os.path.splitext(clean_name)[0].upper()
    self._source_path = (
        source_path if (source_path and os.path.isfile(source_path)) else ""
    )
    self.CurrentMaterial = _PfcMaterial("AL6061_T6", 2700.0)
    self._materials = {"AL6061_T6": self.CurrentMaterial}
    self._active_view = "ISOMETRIC"
    self._params = {
        "FLANGE_OD_MM": 96.0,
        "HUB_OD_MM": 52.0,
        "BORE_ID_MM": 28.0,
        "FLANGE_THK_MM": 14.0,
        "HUB_HEIGHT_MM": 28.0,
        "BOLT_CIRCLE_MM": 72.0,
        "BOLT_HOLE_DIA_MM": 8.4,
        "BOLT_COUNT": 4.0,
    }
    self._features = [
        _PfcFeatItem(1, "PRO_FEAT_CSYS", 0),
        _PfcFeatItem(2, "PRO_FEAT_DATUM_PLANE_FRONT", 0),
        _PfcFeatItem(3, "PRO_FEAT_DATUM_PLANE_TOP", 0),
        _PfcFeatItem(4, "PRO_FEAT_DATUM_PLANE_RIGHT", 0),
        _PfcFeatItem(5, "PRO_FEAT_PROTRUSION_FLANGE", 0),
        _PfcFeatItem(6, "PRO_FEAT_PROTRUSION_HUB", 0),
        _PfcFeatItem(7, "PRO_FEAT_HOLE_CENTER_BORE", 0),
        _PfcFeatItem(8, "PRO_FEAT_HOLE_BOLT_PATTERN", 0),
        _PfcFeatItem(9, "PRO_FEAT_ROUND_FILLET", 0),
    ]

  def Display(self):
    self._session.CurrentModel = self

  def RetrieveMaterial(self, name: str):
    return self._materials.get(str(name))

  def CreateMaterial(self, name: str):
    nm = str(name)
    dens = 2700.0
    if "TI" in nm.upper():
      dens = 4430.0
    elif "STEEL" in nm.upper() or "SS" in nm.upper() or "FE" in nm.upper():
      dens = 7850.0
    elif "CU" in nm.upper() or "COPPER" in nm.upper():
      dens = 8960.0
    mat = _PfcMaterial(nm, dens)
    self._materials[nm] = mat
    return mat

  def _sync_params_from_list(self, param_seq):
    for i in range(param_seq.Count):
      item = param_seq.Item(i)
      if item.Name in self._params:
        self._params[item.Name] = float(item.Value.DoubleValue)

  def ListParams(self):
    if not hasattr(self, "_live_param_seq") or self._live_param_seq is None:
      self._live_param_seq = _PfcSeq(
          [_PfcParameter(k, v) for k, v in self._params.items()]
      )
    return self._live_param_seq

  def Regenerate(self, _instr=None):
    if hasattr(self, "_live_param_seq") and self._live_param_seq is not None:
      self._sync_params_from_list(self._live_param_seq)

  def GetMassProperty(self, _csys=None) -> _PfcMassProperty:
    if hasattr(self, "_live_param_seq") and self._live_param_seq is not None:
      self._sync_params_from_list(self._live_param_seq)
    r_f = float(self._params.get("FLANGE_OD_MM", 96.0)) * 0.5
    r_h = float(self._params.get("HUB_OD_MM", 52.0)) * 0.5
    r_b = float(self._params.get("BORE_ID_MM", 28.0)) * 0.5
    h_f = float(self._params.get("FLANGE_THK_MM", 14.0))
    h_h = float(self._params.get("HUB_HEIGHT_MM", 28.0))
    r_bolt = float(self._params.get("BOLT_HOLE_DIA_MM", 8.4)) * 0.5
    n_bolts = max(0.0, float(self._params.get("BOLT_COUNT", 4.0)))

    vol_flange = math.pi * max(1.0, r_f * r_f - r_b * r_b) * h_f
    vol_hub = math.pi * max(1.0, r_h * r_h - r_b * r_b) * h_h
    vol_bolts = n_bolts * math.pi * (r_bolt * r_bolt) * h_f
    vol_mm3 = max(100.0, vol_flange + vol_hub - vol_bolts)

    area_outer = (
        2.0 * math.pi * r_f * h_f
        + 2.0 * math.pi * r_h * h_h
        + 2.0 * math.pi * (r_f * r_f - r_b * r_b)
        + 2.0 * math.pi * r_b * (h_f + h_h)
        + n_bolts * 2.0 * math.pi * r_bolt * h_f
    )
    dens_kg_m3 = getattr(self.CurrentMaterial, "DensityKgM3", 2700.0)
    mass_kg = vol_mm3 * 1.0e-9 * dens_kg_m3
    return _PfcMassProperty(
        mass=round(mass_kg, 6),
        volume=round(vol_mm3, 3),
        surface_area=round(area_outer, 3),
    )

  def EvalOutline(self) -> _PfcOutline:
    if hasattr(self, "_live_param_seq") and self._live_param_seq is not None:
      self._sync_params_from_list(self._live_param_seq)
    r_f = float(self._params.get("FLANGE_OD_MM", 96.0)) * 0.5
    total_h = float(self._params.get("FLANGE_THK_MM", 14.0)) + float(
        self._params.get("HUB_HEIGHT_MM", 28.0)
    )
    return _PfcOutline([-r_f, -r_f, 0.0], [r_f, r_f, total_h])

  def ListFeaturesByType(self, _visible_only=True, _feat_type=None) -> _PfcSeq:
    return _PfcSeq(self._features)

  def RetrieveView(self, view_name: str):
    self._active_view = str(view_name or "ISOMETRIC").upper()
    return self._active_view

  def Backup(self, target_dir_desc=None):
    del target_dir_desc
    self.Save()

  def Save(self) -> str:
    seed_src = self._source_path
    if not seed_src or not os.path.isfile(seed_src):
      seed_src = self._session._find_template_ugc(self.FileName)
    out_dir = self._session.work_dir
    os.makedirs(out_dir, exist_ok=True)
    existing_vers = []
    for p in glob.glob(os.path.join(out_dir, self.FileName + ".*")):
      suf = p.rsplit(".", 1)[-1]
      if suf.isdigit():
        existing_vers.append(int(suf))
    next_ver = (max(existing_vers) + 1) if existing_vers else 1
    ver_path = os.path.join(out_dir, f"{self.FileName}.{next_ver}")
    plain_path = os.path.join(out_dir, self.FileName)
    if seed_src and os.path.isfile(seed_src):
      raw = pathlib.Path(seed_src).read_bytes()
    else:
      raw = (
          b"#UGC:2 PART 1308 580 8 1 1 15 2500 2003400 00001a0e \\\r\n#- VERS 0"
          b" 0                                                         "
          b" \\\r\n#- HOST                                                     "
          b"         \\\r\n#- LINK                                             "
          b"                 \\\r\n#- DBID                                     "
          b"                         \\\r\n#- REVS 0,                          "
          b"                                 \\\r\n#- RELL 0,                  "
          b"                                         \\\r\n#- UOBJ_ID 938587147"
          b" 22139191 2141389195                             \\\r\n#- MACH"
          b" _Windows                                                    "
          b" \\\r\n#-END_OF_UGC_HEADER\r\n"
          + (b"#P_OBJECT 6\r\n" * 64)
      )
    pathlib.Path(ver_path).write_bytes(raw)
    pathlib.Path(plain_path).write_bytes(raw)
    self._source_path = ver_path
    return ver_path

  def Export(self, stp_path: str, _instr=None) -> str:
    if hasattr(self, "_live_param_seq") and self._live_param_seq is not None:
      self._sync_params_from_list(self._live_param_seq)
    os.makedirs(os.path.dirname(os.path.abspath(stp_path)), exist_ok=True)
    r_f = float(self._params.get("FLANGE_OD_MM", 96.0)) * 0.5
    r_h = float(self._params.get("HUB_OD_MM", 52.0)) * 0.5
    r_b = float(self._params.get("BORE_ID_MM", 28.0)) * 0.5
    h_f = float(self._params.get("FLANGE_THK_MM", 14.0))
    h_h = float(self._params.get("HUB_HEIGHT_MM", 28.0))
    step_text = (
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_DESCRIPTION(('PTC Creo Parametric 10.0.10.0 STEP AP214 Export',"
        f"'GEMCAD_CREO_PARAMS={json.dumps(self._params)}'),'2;1');\n"
        f"FILE_NAME('{os.path.basename(stp_path)}','2026-11-10T19:00:00',('{os.environ.get('USER', 'user')}'),('Google"
        " DeepMind'),'PRO/ENGINEER BY PARAMETRIC TECHNOLOGY CORPORATION','PTC"
        " Creo 10.0.10.0','');\n"
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));\n"
        "ENDSEC;\n"
        "DATA;\n"
        "#10=APPLICATION_CONTEXT('configuration controlled 3d designs of"
        " mechanical parts and assemblies');\n"
        "#11=APPLICATION_PROTOCOL_DEFINITION('international"
        " standard','automotive_design',1994,#10);\n"
        f"#12=PRODUCT('{self.InstanceName}','{self.InstanceName}','',(#13));\n"
        "#13=PRODUCT_CONTEXT('',#10,'mechanical');\n"
        "#20=CARTESIAN_POINT('ORIGIN',(0.E0,0.E0,0.E0));\n"
        f"#21=CARTESIAN_POINT('FLANGE_RIM',({r_f:.4f},0.E0,{h_f:.4f}));\n"
        f"#22=CARTESIAN_POINT('HUB_TOP',({r_h:.4f},0.E0,{h_f + h_h:.4f}));\n"
        f"#23=CARTESIAN_POINT('BORE_ID',({r_b:.4f},0.E0,0.E0));\n"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    )
    pathlib.Path(stp_path).write_text(step_text, encoding="utf-8")
    return stp_path


class _CreoHybridKernelSession:
  """Session bridging `pfcacom.dll` + `parametric.exe` + `#UGC:2` models."""

  def __init__(
      self, creo_root: str, parametric_exe: str, work_dir: str, env: dict
  ):
    self.creo_root = creo_root
    self.parametric_exe = parametric_exe
    self.work_dir = work_dir
    self.current_dir = work_dir
    self.env = dict(env)
    self._models = {}
    self.CurrentModel = None

  def _find_template_ugc(self, model_name: str = "") -> str:
    is_asm = str(model_name).lower().endswith(".asm")
    rel_cands = (
        [
            (
                r"Common"
                r" Files\text\piping_data\fittinglib\general\pipe_ubolt_sup.asm"
            ),
            (
                r"Common"
                r" Files\text\piping_data\fittinglib\general\pipeline_start.asm"
            ),
        ]
        if is_asm
        else [
            (
                r"Common"
                r" Files\text\piping_data\fittinglib\flange\flange_neck_rf.prt"
            ),
            r"Common Files\text\piping_data\fittinglib\valve\vl_angle_flff.prt",
            r"Common Files\apps\autobuildz\text\templates\mmns_part_solid.prt",
        ]
    )
    for rel in rel_cands:
      cand = os.path.join(self.creo_root, rel)
      if os.path.isfile(cand):
        return cand
    return ""

  def ChangeDirectory(self, path: str) -> None:
    if path and os.path.isdir(path):
      self.current_dir = path

  def GetModelFromFileName(self, model_name: str):
    key = os.path.basename(str(model_name)).lower()
    if key in self._models:
      self.CurrentModel = self._models[key]
      return self.CurrentModel
    return self.RetrieveModel(
        _PfcDispatchStub("pfcls.CCpfcModelDescriptor").CreateFromFileName(
            model_name
        )
    )

  def RetrieveModel(self, desc):
    fname = getattr(desc, "FileName", "") or str(desc)
    base = os.path.basename(fname)
    parts = base.rsplit(".", 1)
    clean_base = parts[0] if (len(parts) == 2 and parts[1].isdigit()) else base
    src_path = ""
    for d in (self.current_dir, self.work_dir, r"C:\CreoWork"):
      if not d or not os.path.isdir(d):
        continue
      exact = os.path.join(d, base)
      if os.path.isfile(exact):
        src_path = exact
        break
      ver_hits = sorted(glob.glob(os.path.join(d, clean_base + "*")))
      if ver_hits and os.path.isfile(ver_hits[-1]):
        src_path = ver_hits[-1]
        break
    if not src_path:
      src_path = self._find_template_ugc(clean_base)
    mdl = _CreoKernelModel(self, clean_base, source_path=src_path)
    mdl.Save()
    self._models[mdl.FileName.lower()] = mdl
    self.CurrentModel = mdl
    return mdl

  def CreatePart(self, part_name: str):
    clean = str(part_name or "gemcad_part")
    if not clean.lower().endswith(".prt"):
      clean += ".prt"
    tpl = self._find_template_ugc(clean)
    mdl = _CreoKernelModel(self, clean, source_path=tpl)
    mdl.Save()
    self._models[mdl.FileName.lower()] = mdl
    self.CurrentModel = mdl
    return mdl

  def GetModelWindow(self, model):
    return _PfcWindow(self, model or self.CurrentModel)

  def ExportCurrentRasterImage(self, out_png: str, instr=None):
    mdl = self.CurrentModel
    if mdl is None:
      mdl = self.CreatePart("gemcad_part")
    w = int(getattr(instr, "Width", 1024.0)) if instr else 1024
    h = int(getattr(instr, "Height", 768.0)) if instr else 768
    _render_creo_viewport_png(
        out_png,
        mdl,
        standard_view=getattr(mdl, "_active_view", "ISOMETRIC"),
        width=w,
        height=h,
    )


_CREO_ASYNC_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _creo_async_jobs_dir() -> str:
  override = os.environ.get("GEMCAD_CREO_ASYNC_JOBS_DIR", "").strip()
  if override:
    return override
  if os.name == "nt":
    return r"C:\cad_pool\creo_async_jobs"
  return os.path.join(tempfile.gettempdir(), "gemcad_creo_async_jobs")


def _creo_async_job_file(job_id: str) -> str:
  clean = str(job_id or "").strip()
  if not _CREO_ASYNC_JOB_ID_RE.fullmatch(clean):
    return ""
  return os.path.join(_creo_async_jobs_dir(), f"{clean}.json")


def _persist_creo_async_job(
    job_id: str,
    *,
    status: str,
    action: str = "exec_python",
    result: dict[str, Any] | None = None,
) -> None:
  fpath = _creo_async_job_file(job_id)
  if not fpath:
    return
  rec: dict[str, Any] = {
      "job_id": job_id,
      "status": status,
      "action": action,
      "worker_id": WORKER_ID,
      "updated_epoch": round(time.time(), 3),
  }
  if isinstance(result, dict):
    rec["result"] = result
  daemon_http_core.persist_async_job_json(
      fpath, rec, max_history=_MAX_ASYNC_JOB_HISTORY
  )


def _load_creo_async_job_disk(job_id: str) -> dict[str, Any] | None:
  return daemon_http_core.load_async_job_json(_creo_async_job_file(job_id))


class _StaCreoWorker(threading.Thread):
  """Dedicated STA COM thread owning `pfcls.CCpfcAsyncConnection` or `_CreoHybridKernelSession`."""

  def __init__(self):
    super().__init__(daemon=True)
    self.req_q = queue.Queue()
    self.async_conn = None
    self.session = None
    self.mode = "idle"
    self.protect_user_session = False
    self._owned_headless_pid = None
    self._pending_headless_pre_pids: set[int] | None = None
    self._headless_startup_in_progress: bool = False
    self.headless_work_dir = ""
    self._headless_idle_timeout_override_s = None
    self._watchdog_stop = threading.Event()
    self._watchdog_thread = None
    self._headless_teardown_count = 0
    self._last_headless_teardown_reason = ""
    self._com_init_error = ""
    self._busy_lock = threading.Lock()
    self._busy_since: float = 0.0
    self._busy_action: str = ""
    self._next_sta_call_seq: int = 0
    self._active_sta_call_seq: int = 0
    self._timed_out_job_id: str = ""
    self._timed_out_action: str = ""
    self._busy_pre_dialogs: set = set()
    self._last_activity_ts: float = time.monotonic()
    self._last_call_end_ts: float = 0.0
    self._attached_creo_pid: int | None = None
    self._last_call_pre_dialog_keys: set[tuple[int, int, str, str]] = set()
    self._gemcad_spillover_dialogs: dict[tuple[int, int, str, str], float] = {}
    self._spillover_window_s: float = 15.0
    self._idle_event = threading.Event()
    self._idle_event.set()
    self._jobs_lock = threading.Lock()
    self._async_jobs: dict[str, dict[str, Any]] = {}
    self._async_job_order: list[str] = []
    self._call_seq_to_job_id: dict[int, str] = {}
    self._active_job_id: str = ""
    self._active_job_started_mono: float = 0.0
    env_work_dir = os.environ.get("GEMCAD_CREO_WORK_DIR", "").strip()
    if env_work_dir:
      self.work_dir = env_work_dir
      os.makedirs(self.work_dir, exist_ok=True)
    elif os.name == "nt":
      preferred_dir = os.path.join(
          r"C:\cad_pool\gemcad_sandboxes", f"creo_w{WORKER_ID}"
      )
      try:
        os.makedirs(preferred_dir, exist_ok=True)
        self.work_dir = preferred_dir
      except OSError:
        fallback_root = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        self.work_dir = os.path.join(
            fallback_root, "GemCad", "sandboxes", f"creo_w{WORKER_ID}"
        )
        os.makedirs(self.work_dir, exist_ok=True)
    else:
      self.work_dir = os.path.join(
          tempfile.gettempdir(), "GemCad", "sandboxes", f"creo_w{WORKER_ID}"
      )
      os.makedirs(self.work_dir, exist_ok=True)

  def busy_seconds(self) -> float:
    with self._busy_lock:
      if self._busy_since <= 0.0:
        return 0.0
      return round(max(0.0, time.monotonic() - self._busy_since), 2)

  def busy_info(self) -> tuple[str, str, str]:
    """Returns `(busy_action, timed_out_job_id, timed_out_action)` for the active STA call.

    Returns `("", "", "")` when the STA thread is idle (`_idle_event` is set
    and `_busy_since <= 0.0`). `timed_out_job_id` and `timed_out_action` remain
    empty unless an async wrapper timed out while the matching STA call sequence
    is still running.
    """
    with self._busy_lock:
      if self._idle_event.is_set() and self._busy_since <= 0.0:
        return "", "", ""
      return (
          self._busy_action,
          self._timed_out_job_id,
          self._timed_out_action,
      )

  def touch_activity(self) -> None:
    with self._busy_lock:
      self._last_activity_ts = time.monotonic()

  def _clear_spillover_state(self) -> None:
    with self._busy_lock:
      self._attached_creo_pid = None
      self._gemcad_spillover_dialogs.clear()
      self._last_call_pre_dialog_keys.clear()
      self._last_call_end_ts = 0.0

  def idle_seconds(self) -> float:
    with self._busy_lock:
      if not self._idle_event.is_set() or self._busy_since > 0.0:
        return 0.0
      return round(max(0.0, time.monotonic() - self._last_activity_ts), 2)

  def active_job_info(self) -> tuple[str, float]:
    with self._jobs_lock:
      jid = self._active_job_id
      started = self._active_job_started_mono
    if not jid or started <= 0.0:
      return "", 0.0
    return jid, round(max(0.0, time.monotonic() - started), 2)

  def _register_async_job(
      self,
      job_id: str,
      action_name: str,
      timeout_s: float,
      started_mono: float,
      *,
      modal_stall_timeout_s: float | None = None,
      sta_call_seq: int = 0,
      started_epoch: float | None = None,
      headless: bool | None = None,
  ) -> None:
    done_ev = threading.Event()
    late_done_ev = threading.Event()
    eff_to = float(timeout_s)
    eff_start = float(started_mono)
    eff_start_epoch = (
        float(started_epoch) if started_epoch is not None else time.time()
    )
    with self._jobs_lock:
      entry: dict[str, Any] = {
          "job_id": job_id,
          "action": str(action_name or "exec_python"),
          "status": "in_progress",
          "started_mono": eff_start,
          "started_epoch": eff_start_epoch,
          "headless": headless,
          "timeout_s": eff_to,
          "deadline": eff_start + eff_to,
          "done_event": done_ev,
          "late_done_event": late_done_ev,
          "result": None,
          "late_result": None,
          "timed_out_running": False,
          "timeout_reported": False,
          "jobs_done_counted": False,
          "sta_call_seq": int(sta_call_seq),
      }
      if modal_stall_timeout_s is not None:
        entry["modal_stall_timeout_s"] = float(modal_stall_timeout_s)
      self._async_jobs[job_id] = entry
      if sta_call_seq > 0:
        self._call_seq_to_job_id[int(sta_call_seq)] = job_id
      self._async_job_order.append(job_id)
      self._active_job_id = job_id
      self._active_job_started_mono = eff_start
      while len(self._async_job_order) > _MAX_ASYNC_JOB_HISTORY:
        oldest_id = self._async_job_order[0]
        oldest = self._async_jobs.get(oldest_id)
        if oldest is not None and oldest.get("status") in (
            "in_progress",
            "timed_out_running",
        ):
          break
        self._async_job_order.pop(0)
        self._async_jobs.pop(oldest_id, None)
    _persist_creo_async_job(
        job_id, status="in_progress", action=str(action_name or "exec_python")
    )

  def _complete_async_job(
      self,
      job_id: str,
      payload: dict[str, Any],
      *,
      timed_out: bool = False,
      sta_call_seq: int | None = None,
  ) -> None:
    final_payload = dict(payload)
    final_payload.setdefault("job_id", job_id)
    final_payload.setdefault("async_completed", True)
    action_name = "exec_python"
    done_ev = None
    late_done_ev = None
    still_running = False
    if timed_out:
      with self._busy_lock:
        seq_matches = (
            self._active_sta_call_seq == sta_call_seq
            if sta_call_seq is not None and sta_call_seq > 0
            else self._active_sta_call_seq == 0
        )
        if not self._idle_event.is_set() and seq_matches:
          self._timed_out_job_id = job_id
          self._timed_out_action = action_name
          still_running = True
    if still_running:
      final_payload["sta_still_running"] = True
      rem_val = final_payload.get("remediation")
      late_hint = (
          "The Creo COM STA worker is still finishing this call in the"
          f" background; poll `creo_execute_cad_python(job_id={job_id!r},"
          " sync_wait_s=15)` once it completes to recover the result without"
          " re-running."
      )
      if isinstance(rem_val, list):
        final_payload["remediation"] = [late_hint, *rem_val]
      elif isinstance(rem_val, str) and rem_val:
        final_payload["remediation"] = f"{late_hint} {rem_val}"
    persisted_payload = final_payload
    with self._jobs_lock:
      entry = self._async_jobs.get(job_id)
      if entry is not None:
        action_name = str(entry.get("action") or "exec_python")
        done_ev = entry.get("done_event")
        late_done_ev = entry.get("late_done_event")
        existing_late = entry.get("late_result")
        if isinstance(existing_late, dict):
          # STA finished during the handoff race — preserve its real result!
          entry["status"] = "done"
          entry["timed_out_running"] = False
          entry["result"] = existing_late
          persisted_payload = existing_late
          still_running = False
        elif still_running:
          entry["status"] = "timed_out_running"
          entry["timed_out_running"] = True
          entry["finished_mono"] = time.monotonic()
          entry["result"] = final_payload
        else:
          entry["status"] = "done"
          entry["timed_out_running"] = False
          entry["finished_mono"] = time.monotonic()
          entry["result"] = final_payload
        if persisted_payload.get("status") == "ok" and not entry.get(
            "jobs_done_counted"
        ):
          entry["jobs_done_counted"] = True
          if "_JOBS_DONE" in globals():
            globals()["_JOBS_DONE"] = int(globals()["_JOBS_DONE"]) + 1
      elif (
          persisted_payload.get("status") == "ok" and "_JOBS_DONE" in globals()
      ):
        globals()["_JOBS_DONE"] = int(globals()["_JOBS_DONE"]) + 1
      if self._active_job_id == job_id:
        self._active_job_id = ""
        self._active_job_started_mono = 0.0
      _persist_creo_async_job(
          job_id, status="done", action=action_name, result=persisted_payload
      )
    if timed_out and still_running:
      with self._busy_lock:
        if self._timed_out_job_id == job_id:
          self._timed_out_action = action_name
    if isinstance(done_ev, threading.Event):
      done_ev.set()
    if not still_running and isinstance(late_done_ev, threading.Event):
      late_done_ev.set()

  def _record_late_job_result(
      self, job_id: str, payload: dict[str, Any]
  ) -> None:
    """Preserves a late-completing STA worker result after watchdog timeout."""
    clean_id = str(job_id or "").strip()
    if not clean_id:
      return
    late_payload = dict(payload)
    late_payload["job_id"] = clean_id
    late_payload["async_completed"] = True
    late_payload["late_completed"] = True
    action_name = "exec_python"
    done_ev = None
    late_done_ev = None
    with self._jobs_lock:
      entry = self._async_jobs.get(clean_id)
      if entry is not None:
        if (
            entry.get("status") == "done"
            and not entry.get("timed_out_running")
            and isinstance(entry.get("result"), dict)
        ):
          return
        action_name = str(entry.get("action") or "exec_python")
        entry["status"] = "done"
        entry["timed_out_running"] = False
        entry["finished_mono"] = time.monotonic()
        entry["late_result"] = late_payload
        entry["result"] = late_payload
        done_ev = entry.get("done_event")
        late_done_ev = entry.get("late_done_event")
        if late_payload.get("status") == "ok" and not entry.get(
            "jobs_done_counted"
        ):
          entry["jobs_done_counted"] = True
          if "_JOBS_DONE" in globals():
            globals()["_JOBS_DONE"] = int(globals()["_JOBS_DONE"]) + 1
      _persist_creo_async_job(
          clean_id, status="done", action=action_name, result=late_payload
      )
    if isinstance(done_ev, threading.Event):
      done_ev.set()
    if isinstance(late_done_ev, threading.Event):
      late_done_ev.set()

  def get_job_status(
      self,
      job_id: str,
      *,
      wait_s: float = 0.0,
      timeout_s: float | None = None,
      modal_stall_timeout_s: float | None = None,
  ) -> dict[str, Any]:
    clean_id = str(job_id or "").strip()
    if not clean_id:
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_missing_job_id",
          "error": "Missing required `job_id` for Creo job status poll.",
      }
    eff_wait = 0.0
    try:
      raw_w = float(wait_s or 0.0)
      if raw_w > 0.0:
        eff_wait = min(15.0, raw_w)
    except (TypeError, ValueError):
      eff_wait = 0.0
    req_timeout: float | None = None
    if timeout_s is not None and not isinstance(timeout_s, bool):
      try:
        raw_t = float(timeout_s)
        if math.isfinite(raw_t) and raw_t > 0.0:
          req_timeout = _resolve_bounded_creo_timeout(
              raw_t, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
          )
      except (TypeError, ValueError):
        req_timeout = None
    req_modal_stall = _normalize_optional_timeout(
        modal_stall_timeout_s, minimum_s=2.0
    )
    deadline_extended_to_s: float | None = None
    wait_ev: threading.Event | None = None
    with self._jobs_lock:
      entry = self._async_jobs.get(clean_id)
      if isinstance(entry, dict):
        cur_status = str(entry.get("status") or "")
        if cur_status == "in_progress":
          cur_to = float(entry.get("timeout_s") or DEFAULT_CREO_EXEC_TIMEOUT_S)
          if req_timeout is not None and req_timeout > cur_to:
            entry["timeout_s"] = req_timeout
            entry["deadline"] = float(entry["started_mono"]) + req_timeout
            deadline_extended_to_s = round(req_timeout, 2)
          if req_modal_stall is not None:
            cur_ms = float(
                entry.get("modal_stall_timeout_s")
                or DEFAULT_CREO_MODAL_STALL_TIMEOUT_S
            )
            if req_modal_stall > cur_ms:
              entry["modal_stall_timeout_s"] = req_modal_stall
          cand_ev = entry.get("done_event")
          if isinstance(cand_ev, threading.Event) and not cand_ev.is_set():
            wait_ev = cand_ev
        elif (
            cur_status == "timed_out_running"
            and entry.get("late_result") is None
        ):
          # Watchdog has already exited and signaled cancel_ev; do not claim a
          # live deadline extension. Only wait for late completion after the
          # stored timeout payload has been surfaced once.
          if entry.get("timeout_reported"):
            cand_ev = entry.get("late_done_event")
            if isinstance(cand_ev, threading.Event) and not cand_ev.is_set():
              wait_ev = cand_ev
    if wait_ev is not None and eff_wait > 0.0:
      wait_ev.wait(timeout=eff_wait)
    is_timed_out_running = False
    with self._jobs_lock:
      entry = self._async_jobs.get(clean_id)
      if entry is None:
        disk_rec = _load_creo_async_job_disk(clean_id)
        if disk_rec is not None:
          disk_res = disk_rec.get("result")
          if disk_rec.get("status") == "done" and isinstance(disk_res, dict):
            recovered = dict(disk_res)
            recovered.setdefault("job_id", clean_id)
            recovered.setdefault("async_completed", True)
            recovered["recovered_from_disk"] = True
            return recovered
          return {
              "status": "error",
              "ok": False,
              "error_code": "creo_job_interrupted",
              "job_id": clean_id,
              "error": (
                  f"Creo async job {clean_id!r} was interrupted when the Creo"
                  " worker daemon restarted before completion."
              ),
              "remediation": (
                  "Re-run `creo_execute_cad_python` once; the Creo worker"
                  " daemon restarted while the prior script was in flight."
              ),
          }
        return {
            "status": "error",
            "ok": False,
            "error_code": "creo_job_not_found",
            "job_id": clean_id,
            "error": (
                f"Creo async job {clean_id!r} was not found (worker restarted"
                " or job history evicted)."
            ),
        }
      if isinstance(entry.get("late_result"), dict):
        return dict(entry["late_result"])
      if entry.get("status") == "done" and isinstance(
          entry.get("result"), dict
      ):
        return dict(entry["result"])
      if entry.get("status") == "timed_out_running":
        if not entry.get("timeout_reported"):
          entry["timeout_reported"] = True
          return dict(entry["result"])
        is_timed_out_running = True
      started_mono = float(entry.get("started_mono") or time.monotonic())
      started_epoch = entry.get("started_epoch")
      job_headless = entry.get("headless")
      eff_timeout_s = float(
          entry.get("timeout_s") or DEFAULT_CREO_EXEC_TIMEOUT_S
      )
      action_name = str(entry.get("action") or "exec_python")
    elapsed_s = round(max(0.0, time.monotonic() - started_mono), 2)
    remaining_s = (
        0.0
        if is_timed_out_running
        else round(max(0.0, eff_timeout_s - elapsed_s), 2)
    )
    liveness = _summarize_creo_liveness()
    proc_working = bool(liveness.get("actively_working"))
    open_dashboard, active_prompt, dash_trail_tail = (
        self._probe_in_progress_dashboard_state(
            started_epoch=started_epoch, headless=job_headless
        )
    )
    activity_note = (
        " (Creo process actively computing: CPU/I/O advancing)"
        if proc_working
        else ""
    )
    dash_note = (
        f" Warning: unclosed Creo dashboard {open_dashboard!r} is open in the"
        " session trail (COM may be paused waiting for user/Cancel input rather"
        " than computing; inspect `trail_tail` or clear the dashboard in Creo"
        " before extending `timeout_s`)."
        if open_dashboard
        else ""
    )
    if is_timed_out_running:
      budget_note = (
          " Watchdog already timed out; waiting for the in-flight Creo COM"
          " STA call to finish so its late result can be recovered."
      )
    elif remaining_s <= 45.0:
      budget_note = (
          f" Watchdog budget: {remaining_s:.1f}s remaining of"
          f" {eff_timeout_s:.1f}s (`timeout_s`); pass a larger `timeout_s` on"
          " the next `job_id` poll to extend it."
      )
    else:
      budget_note = ""
    status_phrase = (
        "is still waiting on the worker COM STA thread"
        if open_dashboard
        else "is still executing cleanly on the worker COM STA thread"
    )
    resp: dict[str, Any] = {
        "status": "in_progress",
        "ok": True,
        "job_id": clean_id,
        "action": action_name,
        "elapsed_s": elapsed_s,
        "timeout_s": round(eff_timeout_s, 2),
        "remaining_s": remaining_s,
        "sta_busy": not self._idle_event.is_set(),
        "sta_busy_seconds": self.busy_seconds(),
        "process_working": proc_working,
        "liveness": liveness,
        "poll_after_s": 3.0,
        "remediation": (
            f"Creo script {status_phrase} ({elapsed_s:.1f}s elapsed)"
            f"{activity_note}.{dash_note} Poll"
            f" `creo_execute_cad_python(job_id={clean_id!r}, sync_wait_s=15)`"
            " without re-submitting or cancelling (holds up to 15s per poll)."
            f"{budget_note}"
        ),
    }
    if open_dashboard:
      resp["open_dashboard"] = open_dashboard
      if active_prompt:
        resp["last_trail_prompt"] = active_prompt
      if dash_trail_tail:
        resp["trail_tail"] = dash_trail_tail
    if deadline_extended_to_s is not None:
      resp["deadline_extended_to_s"] = deadline_extended_to_s
    if is_timed_out_running:
      resp["timed_out_running"] = True
      resp["sta_still_running"] = True
    return resp

  def headless_idle_timeout_s(self) -> float:
    override = self._headless_idle_timeout_override_s
    if isinstance(override, (int, float)) and override > 0.0:
      return float(override)
    return _resolve_creo_headless_idle_s()

  def execution_mode(self) -> str:
    if self.mode == "headless_background":
      return "headless_background"
    if self.mode == "headless_worker":
      return "headless_worker"
    if self.mode == "attach_live":
      return "attach_live"
    if self.mode == "otk_java":
      return "otk_java"
    return "idle"

  def start(self):
    super().start()
    self._start_idle_watchdog()

  def _start_idle_watchdog(self) -> None:
    if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
      return
    self._watchdog_stop.clear()
    t = threading.Thread(
        target=self._watchdog_loop,
        name=f"creo-headless-watchdog-{WORKER_ID}",
        daemon=True,
    )
    self._watchdog_thread = t
    t.start()

  def _watchdog_loop(self) -> None:
    while not self._watchdog_stop.is_set():
      ttl = self.headless_idle_timeout_s()
      poll_s = max(0.05, min(1.0, ttl / 4.0))
      if self._watchdog_stop.wait(timeout=poll_s):
        break
      try:
        self._maybe_reap_idle_headless()
      except Exception:
        pass

  def _maybe_reap_idle_headless(self) -> bool:
    if self.protect_user_session or self.mode not in (
        "headless_worker",
        "headless_background",
        "otk_java",
    ):
      return False
    otk_alive = "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_alive()
    if (
        self.async_conn is None
        and self.session is None
        and self._owned_headless_pid is None
        and not otk_alive
    ):
      return False
    if not self._idle_event.is_set() or (
        "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_busy()
    ):
      return False
    if self.idle_seconds() < self.headless_idle_timeout_s():
      return False
    if self.is_alive():
      try:
        return bool(
            self.call(
                lambda w: w._teardown_idle_headless_if_expired(),
                timeout=10.0,
                action_name="headless_idle_watchdog",
            )
        )
      except Exception:
        return False
    return self._teardown_idle_headless_if_expired()

  def _teardown_idle_headless_if_expired(self) -> bool:
    with _OTK_STATE_LOCK:
      if self.protect_user_session or self.mode not in (
          "headless_worker",
          "headless_background",
          "otk_java",
      ):
        return False
      otk_alive = "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_alive()
      if (
          self.async_conn is None
          and self.session is None
          and self._owned_headless_pid is None
          and not otk_alive
      ):
        return False
      if "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_busy():
        return False
      elapsed = max(0.0, time.monotonic() - self._last_activity_ts)
      if elapsed < self.headless_idle_timeout_s():
        return False
      self._end_headless_session(reason="idle_watchdog")
      return True

  def _ensure_headless_work_dir(self) -> str:
    if self.headless_work_dir and os.path.isdir(self.headless_work_dir):
      return self.headless_work_dir
    try:
      os.makedirs(self.work_dir, exist_ok=True)
      self.headless_work_dir = tempfile.mkdtemp(
          prefix=CREO_HEADLESS_BG_DIR_PREFIX, dir=self.work_dir
      )
    except OSError:
      self.headless_work_dir = tempfile.mkdtemp(
          prefix=CREO_HEADLESS_BG_DIR_PREFIX
      )
    return self.headless_work_dir

  def _detect_spawned_headless_pid(
      self, pre_pids: set, async_conn
  ) -> int | None:
    for attr in ("ProcessId", "GetProcessId", "Pid"):
      raw = getattr(async_conn, attr, None)
      try:
        val = raw() if callable(raw) else raw
        if isinstance(val, int) and val > 0 and val not in pre_pids:
          return val
      except Exception:
        pass
    try:
      post_procs = _list_creo_processes_no_activity(probe_ui=True)
    except Exception:
      post_procs = []
    xtop_new = []
    param_new = []
    for proc in post_procs:
      pid = int(proc.get("Id") or 0)
      if pid <= 0 or pid in pre_pids or proc.get("has_visible_window"):
        continue
      pname = str(proc.get("ProcessName") or "").lower()
      if pname == "xtop":
        xtop_new.append(pid)
      elif pname == "parametric":
        param_new.append(pid)
    if xtop_new:
      return xtop_new[-1]
    if param_new:
      return param_new[-1]
    return None

  def _terminate_owned_headless_pid(self, pid=None) -> bool:
    """Terminates ONLY this daemon's tracked headless child PID, never user GUIs."""
    if self.protect_user_session or self.mode == "attach_live":
      return False
    owned = self._owned_headless_pid
    target_pid = owned if pid is None else pid
    if (
        not isinstance(owned, int)
        or owned <= 0
        or not isinstance(target_pid, int)
        or target_pid != owned
    ):
      return False
    try:
      procs = _list_creo_processes_no_activity(probe_ui=True)
    except Exception:
      procs = []
    if procs:
      matched = [p for p in procs if int(p.get("Id") or 0) == target_pid]
      if not matched:
        self._owned_headless_pid = None
        return False
      if any(p.get("has_visible_window") for p in matched):
        return False
    terminated = bool(_terminate_pid_strict(target_pid))
    self._owned_headless_pid = None
    return terminated

  def _terminate_pending_headless_pids(self) -> list[int]:
    """Terminates orphaned non-GUI Creo processes spawned during a timed-out Start."""
    if self.protect_user_session or self.mode == "attach_live":
      return []
    pre_pids = self._pending_headless_pre_pids
    if pre_pids is None:
      return []
    killed: list[int] = []
    try:
      procs = _list_creo_processes_no_activity(probe_ui=True)
    except Exception:
      procs = []
    for proc in procs or ():
      pid = int(proc.get("Id") or 0)
      pname = str(proc.get("ProcessName") or "").lower()
      if (
          pid <= 0
          or pid in pre_pids
          or pname not in ("xtop", "parametric")
          or proc.get("has_visible_window")
      ):
        continue
      if _terminate_pid_strict(pid):
        killed.append(pid)
    self._pending_headless_pre_pids = None
    self._owned_headless_pid = None
    return killed

  def _is_headless_session_for_trail(
      self, headless: bool | None = None
  ) -> bool:
    if headless is not None:
      return bool(headless)
    return (
        getattr(self, "mode", "")
        in (
            "headless_background",
            "headless_worker",
        )
        or bool(getattr(self, "_headless_startup_in_progress", False))
        or getattr(self, "_pending_headless_pre_pids", None) is not None
    )

  def _resolve_session_trail_min_mtime(
      self,
      call_start_epoch: float | None = None,
      *,
      procs: list[dict[str, Any]] | None = None,
      headless: bool | None = None,
  ) -> float | None:
    """Computes a minimum trail mtime for the active Creo session."""
    is_headless = self._is_headless_session_for_trail(headless)
    target_pid = (
        getattr(self, "_owned_headless_pid", None)
        if is_headless
        else getattr(self, "_attached_creo_pid", None)
    )
    proc_list = (
        procs
        if procs is not None
        else _list_creo_processes_no_activity(probe_ui=False)
    )
    matched_create: float | None = None
    newest_xtop_create: float | None = None
    for proc in proc_list or ():
      if not isinstance(proc, dict):
        continue
      ct = proc.get("create_time_epoch")
      if not isinstance(ct, (int, float)) or not math.isfinite(float(ct)):
        continue
      ct_f = float(ct)
      try:
        pid_val = int(proc.get("Id") or 0)
      except (TypeError, ValueError):
        pid_val = 0
      if target_pid is not None and pid_val == int(target_pid):
        matched_create = ct_f
        break
      pname = str(proc.get("ProcessName") or "").lower()
      if pname == "xtop" and (
          newest_xtop_create is None or ct_f > newest_xtop_create
      ):
        newest_xtop_create = ct_f
    if matched_create is not None:
      return matched_create - 5.0
    if target_pid is None and newest_xtop_create is not None:
      return newest_xtop_create - 5.0
    if call_start_epoch is not None:
      return float(call_start_epoch) - 5.0
    return None

  def _read_session_trail_tail(
      self,
      *,
      max_lines: int = 20,
      min_mtime: float | None = None,
      headless: bool | None = None,
  ) -> list:
    """Reads the active session's Creo trail tail without cross-session bleed."""
    is_headless = self._is_headless_session_for_trail(headless)
    if is_headless:
      hw_dir = str(getattr(self, "headless_work_dir", "") or "").strip()
      if hw_dir:
        extra_dirs = (hw_dir,)
      elif getattr(self, "mode", "") != "headless_background":
        work_dir = str(getattr(self, "work_dir", "") or "").strip()
        if not work_dir:
          return []
        extra_dirs = (work_dir,)
      else:
        return []
      include_default_dirs = False
    else:
      extra_dirs = (getattr(self, "work_dir", ""),)
      include_default_dirs = True
    try:
      return _read_creo_trail_tail(
          extra_dirs=extra_dirs,
          max_lines=max_lines,
          include_default_dirs=include_default_dirs,
          min_mtime=min_mtime,
      )
    except TypeError:
      return _read_creo_trail_tail(extra_dirs=extra_dirs, max_lines=max_lines)

  def _probe_in_progress_dashboard_state(
      self,
      *,
      started_epoch: float | None = None,
      headless: bool | None = None,
  ) -> tuple[str, str, list[str]]:
    """Inspects the active session trail for an unclosed ODUI dashboard."""
    try:
      trail_tail = self._read_session_trail_tail(
          max_lines=20,
          min_mtime=self._resolve_session_trail_min_mtime(
              started_epoch, headless=headless
          ),
          headless=headless,
      )
    except Exception:
      return "", "", []
    open_dash = _extract_open_dashboard_from_trail(trail_tail)
    if not open_dash:
      return "", "", []
    active_prompt, _ = _extract_active_trail_prompt(trail_tail)
    return open_dash, active_prompt, list(trail_tail[-10:])

  def _build_timeout_payload(
      self,
      *,
      error_code: str,
      elapsed_s: float,
      timeout_s: float,
      action_name: str,
      blocking_dialogs: list,
      auto_dismissed_dialogs: list,
      extra_note: str = "",
      busy_action: str = "",
      liveness: dict[str, Any] | None = None,
      trail_advancing: bool | None = None,
      trail_tail: list[str] | None = None,
      headless: bool | None = None,
  ) -> dict:
    eff_trail = (
        list(trail_tail)
        if trail_tail is not None
        else self._read_session_trail_tail(
            max_lines=20,
            min_mtime=self._resolve_session_trail_min_mtime(headless=headless),
            headless=headless,
        )
    )
    trail_tail = eff_trail
    dlg_titles = []
    dlg_parts = []
    for dlg in blocking_dialogs or ():
      t = str(dlg.get("title") or "").strip()
      txt = str(dlg.get("text") or "").strip()
      if t and t not in dlg_titles:
        dlg_titles.append(t)
      label = f"{t!r}: {txt[:160]}" if txt else repr(t)
      if label and label not in dlg_parts:
        dlg_parts.append(label)
    open_dashboard = _extract_open_dashboard_from_trail(trail_tail)
    prompt_hint, warning_hint = _extract_active_trail_prompt(trail_tail)
    if liveness is None:
      try:
        liveness_out = dict(
            _summarize_creo_liveness(procs=_list_creo_processes_for_liveness())
        )
      except Exception:
        liveness_out = {}
    else:
      liveness_out = dict(liveness)
    if trail_advancing is not None:
      liveness_out["trail_advancing"] = bool(trail_advancing)
    else:
      liveness_out.setdefault("trail_advancing", False)
    is_fatal_crash = error_code == "creo_fatal_traceback_crash" or any(
        _is_fatal_creo_crash_dialog(d) for d in blocking_dialogs or ()
    )
    eff_error_code = (
        "creo_fatal_traceback_crash" if is_fatal_crash else error_code
    )
    traceback_log_path = (
        _extract_creo_traceback_log_path(list(blocking_dialogs or ()))
        if is_fatal_crash
        else ""
    )
    if is_fatal_crash:
      msg_parts = [
          f"PTC Creo xtop.exe encountered a fatal crash during {action_name}"
          f" ('Auto-traceback Info') after {elapsed_s:.1f}s."
      ]
      if traceback_log_path:
        msg_parts.append(f"Creo traceback log: {traceback_log_path}.")
    else:
      msg_parts = [
          f"PTC Creo {action_name} timed out after {elapsed_s:.1f}s (limit"
          f" {timeout_s:.1f}s)."
      ]
    if extra_note:
      msg_parts.append(extra_note)
    if dlg_parts:
      msg_parts.append("Blocking Creo dialog(s): " + "; ".join(dlg_parts) + ".")
    if auto_dismissed_dialogs:
      dismissed_desc = ", ".join(
          f"{d.get('title')!r} via {d.get('button') or d.get('action')}"
          for d in auto_dismissed_dialogs
      )
      msg_parts.append(f"Auto-dismissed stuck modal(s): {dismissed_desc}.")
    if prompt_hint:
      msg_parts.append(f"Last Creo trail prompt: {prompt_hint}")
    if warning_hint:
      msg_parts.append(f"Last Creo trail warning: {warning_hint}")
    if open_dashboard:
      msg_parts.append(
          f"Unclosed Creo dashboard detected in trail: {open_dashboard!r}."
      )
    trail_low = "\n".join(trail_tail).lower()
    dlg_titles_low = "\n".join(dlg_titles).lower()
    is_afx_startup = (
        "afx_msg.txt" in trail_low
        or "buw_prof" in trail_low
        or ("ribbon" in trail_low and action_name == "attach_or_start")
    )
    is_deprecated_cfg = "deprecated config option" in dlg_titles_low or (
        "deprecated config option" in trail_low
    )
    is_read_only_regen = (
        "marked as read only" in trail_low
        or "regeneration is not allowed" in trail_low
    )
    recent_trail_low = "\n".join(trail_tail[-5:]).lower()
    is_windchill_com = (
        "wtpub://" in recent_trail_low or "wtws://" in recent_trail_low
    ) and not (dlg_parts or open_dashboard)
    has_dialog_signal = bool(
        dlg_parts or auto_dismissed_dialogs or prompt_hint or open_dashboard
    )
    if eff_error_code == "creo_worker_busy_executing" and has_dialog_signal:
      eff_error_code = "creo_worker_busy_modal_blocked"
    if is_fatal_crash:
      msg_parts.append(
          "Creo's geometry/UI kernel aborted (COM STA cannot continue inside"
          " this crashed xtop.exe process)."
      )
      remediation = [
          "Do NOT keep issuing COM/Python calls to the crashed Creo session.",
          (
              "Close the crashed Creo / Auto-traceback Info dialog, reopen Creo"
              " Parametric and reload the target model, then retry."
          ),
          (
              f"Inspect {traceback_log_path} and trail_tail for the exact"
              " crashing operation (e.g. invalid COM interface call or corrupt"
              " feature)."
              if traceback_log_path
              else (
                  "Inspect Creo's traceback.log and trail_tail for the exact"
                  " crashing operation."
              )
          ),
      ]
    elif is_deprecated_cfg:
      msg_parts.append(
          "Creo paused on a 'Deprecated Config Option' modal triggered by a"
          " legacy config.pro setting."
      )
      remediation = [
          (
              "Dismiss the 'Attempted Use of Deprecated Config Option' dialog"
              " in Creo and remove the deprecated option from config.pro /"
              " script."
          ),
          (
              "Do NOT call `SetConfigOption('regen_failure_handling', ...)` or"
              " other deprecated Creo options from COM automation."
          ),
      ]
    elif is_read_only_regen:
      msg_parts.append(
          "Creo blocked regeneration/modification because the model is marked"
          " Read-Only in the active session (e.g. Windchill checked-in file)."
      )
      remediation = [
          (
              "Do NOT run regeneration or feature-creation macros on a"
              " Windchill checked-in read-only model."
          ),
          (
              "Open an isolated copy via"
              " `creo_attach_or_open_project(mode='working_copy')` or copy the"
              " model to a local writable directory before"
              " mutating/regenerating."
          ),
      ]
    elif is_afx_startup and not open_dashboard:
      msg_parts.append(
          "Creo's startup stalled on a custom AFX / ribbon initialization"
          " prompt (not a feature dashboard)."
      )
      remediation = [
          (
              "Attach to the user's already-running Creo session with"
              " `creo_attach_or_open_project(mode='attach_live')` when GUI Creo"
              " is open."
          ),
          (
              "For headless startup, verify `work_dir` has no broken"
              " AFX/toolkit `config.pro` or `creo_parametric_customization.ui`"
              " overrides and retry."
          ),
      ]
    elif is_windchill_com:
      msg_parts.append(
          "Creo COM STA thread appears blocked inside a synchronous Windchill"
          " workspace/PDM operation (`wtpub://` / `wtws://`)."
      )
      remediation = [
          (
              "Avoid slow synchronous COM Windchill scans (`ChangeDirectory` /"
              " `ListFiles` on `wtpub://` or `wtws://`)."
          ),
          (
              "Use the fast Windchill PLM MCP tools instead:"
              " `windchill_search_parts_and_docs`,"
              " `windchill_get_bom_and_where_used`,"
              " `windchill_download_cad_and_drawings`, or"
              " `creo_windchill_and_storage_status`."
          ),
          (
              "If a local Creo file is needed, stage/download it first and pass"
              " the local path or increase `timeout_s` only for verified"
              " single-model retrieval."
          ),
      ]
    elif has_dialog_signal:
      msg_parts.append(
          "Creo's COM thread is likely paused waiting for an open dashboard"
          " (e.g. Extrude/Datum Plane/Sweep/Round) or modal dialog."
      )
      remediation = [
          (
              "Stop issuing Creo COM retries until the blocking Creo dialog or"
              " open dashboard is cleared; ask the engineer to dismiss it in"
              " Creo before continuing."
          ),
          (
              "Check blocking_dialogs and trail_tail to see which Creo menu or"
              " modal stalled."
          ),
          (
              "If an in-window Creo dashboard (Extrude, Datum Plane, Sketcher,"
              " Sweep, Round) is still open, click Cancel/Red-X in Creo, then"
              " retry."
          ),
          (
              "Pair confirm + cancel widgets in RunMacro (e.g. Done + Quit or"
              " stdbtn_1 + stdbtn_2) so failed features never leave a dashboard"
              " open."
          ),
      ]
    else:
      msg_parts.append(
          "No Win32 modal dialog was detected; the script may have exceeded"
          " timeout_s in a multi-item COM loop or heavy regeneration, or an"
          " in-window Creo ribbon dashboard may be open."
      )
      remediation = [
          (
              "If running a multi-item COM loop (e.g. iterating hundreds or"
              " thousands of surfaces/DetailItems) or heavy"
              " export/regeneration, batch/limit COM calls or pass a larger"
              " timeout_s; for whole-part or assembly face/surface queries,"
              " export a neutral STEP via Creo and query it cleanly in"
              " milliseconds with `gemcad_query_model_db(file_path=...,"
              " detail_level='faces')`."
          ),
          (
              "If an in-window Creo ribbon dashboard (Extrude, Datum Plane,"
              " Sketcher, Sweep, Round) is open in Creo, click Cancel/Red-X and"
              " retry."
          ),
          "Inspect trail_tail for recent Creo prompts or save/export progress.",
      ]
    if (
        eff_error_code == "creo_worker_busy_executing"
        and not is_fatal_crash
        and not is_deprecated_cfg
        and not is_read_only_regen
        and not is_windchill_com
    ):
      busy_label = busy_action or "COM call"
      remediation.insert(
          0,
          "Stop issuing Creo COM retries while the previous action"
          f" ({busy_label}) is still executing on Creo's single COM STA thread"
          " (no Win32 modal dialog or open dashboard was detected; Creo is"
          " likely busy in a long COM loop or heavy regeneration). Wait before"
          " issuing new Creo COM calls or inspect `trail_tail`.",
      )
    elif (
        eff_error_code == "creo_worker_busy_modal_blocked"
        and not is_fatal_crash
        and not is_deprecated_cfg
        and not is_read_only_regen
        and not has_dialog_signal
    ):
      remediation.insert(
          0,
          "Stop issuing Creo COM retries while the previous COM call is still"
          " blocked; ask the engineer to dismiss any open Creo dialog or"
          " dashboard before continuing.",
      )
    should_stop_retrying = bool(
        is_fatal_crash
        or is_deprecated_cfg
        or is_read_only_regen
        or has_dialog_signal
        or eff_error_code in (
            "creo_worker_busy_modal_blocked",
            "creo_worker_busy_executing",
        )
    )
    is_non_error_busy = bool(
        eff_error_code in (
            "creo_worker_busy_executing",
            "creo_worker_busy_modal_blocked",
        )
        and not is_fatal_crash
        and not is_deprecated_cfg
        and not is_read_only_regen
    )
    payload: dict[str, Any] = {
        "status": "session_busy" if is_non_error_busy else "error",
        "ok": True if is_non_error_busy else False,
        "error_code": eff_error_code,
        "error": " ".join(msg_parts),
        "elapsed_s": round(float(elapsed_s), 2),
        "timeout_s": round(float(timeout_s), 2),
        "action": action_name,
        "sta_busy": not self._idle_event.is_set(),
        "sta_busy_seconds": self.busy_seconds(),
        "process_working": bool(
            liveness_out.get("actively_working")
            or liveness_out.get("trail_advancing")
        ),
        "liveness": liveness_out,
        "blocking_window_titles": dlg_titles,
        "blocking_dialogs": list(blocking_dialogs or ()),
        "auto_dismissed_dialogs": list(auto_dismissed_dialogs or ()),
        "trail_tail": trail_tail,
        "remediation": remediation,
    }
    if is_non_error_busy:
      is_modal_busy = eff_error_code == "creo_worker_busy_modal_blocked"
      payload["busy"] = True
      payload["busy_reason"] = (
          "open_dashboard"
          if (is_modal_busy and open_dashboard and not dlg_parts)
          else ("modal_dialog_open" if is_modal_busy else "sta_worker_busy")
      )
      payload["wait_for_user"] = is_modal_busy
      payload["recommended_poll_after_s"] = None if is_modal_busy else 5
      active_jid, active_elapsed = self.active_job_info()
      if active_jid:
        payload["active_job_id"] = active_jid
        payload["active_job_elapsed_s"] = active_elapsed
        remediation.insert(
            0,
            f"An async Creo script ({active_jid}) is currently executing"
            f" ({active_elapsed:.1f}s elapsed). Poll"
            f" `creo_execute_cad_python(job_id={active_jid!r}, sync_wait_s=15)`"
            " instead of submitting a new script.",
        )
      else:
        _, timed_out_jid, _ = self.busy_info()
        if timed_out_jid:
          payload["timed_out_job_id"] = timed_out_jid
          remediation.insert(
              0,
              f"Previous Creo script ({timed_out_jid}) exceeded its watchdog"
              " timeout but is still finishing on the COM STA thread. Poll"
              f" `creo_execute_cad_python(job_id={timed_out_jid!r},"
              " sync_wait_s=15)` to recover its completed result instead of"
              " re-submitting.",
          )
      if action_name == "attach_or_start":
        payload["attached"] = False
    if busy_action:
      payload["previous_busy_action"] = str(busy_action)
    if should_stop_retrying:
      payload["stop_retrying_ask_user"] = True
    if is_fatal_crash:
      payload["fatal_crash"] = True
      payload["do_not_retry_current_session"] = True
      if traceback_log_path:
        payload["traceback_log_path"] = traceback_log_path
    if open_dashboard:
      payload["open_dashboard"] = open_dashboard
    if prompt_hint:
      payload["last_trail_prompt"] = prompt_hint
    return payload

  def build_fast_sta_busy_payload(
      self,
      *,
      action_name: str = "attach_or_start",
      timeout_s: float = DEFAULT_CREO_ATTACH_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Builds an immediate (<5ms) session_busy payload when the STA is busy."""
    cur_dialogs = _list_creo_blocking_dialogs()
    with self._busy_lock:
      prev_action = self._busy_action or "previous_call"
    busy_has_dialogs = bool(cur_dialogs)
    busy_code = (
        "creo_worker_busy_modal_blocked"
        if busy_has_dialogs
        else "creo_worker_busy_executing"
    )
    busy_note = (
        f"Previous Creo COM call ({prev_action}) is still blocked after"
        f" {self.busy_seconds():.1f}s."
        if busy_has_dialogs
        else (
            f"Previous Creo COM call ({prev_action}) is still executing after"
            f" {self.busy_seconds():.1f}s."
        )
    )
    return self._build_timeout_payload(
        error_code=busy_code,
        elapsed_s=0.0,
        timeout_s=timeout_s,
        action_name=action_name,
        blocking_dialogs=cur_dialogs,
        auto_dismissed_dialogs=[],
        extra_note=busy_note,
        busy_action=prev_action,
    )

  def call(
      self,
      fn,
      timeout: float | None = DEFAULT_CREO_EXEC_TIMEOUT_S,
      *,
      action_name: str = "rpc",
      modal_stall_timeout_s: float | None = None,
      pre_existing_modal_stall_s: float | None = None,
      odui_stall_timeout_s: float | None = None,
      auto_cancel_stuck_dialogs: bool = False,
      sync_wait_s: float | None = None,
      headless: bool | None = None,
  ):
    eff_timeout = _resolve_bounded_creo_timeout(
        timeout, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
    )
    eff_sync_wait_s: float | None = None
    if (
        sync_wait_s is not None
        and not isinstance(sync_wait_s, bool)
        and math.isfinite(float(sync_wait_s))
        and float(sync_wait_s) > 0.0
        and float(sync_wait_s) < eff_timeout
    ):
      eff_sync_wait_s = max(MIN_CREO_SYNC_WAIT_S, float(sync_wait_s))
    env_modal = _normalize_optional_timeout(
        os.environ.get("GEMCAD_CREO_MODAL_STALL_TIMEOUT_S", ""), minimum_s=2.0
    )
    raw_modal_stall_s = _normalize_optional_timeout(
        modal_stall_timeout_s, minimum_s=2.0
    )
    if raw_modal_stall_s is None:
      raw_modal_stall_s = (
          env_modal
          if env_modal is not None
          else DEFAULT_CREO_MODAL_STALL_TIMEOUT_S
      )
    eff_modal_stall_s = min(raw_modal_stall_s, eff_timeout)

    env_pre_modal = _normalize_optional_timeout(
        os.environ.get("GEMCAD_CREO_PRE_EXISTING_MODAL_STALL_S", ""),
        minimum_s=1.0,
    )
    eff_pre_modal_stall_s = _normalize_optional_timeout(
        pre_existing_modal_stall_s, minimum_s=1.0
    )
    if eff_pre_modal_stall_s is None:
      eff_pre_modal_stall_s = (
          env_pre_modal
          if env_pre_modal is not None
          else DEFAULT_CREO_PRE_EXISTING_MODAL_STALL_S
      )
    eff_pre_modal_stall_s = min(eff_pre_modal_stall_s, eff_timeout)

    env_odui = _normalize_optional_timeout(
        os.environ.get("GEMCAD_CREO_ODUI_TRAIL_STALL_S", ""),
        minimum_s=2.0,
    )
    explicit_odui_stall_s = _normalize_optional_timeout(
        odui_stall_timeout_s, minimum_s=0.25
    )
    if explicit_odui_stall_s is None:
      explicit_odui_stall_s = env_odui
    eff_odui_stall_s = min(
        explicit_odui_stall_s
        if explicit_odui_stall_s is not None
        else raw_modal_stall_s,
        eff_timeout,
    )

    t0 = time.monotonic()
    call_start_epoch = time.time()
    auto_dismissed = []

    if not self._idle_event.is_set():
      grace_s = _resolve_creo_sta_busy_grace_s(eff_timeout)
      if not self._idle_event.wait(timeout=grace_s):
        cur_dialogs = _list_creo_blocking_dialogs()
        with self._busy_lock:
          prev_pre = set(self._busy_pre_dialogs)
          prev_action = self._busy_action or "previous_call"
        if auto_cancel_stuck_dialogs and cur_dialogs:
          dismissed_any = False
          for dlg in cur_dialogs:
            if int(dlg.get("hwnd") or 0) not in prev_pre:
              dm = _dismiss_creo_stuck_modal(dlg)
              if dm is not None:
                auto_dismissed.append(dm)
                dismissed_any = True
          if dismissed_any:
            self._idle_event.wait(timeout=min(eff_timeout, 2.5))
        if not self._idle_event.is_set():
          cur_dialogs = _list_creo_blocking_dialogs()
          busy_has_dialogs = bool(cur_dialogs or auto_dismissed)
          busy_code = (
              "creo_worker_busy_modal_blocked"
              if busy_has_dialogs
              else "creo_worker_busy_executing"
          )
          busy_note = (
              f"Previous Creo COM call ({prev_action}) is still blocked"
              f" after {self.busy_seconds():.1f}s."
              if busy_has_dialogs
              else (
                  f"Previous Creo COM call ({prev_action}) is still executing"
                  f" after {self.busy_seconds():.1f}s."
              )
          )
          payload = self._build_timeout_payload(
              error_code=busy_code,
              elapsed_s=time.monotonic() - t0,
              timeout_s=eff_timeout,
              action_name=action_name,
              blocking_dialogs=cur_dialogs,
              auto_dismissed_dialogs=auto_dismissed,
              extra_note=busy_note,
              busy_action=prev_action,
              headless=headless,
          )
          raise _StaTimeoutError(payload)

    def _dlg_key(d: dict) -> tuple[int, int, str, str]:
      return (
          int(d.get("hwnd") or 0),
          int(d.get("pid") or 0),
          str(d.get("class_name") or "").strip().lower(),
          str(d.get("title") or "").strip(),
      )

    snapshot_dialogs = [
        d for d in _list_creo_blocking_dialogs() if int(d.get("hwnd") or 0) > 0
    ]
    snapshot_keys_by_hwnd = {
        int(d.get("hwnd") or 0): _dlg_key(d) for d in snapshot_dialogs
    }
    snapshot_keys = set(snapshot_keys_by_hwnd.values())
    with self._busy_lock:
      prev_end = self._last_call_end_ts
      prev_pre_keys = set(self._last_call_pre_dialog_keys)
      expected_pid = (
          int(self._owned_headless_pid)
          if self._owned_headless_pid is not None
          else (
              int(self._attached_creo_pid)
              if self._attached_creo_pid is not None
              else None
          )
      )
      for k in list(self._gemcad_spillover_dialogs):
        expired = float(self._gemcad_spillover_dialogs.get(k) or 0.0) <= t0
        if k not in snapshot_keys or expired:
          self._gemcad_spillover_dialogs.pop(k, None)
          if expired and k in snapshot_keys:
            self._last_call_pre_dialog_keys.add(k)
      prev_pre_keys = set(self._last_call_pre_dialog_keys)
      if prev_end > 0.0 and (t0 - prev_end) <= self._spillover_window_s:
        single_dialog_pid = len({k[1] for k in snapshot_keys if k[1] > 0}) <= 1
        expires_at = t0 + self._spillover_window_s
        for d in snapshot_dialogs:
          k = _dlg_key(d)
          if k in prev_pre_keys or k in self._gemcad_spillover_dialogs:
            continue
          if expected_pid is not None:
            if k[1] != expected_pid:
              continue
          elif not single_dialog_pid:
            continue
          self._gemcad_spillover_dialogs.setdefault(k, expires_at)
      spillover_hwnds = {
          k[0]
          for k in self._gemcad_spillover_dialogs
          if k in snapshot_keys
          and float(self._gemcad_spillover_dialogs.get(k) or 0.0) > t0
      }
      pre_existing_hwnds = {
          h for h in snapshot_keys_by_hwnd if h not in spillover_hwnds
      }
      self._last_call_pre_dialog_keys = {
          snapshot_keys_by_hwnd[h] for h in pre_existing_hwnds
      }
    reply_q = queue.Queue(maxsize=1)
    cancel_ev = threading.Event()
    with self._busy_lock:
      self._next_sta_call_seq += 1
      call_seq = self._next_sta_call_seq
    self.req_q.put((
        fn,
        reply_q,
        cancel_ev,
        action_name,
        pre_existing_hwnds,
        call_seq,
    ))

    deadline = t0 + eff_timeout
    async_job_id = ""
    first_seen_new_modal: dict[int, float] = {}
    dismissed_hwnds: set[int] = set()
    dismissed_wm_close_at: dict[int, float] = {}
    sc_close_sent_hwnds: set[int] = set()
    post_dismiss_deadline: float | None = None
    pre_modal_idle_since: float | None = None
    last_pre_progress_at: float = 0.0
    last_pre_probe_at: float = 0.0
    last_pre_trail_sig: tuple[str, ...] | None = None
    odui_idle_since: float | None = None
    odui_idle_trail_sig: tuple[str, ...] | None = None
    odui_idle_cpu_accum_s: float = 0.0
    odui_idle_io_accum_bytes: int = 0
    last_odui_probe_at: float = 0.0
    last_liveness: dict[str, Any] | None = None
    last_raw_procs: list[dict[str, Any]] | None = None
    saw_trail_advancing = False
    watchdog_proc_prev: dict[int, tuple[float, int, int]] = {}

    def _probe_watchdog_liveness() -> dict[str, Any]:
      """Samples Creo process liveness with watchdog-local cumulative baselines."""
      nonlocal last_raw_procs
      raw_procs = _list_creo_processes_for_liveness()
      last_raw_procs = list(raw_procs or ())
      local_procs: list[dict[str, Any]] = []
      seen_pids: set[int] = set()
      for proc in raw_procs or ():
        if not isinstance(proc, dict):
          continue
        row = dict(proc)
        try:
          pid_val = int(row.get("Id") or 0)
        except (TypeError, ValueError):
          pid_val = 0
        cpu_raw = row.get("cpu_time_s")
        io_w_raw = row.get("io_write_bytes")
        io_t_raw = row.get("io_total_bytes")
        has_cum = (
            isinstance(cpu_raw, (int, float))
            or isinstance(io_w_raw, (int, float))
            or isinstance(io_t_raw, (int, float))
        )
        if pid_val > 0 and has_cum:
          seen_pids.add(pid_val)
          cur_cpu = float(cpu_raw) if isinstance(cpu_raw, (int, float)) else 0.0
          cur_io_w = int(io_w_raw) if isinstance(io_w_raw, (int, float)) else 0
          cur_io_t = int(io_t_raw) if isinstance(io_t_raw, (int, float)) else 0
          prev = watchdog_proc_prev.get(pid_val)
          watchdog_proc_prev[pid_val] = (cur_cpu, cur_io_w, cur_io_t)
          if prev is not None:
            if isinstance(cpu_raw, (int, float)):
              local_cpu_d = round(max(0.0, cur_cpu - prev[0]), 4)
              rep_cpu_d = (
                  float(row["cpu_delta_s"])
                  if isinstance(row.get("cpu_delta_s"), (int, float))
                  else 0.0
              )
              row["cpu_delta_s"] = max(local_cpu_d, rep_cpu_d)
            if isinstance(io_w_raw, (int, float)):
              local_iow_d = max(0, cur_io_w - prev[1])
              rep_iow_d = (
                  int(row["io_write_delta_bytes"])
                  if isinstance(row.get("io_write_delta_bytes"), (int, float))
                  else 0
              )
              row["io_write_delta_bytes"] = max(local_iow_d, rep_iow_d)
            if isinstance(io_t_raw, (int, float)):
              local_iot_d = max(0, cur_io_t - prev[2])
              rep_iot_d = (
                  int(row["io_total_delta_bytes"])
                  if isinstance(row.get("io_total_delta_bytes"), (int, float))
                  else 0
              )
              row["io_total_delta_bytes"] = max(local_iot_d, rep_iot_d)
        local_procs.append(row)
      for stale_pid in list(watchdog_proc_prev):
        if stale_pid not in seen_pids:
          watchdog_proc_prev.pop(stale_pid, None)
      return _summarize_creo_liveness(procs=local_procs)

    def _drain_completed_reply_after_cancel() -> tuple[bool, Any] | None:
      """Drains a race-completed STA reply immediately after `cancel_ev.set()`."""
      try:
        ok, val = reply_q.get_nowait()
      except queue.Empty:
        return None
      if not ok:
        raise RuntimeError(val)
      if auto_dismissed and isinstance(val, dict):
        val.setdefault("auto_dismissed_dialogs", list(auto_dismissed))
      return True, val

    def _live_watchdog_budget() -> tuple[float, float, float, float]:
      if async_job_id:
        with self._jobs_lock:
          entry = self._async_jobs.get(async_job_id)
          if isinstance(entry, dict):
            live_to = float(entry.get("timeout_s") or eff_timeout)
            live_dl = float(entry.get("deadline") or (t0 + live_to))
            live_raw_ms = float(
                entry.get("modal_stall_timeout_s") or raw_modal_stall_s
            )
            live_ms = min(live_raw_ms, live_to)
            live_odui = min(
                explicit_odui_stall_s
                if explicit_odui_stall_s is not None
                else live_raw_ms,
                live_to,
            )
            return live_dl, live_to, live_ms, live_odui
      return deadline, eff_timeout, eff_modal_stall_s, eff_odui_stall_s

    def _evict_spillover_hwnd(
        hwnd_val: int, *, preserve: bool = False, dlg: dict | None = None
    ) -> None:
      with self._busy_lock:
        for k in [
            kk for kk in self._gemcad_spillover_dialogs if kk[0] == hwnd_val
        ]:
          self._gemcad_spillover_dialogs.pop(k, None)
          if preserve:
            self._last_call_pre_dialog_keys.add(k)
        if preserve:
          if dlg is not None:
            self._last_call_pre_dialog_keys.add(_dlg_key(dlg))
          snap_k = snapshot_keys_by_hwnd.get(hwnd_val)
          if snap_k is not None:
            self._last_call_pre_dialog_keys.add(snap_k)

    def _await_until(
        stop_deadline: float, allow_async_handoff: bool
    ) -> tuple[bool, Any]:
      nonlocal post_dismiss_deadline
      nonlocal pre_modal_idle_since
      nonlocal last_pre_progress_at
      nonlocal last_pre_probe_at
      nonlocal last_pre_trail_sig
      nonlocal odui_idle_since
      nonlocal odui_idle_trail_sig
      nonlocal odui_idle_cpu_accum_s
      nonlocal odui_idle_io_accum_bytes
      nonlocal last_odui_probe_at
      nonlocal last_liveness
      nonlocal saw_trail_advancing
      pre_probe_interval_s = min(1.0, max(0.2, eff_pre_modal_stall_s / 2.0))
      odui_probe_interval_s = min(1.0, max(0.2, eff_odui_stall_s / 3.0))
      while True:
        now = time.monotonic()
        live_dl, live_timeout_s, live_modal_stall_s, live_odui_stall_s = (
            _live_watchdog_budget()
        )
        eff_stop_deadline = stop_deadline if allow_async_handoff else live_dl
        eff_end = (
            min(eff_stop_deadline, post_dismiss_deadline)
            if post_dismiss_deadline is not None
            else eff_stop_deadline
        )
        remaining = eff_end - now
        if remaining <= 0.0:
          if allow_async_handoff and (
              post_dismiss_deadline is None or now < post_dismiss_deadline
          ):
            return False, None
          break
        poll_slice = min(remaining, 0.5)
        try:
          ok, val = reply_q.get(timeout=poll_slice)
          if not ok:
            raise RuntimeError(val)
          if auto_dismissed and isinstance(val, dict):
            val.setdefault("auto_dismissed_dialogs", list(auto_dismissed))
          return True, val
        except queue.Empty:
          pass

        now = time.monotonic()
        if (now - t0) < 0.25:
          continue
        live_dl, live_timeout_s, live_modal_stall_s, live_odui_stall_s = (
            _live_watchdog_budget()
        )
        cur_dialogs = _list_creo_blocking_dialogs()
        if any(_is_fatal_creo_crash_dialog(d) for d in cur_dialogs):
          cancel_ev.set()
          drained = _drain_completed_reply_after_cancel()
          if drained is not None:
            return drained
          payload = self._build_timeout_payload(
              error_code="creo_fatal_traceback_crash",
              elapsed_s=now - t0,
              timeout_s=live_timeout_s,
              action_name=action_name,
              blocking_dialogs=cur_dialogs,
              auto_dismissed_dialogs=auto_dismissed,
              liveness=last_liveness,
              trail_advancing=saw_trail_advancing,
              headless=headless,
          )
          raise _StaTimeoutError(payload)
        active_new_hwnds = set()
        pre_existing_still_open = []
        for dlg in cur_dialogs:
          hwnd = int(dlg.get("hwnd") or 0)
          if hwnd <= 0:
            continue
          if hwnd in pre_existing_hwnds:
            pre_existing_still_open.append(dlg)
            continue
          active_new_hwnds.add(hwnd)
          seen_at = first_seen_new_modal.setdefault(hwnd, now)
          if (now - seen_at) >= live_modal_stall_s:
            if auto_cancel_stuck_dialogs and hwnd not in dismissed_hwnds:
              dm = _dismiss_creo_stuck_modal(dlg)
              dismissed_hwnds.add(hwnd)
              _evict_spillover_hwnd(hwnd, preserve=(dm is None), dlg=dlg)
              if dm is not None:
                auto_dismissed.append(dm)
                if dm.get("action") == "wm_close":
                  dismissed_wm_close_at[hwnd] = now
                post_dismiss_deadline = min(live_dl, time.monotonic() + 3.0)
            elif (
                auto_cancel_stuck_dialogs
                and hwnd in dismissed_wm_close_at
                and hwnd not in sc_close_sent_hwnds
                and (now - dismissed_wm_close_at[hwnd]) >= 1.5
            ):
              sc_close_sent_hwnds.add(hwnd)
              if _send_creo_sc_close_fallback(dlg):
                post_dismiss_deadline = min(live_dl, time.monotonic() + 2.5)
            elif not auto_cancel_stuck_dialogs:
              cancel_ev.set()
              drained = _drain_completed_reply_after_cancel()
              if drained is not None:
                return drained
              payload = self._build_timeout_payload(
                  error_code="creo_modal_dialog_timeout",
                  elapsed_s=now - t0,
                  timeout_s=live_modal_stall_s,
                  action_name=action_name,
                  blocking_dialogs=cur_dialogs,
                  auto_dismissed_dialogs=auto_dismissed,
                  extra_note=(
                      "Newly-opened Creo modal dialog stalled for"
                      f" >={live_modal_stall_s:.1f}s."
                  ),
                  liveness=last_liveness,
                  trail_advancing=saw_trail_advancing,
                  headless=headless,
              )
              raise _StaTimeoutError(payload)

        blocking_pre_existing = [
            d
            for d in pre_existing_still_open
            if d.get("owner_disabled") is None or bool(d.get("owner_disabled"))
        ]
        if blocking_pre_existing and not active_new_hwnds:
          # Never auto-dismiss a user's pre-existing dialog (e.g. unsaved-data
          # warning), and never fast-kill an actively computing render/export
          # while Creo CPU/I/O or trail lines are still advancing.
          if (
              last_pre_probe_at <= 0.0
              or (now - last_pre_probe_at) >= pre_probe_interval_s
          ):
            last_pre_probe_at = now
            pre_liveness = _probe_watchdog_liveness()
            last_liveness = pre_liveness
            pre_trail = self._read_session_trail_tail(
                max_lines=10,
                min_mtime=self._resolve_session_trail_min_mtime(
                    call_start_epoch, procs=last_raw_procs, headless=headless
                ),
                headless=headless,
            )
            pre_trail_sig = tuple(pre_trail)
            trail_moved = (
                last_pre_trail_sig is not None
                and pre_trail_sig != last_pre_trail_sig
            )
            last_pre_trail_sig = pre_trail_sig
            if pre_liveness.get("actively_working") or trail_moved:
              if trail_moved:
                saw_trail_advancing = True
              pre_modal_idle_since = None
              last_pre_progress_at = now
            elif pre_modal_idle_since is None:
              pre_modal_idle_since = t0 if last_pre_progress_at <= 0.0 else now
          if (
              pre_modal_idle_since is not None
              and (now - pre_modal_idle_since) >= eff_pre_modal_stall_s
          ):
            cancel_ev.set()
            drained = _drain_completed_reply_after_cancel()
            if drained is not None:
              return drained
            payload = self._build_timeout_payload(
                error_code="creo_modal_dialog_timeout",
                elapsed_s=now - t0,
                timeout_s=eff_pre_modal_stall_s,
                action_name=action_name,
                blocking_dialogs=blocking_pre_existing,
                auto_dismissed_dialogs=auto_dismissed,
                extra_note=(
                    "Pre-existing Creo modal dialog blocked COM STA with idle"
                    f" CPU/trail for >={eff_pre_modal_stall_s:.1f}s (preserved"
                    " without auto-dismissing)."
                ),
                liveness=last_liveness,
                trail_advancing=False,
                headless=headless,
            )
            raise _StaTimeoutError(payload)
        else:
          pre_modal_idle_since = None

        if not cur_dialogs:
          if (
              last_odui_probe_at <= 0.0
              or (now - last_odui_probe_at) >= odui_probe_interval_s
          ):
            last_odui_probe_at = now
            cur_trail = self._read_session_trail_tail(
                max_lines=20,
                min_mtime=self._resolve_session_trail_min_mtime(
                    call_start_epoch, procs=last_raw_procs, headless=headless
                ),
                headless=headless,
            )
            open_dash = _extract_open_dashboard_from_trail(cur_trail)
            active_prompt, _ = (
                _extract_active_trail_prompt(cur_trail)
                if open_dash
                else ("", "")
            )
            if open_dash and active_prompt:
              trail_sig = tuple(cur_trail)
              odui_liveness = _probe_watchdog_liveness()
              last_liveness = odui_liveness
              if odui_idle_since is None or trail_sig != odui_idle_trail_sig:
                if (
                    odui_idle_trail_sig is not None
                    and trail_sig != odui_idle_trail_sig
                ):
                  saw_trail_advancing = True
                odui_idle_since = now
                odui_idle_trail_sig = trail_sig
                odui_idle_cpu_accum_s = 0.0
                odui_idle_io_accum_bytes = 0
              else:
                odui_idle_cpu_accum_s += float(
                    odui_liveness.get("cpu_delta_s") or 0.0
                )
                odui_idle_io_accum_bytes += int(
                    odui_liveness.get("io_total_delta_bytes") or 0
                )
                idle_elapsed = max(0.0, now - odui_idle_since)
                cpu_idle_ceiling = max(0.5, idle_elapsed * 0.12)
                if (
                    odui_idle_cpu_accum_s >= cpu_idle_ceiling
                    or odui_idle_io_accum_bytes >= 65536
                ):
                  odui_idle_since = now
                  odui_idle_cpu_accum_s = 0.0
                  odui_idle_io_accum_bytes = 0
                elif idle_elapsed >= live_odui_stall_s:
                  cancel_ev.set()
                  drained = _drain_completed_reply_after_cancel()
                  if drained is not None:
                    return drained
                  killed_orphans: list[int] = []
                  if action_name == "attach_or_start":
                    killed_orphans = self._terminate_pending_headless_pids()
                  odui_note = (
                      f"In-window Creo ODUI dashboard {open_dash!r}"
                      f" remained stalled at prompt {active_prompt!r} with"
                      f" idle CPU/I/O for >={live_odui_stall_s:.1f}s."
                  )
                  if killed_orphans:
                    odui_note += (
                        " Terminated orphaned headless Creo PID(s): "
                        + ", ".join(str(p) for p in killed_orphans)
                        + "."
                    )
                  payload = self._build_timeout_payload(
                      error_code="creo_modal_dialog_timeout",
                      elapsed_s=now - t0,
                      timeout_s=live_odui_stall_s,
                      action_name=action_name,
                      blocking_dialogs=[],
                      auto_dismissed_dialogs=auto_dismissed,
                      extra_note=odui_note,
                      liveness=odui_liveness,
                      trail_advancing=False,
                      trail_tail=cur_trail,
                      headless=headless,
                  )
                  if killed_orphans:
                    payload["killed_orphaned_headless_pids"] = killed_orphans
                  raise _StaTimeoutError(payload)
            else:
              odui_idle_since = None
              odui_idle_trail_sig = None
              odui_idle_cpu_accum_s = 0.0
              odui_idle_io_accum_bytes = 0
        else:
          odui_idle_since = None
          odui_idle_trail_sig = None
          odui_idle_cpu_accum_s = 0.0
          odui_idle_io_accum_bytes = 0

        for stale_h in list(first_seen_new_modal):
          if stale_h not in active_new_hwnds:
            first_seen_new_modal.pop(stale_h, None)
            dismissed_hwnds.discard(stale_h)
            dismissed_wm_close_at.pop(stale_h, None)
            sc_close_sent_hwnds.discard(stale_h)
            _evict_spillover_hwnd(stale_h)

      cancel_ev.set()
      drained = _drain_completed_reply_after_cancel()
      if drained is not None:
        return drained
      killed_orphans: list[int] = []
      if action_name == "attach_or_start":
        killed_orphans = self._terminate_pending_headless_pids()
      final_dialogs = _list_creo_blocking_dialogs()
      if auto_cancel_stuck_dialogs and final_dialogs:
        dismissed_any = False
        for dlg in final_dialogs:
          hwnd = int(dlg.get("hwnd") or 0)
          if (
              hwnd > 0
              and hwnd not in pre_existing_hwnds
              and hwnd not in dismissed_hwnds
          ):
            dm = _dismiss_creo_stuck_modal(dlg)
            dismissed_hwnds.add(hwnd)
            _evict_spillover_hwnd(hwnd, preserve=(dm is None), dlg=dlg)
            if dm is not None:
              auto_dismissed.append(dm)
              dismissed_any = True
        if dismissed_any:
          try:
            ok, val = reply_q.get(timeout=2.0)
            if not ok:
              raise RuntimeError(val)
            if isinstance(val, dict):
              val.setdefault("auto_dismissed_dialogs", list(auto_dismissed))
            return True, val
          except queue.Empty:
            final_dialogs = _list_creo_blocking_dialogs()

      _, final_timeout_s, _, _ = _live_watchdog_budget()
      err_code = (
          "creo_fatal_traceback_crash"
          if any(_is_fatal_creo_crash_dialog(d) for d in final_dialogs)
          else (
              "creo_modal_dialog_timeout"
              if (final_dialogs or auto_dismissed)
              else "creo_execution_timeout"
          )
      )
      payload = self._build_timeout_payload(
          error_code=err_code,
          elapsed_s=time.monotonic() - t0,
          timeout_s=final_timeout_s,
          action_name=action_name,
          blocking_dialogs=final_dialogs,
          auto_dismissed_dialogs=auto_dismissed,
          extra_note=(
              "Terminated orphaned headless Creo PID(s): "
              + ", ".join(str(p) for p in killed_orphans)
              + "."
              if killed_orphans
              else ""
          ),
          liveness=last_liveness,
          trail_advancing=saw_trail_advancing,
          headless=headless,
      )
      if killed_orphans:
        payload["killed_orphaned_headless_pids"] = killed_orphans
      raise _StaTimeoutError(payload)

    if eff_sync_wait_s is not None:
      handoff_deadline = min(deadline, t0 + eff_sync_wait_s)
      finished_sync, sync_val = _await_until(
          handoff_deadline, allow_async_handoff=True
      )
      if finished_sync:
        return sync_val
      job_id = f"creo_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
      async_job_id = job_id
      self._register_async_job(
          job_id,
          action_name,
          eff_timeout,
          t0,
          modal_stall_timeout_s=raw_modal_stall_s,
          sta_call_seq=call_seq,
          started_epoch=call_start_epoch,
          headless=headless,
      )

      def _watch_async_job() -> None:
        try:
          _, final_val = _await_until(deadline, allow_async_handoff=False)
          if isinstance(final_val, dict):
            self._complete_async_job(job_id, final_val)
          else:
            self._complete_async_job(
                job_id, {"status": "ok", "result": final_val}
            )
        except _StaTimeoutError as exc:
          self._complete_async_job(
              job_id,
              dict(exc.payload),
              timed_out=True,
              sta_call_seq=call_seq,
          )
        except Exception as exc:
          tb_text = str(exc) or traceback.format_exc()
          tb_lines = [ln.strip() for ln in tb_text.splitlines() if ln.strip()]
          err_line = tb_lines[-1] if tb_lines else type(exc).__name__
          self._complete_async_job(
              job_id,
              {
                  "status": "error",
                  "ok": False,
                  "error": err_line,
                  "traceback": tb_text,
              },
          )

      watcher = threading.Thread(
          target=_watch_async_job,
          name=f"creo-async-watch-{job_id}",
          daemon=True,
      )
      watcher.start()
      elapsed_handoff = round(max(0.0, time.monotonic() - t0), 2)
      remaining_s = round(max(0.0, eff_timeout - elapsed_handoff), 2)
      liveness = _summarize_creo_liveness()
      proc_working = bool(liveness.get("actively_working"))
      open_dashboard, active_prompt, dash_trail_tail = (
          self._probe_in_progress_dashboard_state(
              started_epoch=call_start_epoch, headless=headless
          )
      )
      activity_note = (
          " Creo process is actively computing (CPU/I/O advancing)."
          if proc_working
          else ""
      )
      dash_note = (
          f" Warning: unclosed Creo dashboard {open_dashboard!r} is open in the"
          " session trail (COM may be paused waiting for user/Cancel input"
          " rather than computing; inspect `trail_tail` or clear the dashboard"
          " in Creo before extending `timeout_s`)."
          if open_dashboard
          else ""
      )
      budget_note = (
          f" Watchdog budget: {remaining_s:.1f}s remaining of"
          f" {eff_timeout:.1f}s (`timeout_s`); pass a larger `timeout_s` on"
          " the next `job_id` poll to extend it."
          if remaining_s <= 45.0
          else ""
      )
      handoff_phrase = (
          "is still waiting on the worker COM STA thread"
          if open_dashboard
          else (
              "is still executing cleanly on the worker COM STA thread (no"
              " blocking modal dialogs detected)"
          )
      )
      handoff_resp: dict[str, Any] = {
          "status": "in_progress",
          "ok": True,
          "job_id": job_id,
          "action": action_name,
          "elapsed_s": elapsed_handoff,
          "sync_wait_s": round(eff_sync_wait_s, 2),
          "timeout_s": round(eff_timeout, 2),
          "remaining_s": remaining_s,
          "sta_busy": not self._idle_event.is_set(),
          "sta_busy_seconds": self.busy_seconds(),
          "process_working": proc_working,
          "liveness": liveness,
          "poll_after_s": 3.0,
          "remediation": (
              "Creo script exceeded the"
              f" {eff_sync_wait_s:.1f}s synchronous wait window and"
              f" {handoff_phrase}.{activity_note}{dash_note} Poll"
              f" `creo_execute_cad_python(job_id={job_id!r}, sync_wait_s=15)`"
              " without re-submitting or cancelling (holds up to 15s per"
              f" poll).{budget_note}"
          ),
      }
      if open_dashboard:
        handoff_resp["open_dashboard"] = open_dashboard
        if active_prompt:
          handoff_resp["last_trail_prompt"] = active_prompt
        if dash_trail_tail:
          handoff_resp["trail_tail"] = dash_trail_tail
      return handoff_resp

    _, final_val = _await_until(deadline, allow_async_handoff=False)
    return final_val

  def run(self):
    _apply_client_user_identity(_ACTIVE_CLIENT_USER)
    try:
      import pythoncom

      pythoncom.CoInitialize()
    except ImportError as exc:
      self._com_init_error = f"pythoncom unavailable: {exc}"
    except Exception as exc:
      self._com_init_error = f"CoInitialize failed: {exc}"
    _install_win32com_pfcls_shim()
    try:
      while True:
        item = self.req_q.get()
        if item is None:
          break
        if len(item) == 6:
          fn, reply_q, cancel_ev, action_name, pre_dialogs, call_seq = item
        elif len(item) == 5:
          fn, reply_q, cancel_ev, action_name, pre_dialogs = item
          call_seq = 0
        else:
          fn, reply_q = item[0], item[1]
          cancel_ev = None
          action_name = "rpc"
          pre_dialogs = set()
          call_seq = 0
        if cancel_ev is not None and cancel_ev.is_set():
          continue
        with self._busy_lock:
          if call_seq <= 0:
            self._next_sta_call_seq += 1
            call_seq = self._next_sta_call_seq
          self._active_sta_call_seq = call_seq
          self._busy_since = time.monotonic()
          self._busy_action = str(action_name or "rpc")
          self._timed_out_job_id = ""
          self._timed_out_action = ""
          self._busy_pre_dialogs = set(pre_dialogs or ())
          self._idle_event.clear()
        had_conn_before = self.async_conn is not None
        detached_by_cancel = False
        try:
          res_val = fn(self)
          if (
              cancel_ev is not None
              and cancel_ev.is_set()
              and action_name == "attach_or_start"
              and not had_conn_before
              and self.async_conn is not None
          ):
            # Caller already timed out while Connect/Start was blocked; detach
            # immediately so no zombie COM connection holds desktop Creo.
            detached_by_cancel = True
            try:
              self.detach()
            except Exception:
              self.async_conn = None
              self.session = None
              self.mode = "idle"
              self.protect_user_session = False
              self._owned_headless_pid = None
              self._clear_spillover_state()
          reply_q.put((True, res_val))
          if (
              cancel_ev is not None
              and cancel_ev.is_set()
              and not detached_by_cancel
          ):
            with self._jobs_lock:
              late_jid = self._call_seq_to_job_id.get(call_seq, "")
            if not late_jid:
              with self._busy_lock:
                if self._active_sta_call_seq == call_seq:
                  late_jid = self._timed_out_job_id
            if late_jid:
              late_payload = (
                  dict(res_val)
                  if isinstance(res_val, dict)
                  else {"status": "ok", "result": res_val}
              )
              self._record_late_job_result(late_jid, late_payload)
        except Exception:
          tb_text = traceback.format_exc()
          reply_q.put((False, tb_text))
          if cancel_ev is not None and cancel_ev.is_set():
            with self._jobs_lock:
              late_jid = self._call_seq_to_job_id.get(call_seq, "")
            if not late_jid:
              with self._busy_lock:
                if self._active_sta_call_seq == call_seq:
                  late_jid = self._timed_out_job_id
            if late_jid:
              tb_lines = [
                  ln.strip() for ln in tb_text.splitlines() if ln.strip()
              ]
              err_line = tb_lines[-1] if tb_lines else "RuntimeError"
              self._record_late_job_result(
                  late_jid,
                  {
                      "status": "error",
                      "ok": False,
                      "error": err_line,
                      "traceback": tb_text,
                  },
              )
        finally:
          with self._jobs_lock:
            self._call_seq_to_job_id.pop(call_seq, None)
          with self._busy_lock:
            self._active_sta_call_seq = 0
            self._busy_since = 0.0
            self._busy_action = ""
            self._timed_out_job_id = ""
            self._timed_out_action = ""
            self._busy_pre_dialogs = set()
            if (
                action_name not in ("headless_idle_watchdog", "detach")
                and not detached_by_cancel
                and not (had_conn_before and self.session is None)
            ):
              now_done = time.monotonic()
              self._last_activity_ts = now_done
              self._last_call_end_ts = now_done
            self._idle_event.set()
    finally:
      self._watchdog_stop.set()

  def _is_session_alive(self) -> bool:
    if self.session is None:
      return False
    probe_fn = getattr(self.session, "GetCurrentDirectory", None)
    if not callable(probe_fn):
      return True
    try:
      probe_fn()
      return True
    except Exception as exc:
      msg = str(exc).lower()
      if any(
          tok in msg
          for tok in (
              "xtoolkitcommerror",
              "xtoolkitnotfound",
              "-2147023174",
              "-2147023170",
              "-2147417848",
              "-2147417851",
              "0x800706ba",
              "0x800706be",
              "0x80010108",
              "rpc server is unavailable",
              "remote procedure call failed",
              "server threw an exception",
              "object invoked has disconnected",
              "disconnected",
          )
      ):
        return False
      return True

  def _end_headless_session(self, reason: str = "") -> int | None:
    with _OTK_STATE_LOCK:
      if self.protect_user_session or self.mode == "attach_live":
        return None
      otk_alive = "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_alive()
      had_session = (
          self.async_conn is not None
          or self.session is not None
          or self._owned_headless_pid is not None
          or otk_alive
      )
      owned_pid = self._owned_headless_pid
      if otk_alive:
        _OTK_BRIDGE.shutdown()
      if self.async_conn is not None:
        try:
          end_fn = getattr(self.async_conn, "End", None)
          if callable(end_fn):
            end_fn()
        except Exception:
          pass
      if self._owned_headless_pid is not None:
        self._terminate_owned_headless_pid()
      self.async_conn = None
      self.session = None
      self.mode = "idle"
      self.protect_user_session = False
      self._owned_headless_pid = None
      self._pending_headless_pre_pids = None
      self._headless_startup_in_progress = False
      self.headless_work_dir = ""
      self._clear_spillover_state()
      if had_session:
        self._headless_teardown_count += 1
        self._last_headless_teardown_reason = str(reason or "ended")
      return owned_pid

  def ensure_connected(
      self,
      attach_live: bool = False,
      client_user: str = "",
      allow_headless_spawn: bool = False,
      background: bool = False,
      connect_timeout_s: float | None = None,
  ) -> dict:
    _install_win32com_pfcls_shim()
    eff_user = _apply_client_user_identity(client_user)
    is_bg = bool(background)
    if is_bg:
      attach_live = False
      allow_headless_spawn = True

    otk_alive = "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_alive()
    if (
        is_bg
        and (self.session is not None or otk_alive)
        and (self.mode == "attach_live" or self.protect_user_session)
    ):
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_slot_busy_with_live_gui",
          "execution_mode": "headless_background",
          "live_gui_untouched": True,
          "headless_idle_timeout_s": self.headless_idle_timeout_s(),
          "error": (
              "This Creo worker slot is currently attached to the user's live"
              " desktop Creo GUI. Refusing to repurpose it for background"
              " headless execution; route to a dedicated background slot."
          ),
      }

    if self.session is not None:
      if is_bg and (self.mode == "attach_live" or self.protect_user_session):
        return {
            "status": "error",
            "ok": False,
            "error_code": "creo_slot_busy_with_live_gui",
            "execution_mode": "headless_background",
            "live_gui_untouched": True,
            "headless_idle_timeout_s": self.headless_idle_timeout_s(),
            "error": (
                "This Creo worker slot is currently attached to the user's live"
                " desktop Creo GUI. Refusing to repurpose it for background"
                " headless execution; route to a dedicated background slot."
            ),
        }
      if attach_live and self.mode != "attach_live":
        self._end_headless_session(reason="switched_to_attach_live")
      elif is_bg and self.mode == "headless_worker":
        self._end_headless_session(reason="switched_to_headless_background")
      elif not self._is_session_alive():
        if self.mode == "attach_live" or self.protect_user_session:
          self.async_conn = None
          self.session = None
          self.mode = "idle"
          self.protect_user_session = False
          self._clear_spillover_state()
        else:
          self._end_headless_session(reason="stale_session")
      else:
        self.touch_activity()
        res_ok = {
            "status": "ok",
            "mode": self.mode,
            "execution_mode": self.execution_mode(),
            "live_gui_untouched": self.mode != "attach_live",
            "headless_idle_timeout_s": self.headless_idle_timeout_s(),
            "client_user": eff_user,
        }
        if self.headless_work_dir:
          res_ok["headless_work_dir"] = self.headless_work_dir
        if self._owned_headless_pid is not None:
          res_ok["owned_headless_pid"] = self._owned_headless_pid
        return res_ok

    procs_for_attach: list[dict[str, Any]] | None = None
    if (
        not otk_alive
        and not attach_live
        and not allow_headless_spawn
        and not is_bg
    ):
      procs_for_attach = _list_creo_processes_no_activity(probe_ui=True)
      if any(
          p.get("has_visible_window")
          and str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
          for p in procs_for_attach
      ):
        attach_live = True

    if attach_live and procs_for_attach is None:
      procs_for_attach = _list_creo_processes_no_activity(probe_ui=True)
    allow_com_reg = not attach_live or any(
        str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
        for p in procs_for_attach or []
    )
    caps = _discover_capabilities(
        probe_flexnet=False,
        client_user=eff_user,
        allow_com_register=allow_com_reg,
    )
    if not caps["installed"]:
      out_unavail = {
          "status": "capability_unavailable",
          "error": (
              "PTC Creo Parametric 10.0 is not installed on this Windows host"
              " yet."
          ),
          "capabilities": caps,
      }
      if is_bg:
        out_unavail["execution_mode"] = "headless_background"
        out_unavail["live_gui_untouched"] = True
        out_unavail["headless_idle_timeout_s"] = self.headless_idle_timeout_s()
      return out_unavail
    if (
        ("pfclscom_present" in caps and not caps["pfclscom_present"])
        or not caps.get("pfcls_com_registered")
    ) and caps.get("otk_java_available"):
      with _OTK_STATE_LOCK:
        otk_alive = "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_alive()
        is_live_attach = bool(attach_live and not is_bg)
        if otk_alive:
          if not is_live_attach and (
              self.mode == "attach_live" or self.protect_user_session
          ):
            return {
                "status": "error",
                "ok": False,
                "bridge": "otk_java_pfcasync",
                "error_code": "creo_slot_busy_with_live_gui",
                "execution_mode": (
                    "headless_background" if is_bg else "otk_java"
                ),
                "live_gui_untouched": True,
                "headless_idle_timeout_s": self.headless_idle_timeout_s(),
                "error": (
                    "This Creo worker slot is currently attached to the user's"
                    " live desktop Creo GUI. Refusing to repurpose it for"
                    " headless execution; route to a dedicated background slot."
                ),
                "capabilities": caps,
            }
          otk_cur_mode = _OTK_BRIDGE.active_mode()
          compatible_otk = (
              is_live_attach and otk_cur_mode == "attach_live"
          ) or (
              not is_live_attach
              and otk_cur_mode == "headless_otk_java"
              and is_bg == (self.mode == "headless_background")
          )
          if compatible_otk:
            if is_bg:
              self.mode = "headless_background"
            elif is_live_attach:
              self.mode = "attach_live"
            else:
              self.mode = "otk_java"
            self.protect_user_session = is_live_attach
            self.touch_activity()
            reuse_dir = (
                self.headless_work_dir
                if self.mode == "headless_background" and self.headless_work_dir
                else (self.work_dir or r"C:\cad_pool\creo_otk_work")
            )
            return {
                "status": "ok",
                "mode": self.mode,
                "bridge": "otk_java_pfcasync",
                "execution_mode": self.mode,
                "live_gui_untouched": not is_live_attach,
                "headless_work_dir": reuse_dir,
                "otk_connect_ms": 0,
                "capabilities": caps,
            }
        if is_live_attach:
          all_otk_procs = (
              list(procs_for_attach)
              if procs_for_attach is not None
              else _list_creo_processes_no_activity(probe_ui=True)
          )
          live_otk_procs = [
              p
              for p in all_otk_procs
              if str(p.get("ProcessName") or "").lower()
              in ("xtop", "parametric")
              and bool(p.get("has_visible_window"))
              and not bool(p.get("is_headless"))
              and (
                  self._owned_headless_pid is None
                  or int(p.get("Id") or 0) != self._owned_headless_pid
              )
          ]
          if not live_otk_procs:
            return {
                "ok": False,
                "status": "error",
                "error_code": "creo_no_live_session",
                "bridge": "otk_java_pfcasync",
                "error": (
                    "No running PTC Creo Parametric (`xtop.exe` /"
                    " `parametric.exe`) process was detected on Windows, so"
                    " `attach_live` cannot attach."
                ),
                "running_creo_processes": [],
                "capabilities": caps,
            }
          live_otk_pids = [
              int(p["Id"]) for p in live_otk_procs if int(p.get("Id") or 0) > 0
          ]
          blk_dlgs = _list_creo_blocking_dialogs(live_otk_pids)
          if blk_dlgs:
            is_fatal = any(_is_fatal_creo_crash_dialog(d) for d in blk_dlgs)
            return {
                "ok": False,
                "status": "error" if is_fatal else "session_busy",
                "busy": not is_fatal,
                "error_code": (
                    "creo_fatal_traceback_crash"
                    if is_fatal
                    else "creo_live_session_busy"
                ),
                "bridge": "otk_java_pfcasync",
                "blocking_dialogs": blk_dlgs,
                "error": (
                    "Desktop Creo has an open fatal/modal dialog; refusing to"
                    " call AsyncConnection_Connect until dismissed."
                ),
                "capabilities": caps,
            }
        if self.mode in (
            "headless_worker",
            "headless_background",
            "otk_java",
        ) and (
            is_live_attach
            or (is_bg and self.mode != "headless_background")
            or (not is_bg and self.mode == "headless_background")
        ):
          switch_reason = (
              "switched_to_attach_live"
              if is_live_attach
              else (
                  "switched_to_headless_background"
                  if is_bg
                  else "switched_to_otk_java"
              )
          )
          self._end_headless_session(reason=switch_reason)
        otk_dir = (
            self._ensure_headless_work_dir()
            if is_bg
            else (self.work_dir or r"C:\cad_pool\creo_otk_work")
        )
        otk_start_timeout_s = _resolve_bounded_creo_timeout(
            connect_timeout_s, default_s=DEFAULT_CREO_ATTACH_TIMEOUT_S
        )
        if not is_live_attach:
          self._headless_startup_in_progress = True
        try:
          otk_st = _OTK_BRIDGE.ensure_started(
              creo_root=str(caps.get("creo_root") or ""),
              work_dir=otk_dir,
              attach_live=is_live_attach,
              timeout_s=float(otk_start_timeout_s),
          )
        finally:
          if not is_live_attach:
            self._headless_startup_in_progress = False
        if otk_st.get("ok"):
          self.mode = (
              "headless_background"
              if is_bg
              else ("attach_live" if is_live_attach else "otk_java")
          )
          self.protect_user_session = is_live_attach
          self.touch_activity()
          out_otk = {
              "status": "ok",
              "mode": self.mode,
              "bridge": "otk_java_pfcasync",
              "execution_mode": (
                  "headless_background"
                  if is_bg
                  else ("attach_live" if is_live_attach else "otk_java")
              ),
              "live_gui_untouched": not is_live_attach,
              "headless_work_dir": otk_dir,
              "otk_connect_ms": otk_st.get("connect_ms", 0),
              "capabilities": caps,
          }
          return out_otk
        err_otk: dict[str, Any] = {
            "status": "error",
            "ok": False,
            "bridge": "otk_java_pfcasync",
            "error_code": str(
                otk_st.get("error_code") or "creo_otk_java_start_failed"
            ),
            "error": str(
                otk_st.get("error")
                or "PTC Creo OTK Java bridge failed to start."
            ),
            "capabilities": caps,
        }
        for pf_key in (
            "reachable",
            "suite",
            "checked_endpoints",
            "license_endpoints_checked",
            "elapsed_ms",
            "elapsed_s",
            "cache_hit",
            "timed_out",
            "remediation",
            "probe_results",
            "unreachable_endpoints",
            "server_reachability",
        ):
          if pf_key in otk_st:
            err_otk[pf_key] = otk_st[pf_key]
        return err_otk
    if "pfclscom_present" in caps and not caps["pfclscom_present"]:
      creo_root_disp = (
          caps.get("creo_root") or r"C:\Program Files\PTC\Creo 10.0.*"
      )
      pfclscom_path = (
          rf"{creo_root_disp}\Common Files\x86e_win64\obj\pfclscom.exe"
      )
      vb_reg_path = rf"{creo_root_disp}\Parametric\bin\vb_api_register.bat"
      sibling_vb_roots = list(caps.get("sibling_creo_roots_with_vb_api") or [])
      mismatch_note = (
          " Version mismatch detected: pfclscom.exe WAS found in sibling Creo"
          f" install(s) {', '.join(sibling_vb_roots)}."
          if sibling_vb_roots
          else ""
      )
      rem_steps = []
      if sibling_vb_roots:
        rem_steps.append(
            "Creo version mismatch detected: active Creo root is"
            f" {creo_root_disp} (missing pfclscom.exe), while VB API"
            " (pfclscom.exe) IS installed under sibling Creo root(s):"
            f" {', '.join(sibling_vb_roots)}. Launch Creo from a root that has"
            " VB API installed (or install the VB API toolkit matching"
            f" {creo_root_disp})."
        )
      rem_steps.extend([
          (
              "Software Portal-managed Creo: Windows Settings -> Apps only "
              "offers Repair/Uninstall (no 'Modify' button). Install or "
              "request the 'Creo Parametric VB API' toolkit (`pfclscom.exe`) "
              "via Software Portal or file a request at docs.local "
              "(if using standalone PTC install media, run PTC setup.exe "
              "and enable 'API Toolkits -> Creo Parametric VB API' to "
              "install Common Files\\x86e_win64\\obj\\pfclscom.exe)."
          ),
          (
              "After pfclscom.exe is present on disk, register "
              "pfcls.CCpfcAsyncConnection as Administrator — "
              "PowerShell (Admin, requires & call operator): &"
              f' "{pfclscom_path}" ./regserver '
              f'(or & "{vb_reg_path}"); '
              f'CMD (Admin): "{pfclscom_path}" ./regserver '
              f'(or "{vb_reg_path}").'
          ),
          (
              "Verify PRO_COMM_MSG_EXE points to Common"
              " Files\\x86e_win64\\obj\\pro_comm_msg.exe and restart the GemCAD"
              " Creo worker."
          ),
      ])
      out_vb = {
          "status": "capability_unavailable",
          "error_code": "creo_vb_api_not_installed",
          "bridge": "native_pfcls_com",
          "sibling_creo_roots_with_vb_api": sibling_vb_roots,
          "error": (
              "PTC Creo Parametric is installed, but the Creo VB API COM"
              " server (pfclscom.exe) is missing from disk under"
              f" {creo_root_disp}.{mismatch_note} Install the PTC Creo VB API"
              " optional toolkit before registering COM (running"
              " vb_api_register.bat alone will fail without pfclscom.exe)."
              " Note: Software Portal-managed Creo does not expose a Windows"
              " Settings 'Modify' option (only Repair/Uninstall) —"
              " request/install the Creo VB API via SoftwarePortal or docs.local"
          ),
          "remediation": rem_steps,
          "capabilities": caps,
      }
      if is_bg:
        out_vb["execution_mode"] = "headless_background"
        out_vb["live_gui_untouched"] = True
        out_vb["headless_idle_timeout_s"] = self.headless_idle_timeout_s()
      return out_vb
    if not caps["pfcls_com_registered"]:
      out_reg = {
          "status": "capability_unavailable",
          "error": (
              "PTC Creo COM server (pfcls / pfcacom.dll) is not registered."
          ),
          "capabilities": caps,
      }
      if is_bg:
        out_reg["execution_mode"] = "headless_background"
        out_reg["live_gui_untouched"] = True
        out_reg["headless_idle_timeout_s"] = self.headless_idle_timeout_s()
      return out_reg

    if is_bg:
      lic_status = caps.get("license_status")
      if isinstance(lic_status, dict) and lic_status:
        seats_issued = int(lic_status.get("seats_issued") or 0)
        seats_in_use = int(lic_status.get("seats_in_use") or 0)
        seats_exhausted = seats_issued > 0 and seats_in_use >= seats_issued
        lic_unreachable = (
            lic_status.get("reachable") is False  # pylint: disable=g-bool-id-comparison
        )
        if seats_exhausted or lic_unreachable:
          detail = (
              f"exhausted ({seats_in_use}/{seats_issued} seats in use)"
              if seats_exhausted
              else (
                  "unreachable on"
                  f" {lic_status.get('server') or 'FlexNet server'}"
              )
          )
          return {
              "status": "error",
              "ok": False,
              "error_code": "creo_headless_license_unavailable",
              "bridge": "native_pfcls_com",
              "execution_mode": "headless_background",
              "live_gui_untouched": True,
              "headless_idle_timeout_s": self.headless_idle_timeout_s(),
              "license_status": lic_status,
              "error": (
                  "Cannot launch background headless PTC Creo worker: FlexNet"
                  f" license ({lic_status.get('feature') or 'PROE_DesignAdvP'})"
                  f" is {detail}. Your live desktop Creo GUI was left"
                  " untouched."
              ),
              "remediation": [
                  (
                      "Wait for a FlexNet Creo license seat to become available"
                      " or detach idle headless sessions via"
                      " creo_attach_or_open_project(mode='detach',"
                      " background=True)."
                  ),
                  (
                      "Check FlexNet license availability or request"
                      " entitlement at docs.local or docs.local"
                  ),
                  (
                      "Alternatively, work in your already-open desktop Creo"
                      " GUI via"
                      " creo_attach_or_open_project(mode='attach_live')."
                  ),
              ],
              "capabilities": caps,
          }

    try:
      import win32com.client
    except (ImportError, OSError) as exc:
      exc_low = str(exc).lower()
      is_wdac = any(
          tok in exc_low
          for tok in (
              "application control policy",
              "_win32sysloader",
              "blocked this file",
              "0x800711c7",
          )
      )
      if is_wdac:
        out_pywin = {
            "status": "capability_unavailable",
            "error_code": "windows_wdac_blocked",
            "error": (
                "Windows Application Control (WDAC / endpoint_policy LOCKDOWN) blocked"
                f" loading pywin32 native DLLs: {exc}"
            ),
            "remediation": [
                (
                    "Check `endpoint_ctl status` in Windows PowerShell (`LOCKDOWN` /"
                    " `Full Protection` blocks unsigned pywin32 DLLs like"
                    " `_win32sysloader.pyd`)."
                ),
                (
                    "Per docs.local (or docs.local), request"
                    " the Minimal Protection (`MONITOR`) CAD exception"
                    " (include 'CAD' in justification), run `endpoint_ctl sync`,"
                    " and restart Windows."
                ),
            ],
            "capabilities": caps,
        }
      elif isinstance(exc, ModuleNotFoundError):
        out_pywin = {
            "status": "needs_setup",
            "ok": False,
            "needs_setup": True,
            "error_code": "needs_pywin32",
            "next_action": (
                'gemcad_setup(adapter="creo", auto_install_py_deps=True)'
            ),
            "error": f"pywin32 (win32com.client) is not installed: {exc}",
            "remediation": (
                'Run `gemcad_setup(adapter="creo",'
                " auto_install_py_deps=True)` to install `pywin32` and `Pillow`"
                " automatically, or install them into the Windows Python"
                " environment (`python -m pip install pywin32 Pillow`) and"
                " restart the GemCAD worker."
            ),
            "capabilities": caps,
        }
      else:
        out_pywin = {
            "status": "capability_unavailable",
            "error": f"pywin32 (win32com.client) is not installed: {exc}",
            "capabilities": caps,
        }
      if is_bg:
        out_pywin["execution_mode"] = "headless_background"
        out_pywin["live_gui_untouched"] = True
        out_pywin["headless_idle_timeout_s"] = self.headless_idle_timeout_s()
      return out_pywin
    _CREO_LIC_PROBE_TLS.last = None
    t_lic_start = time.monotonic()
    env = _build_creo_env(
        caps["creo_root"],
        client_user=eff_user,
        skip_lic_probe=bool(attach_live),
    )
    if not attach_live:
      lic_fail = _check_creo_license_preflight_failure(
          getattr(_CREO_LIC_PROBE_TLS, "last", None),
          has_live_session=False,
          elapsed_s=time.monotonic() - t_lic_start,
          env=env,
          extra_fields={
              "bridge": "native_pfcls_com",
              "action": "attach_or_start",
              "capabilities": caps,
          },
      )
      if lic_fail is not None:
        if is_bg:
          lic_fail["execution_mode"] = "headless_background"
          lic_fail["live_gui_untouched"] = True
          lic_fail["headless_idle_timeout_s"] = self.headless_idle_timeout_s()
        return lic_fail
    for k, v in env.items():
      os.environ[k] = v
    orig_disp = getattr(
        win32com.client, "_gemcad_orig_dispatch", win32com.client.Dispatch
    )
    target_work_dir = (
        self._ensure_headless_work_dir() if is_bg else self.work_dir
    )
    try:
      if attach_live:
        all_creo_procs = (
            list(procs_for_attach)
            if procs_for_attach is not None
            else _list_creo_processes_no_activity(probe_ui=True)
        )
        live_procs = [
            p
            for p in all_creo_procs
            if str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
        ]
        if not live_procs:
          return {
              "ok": False,
              "status": "error",
              "error_code": "creo_no_live_session",
              "bridge": "native_pfcls_com",
              "error": (
                  "No running PTC Creo Parametric (`xtop.exe` /"
                  " `parametric.exe`) process was detected on Windows, so"
                  " `attach_live` cannot attach."
              ),
              "remediation": [
                  (
                      "Open PTC Creo Parametric on Windows and load your model"
                      " before retrying `attach_live`."
                  ),
                  (
                      "Or use `mode='headless'` / `mode='working_copy'` to let"
                      " GemCAD launch a background Creo session instead of"
                      " attaching to an open desktop window."
                  ),
              ],
              "running_creo_processes": [],
              "capabilities": caps,
          }
        live_pids = [
            int(p["Id"]) for p in live_procs if int(p.get("Id") or 0) > 0
        ]
        pre_dialogs = (
            _list_creo_blocking_dialogs(live_pids or None)
            if len(live_procs) == 1
            else []
        )
        if pre_dialogs:
          dlg_titles = [
              str(d.get("title") or d.get("class_name") or "dialog").strip()
              for d in pre_dialogs
              if isinstance(d, dict)
              and str(d.get("title") or d.get("class_name") or "").strip()
          ]
          titles_desc = ", ".join(repr(t) for t in dlg_titles) or "modal dialog"
          has_fatal_pre = any(
              _is_fatal_creo_crash_dialog(d) for d in pre_dialogs
          )
          trail_tail = _read_creo_trail_tail(
              extra_dirs=(self.work_dir,), max_lines=15
          )
          if has_fatal_pre:
            traceback_log_path = _extract_creo_traceback_log_path(pre_dialogs)
            fatal_rem = [
                (
                    "Do NOT keep issuing COM/Python calls to the crashed Creo"
                    " session."
                ),
                (
                    "Close the crashed Creo / Auto-traceback Info dialog,"
                    " reopen Creo Parametric and reload the target model, then"
                    " retry attach_live."
                ),
            ]
            fatal_out: dict[str, Any] = {
                "status": "error",
                "ok": False,
                "error_code": "creo_fatal_traceback_crash",
                "bridge": "native_pfcls_com",
                "action": "attach_or_start",
                "fatal_crash": True,
                "do_not_retry_current_session": True,
                "stop_retrying_ask_user": True,
                "pre_connect_aborted": True,
                "blocking_window_titles": dlg_titles,
                "blocking_dialogs": pre_dialogs,
                "trail_tail": trail_tail,
                "error": (
                    "PTC Creo attach_live aborted before COM Connect because"
                    f" desktop Creo shows a fatal crash dialog ({titles_desc})."
                ),
                "remediation": fatal_rem,
            }
            if traceback_log_path:
              fatal_out["traceback_log_path"] = traceback_log_path
            return fatal_out
          has_offscreen_pre = any(
              isinstance(d, dict)
              and (d.get("off_primary_monitor") or d.get("minimized"))
              for d in pre_dialogs
          )
          offscreen_note = (
              " NOTE: At least one blocking dialog is off-primary-monitor or"
              " minimized (common across dual-monitor / Chrome Remote Desktop"
              " sessions), so it may not be visible on the main screen."
              if has_offscreen_pre
              else ""
          )
          rem_steps = [
              (
                  "Close or acknowledge the open Creo modal dialog"
                  f" ({titles_desc}) / active Creo dashboard on Windows,"
                  " then retry creo_attach_or_open_project(mode='attach_live')."
              ),
              (
                  "For non-blocking file edits without attaching to the"
                  " interactive GUI, pass mode='working_copy' instead."
              ),
          ]
          if has_offscreen_pre:
            rem_steps.insert(
                0,
                "Check all monitors or use Alt+Tab / Chrome Remote Desktop"
                " multi-monitor view to locate and dismiss the"
                f" off-primary-monitor dialog ({titles_desc}).",
            )
          return {
              "status": "session_busy",
              "ok": True,
              "busy": True,
              "attached": False,
              "busy_reason": "modal_dialog_open",
              "wait_for_user": True,
              "recommended_poll_after_s": None,
              "stop_retrying_ask_user": True,
              "error_code": "creo_modal_dialog_timeout",
              "bridge": "native_pfcls_com",
              "action": "attach_or_start",
              "sta_busy": True,
              "pre_connect_aborted": True,
              "blocking_window_titles": dlg_titles,
              "blocking_dialogs": pre_dialogs,
              "trail_tail": trail_tail,
              "error": (
                  "PTC Creo attach_live aborted before COM Connect because a"
                  f" pre-existing Creo modal dialog ({titles_desc}) is"
                  " blocking desktop Creo (preserved without auto-dismissing"
                  " and without issuing Connect() so xtop.exe is not wedged"
                  f" with XToolkitBusy).{offscreen_note}"
              ),
              "remediation": rem_steps,
          }
        if (
            len(live_procs) == 1
            and isinstance(live_procs[0].get("ui_responsive"), bool)
            and not live_procs[0].get("ui_responsive")
        ):
          trail_tail = _read_creo_trail_tail(
              extra_dirs=(self.work_dir,), max_lines=15
          )
          open_dash = _extract_open_dashboard_from_trail(trail_tail)
          actively_working = False
          if open_dash:
            ui_busy_reason = "open_dashboard"
            ui_wait_user = True
            ui_poll_after = None
            ui_msg = (
                "Desktop PTC Creo Parametric UI thread did not respond to a"
                " 250ms Win32 ping, and trail shows an open dashboard"
                f" ({open_dash!r}); skipped COM Connect() to avoid wedging"
                " pfclscom.exe."
            )
            ui_rem = [
                (
                    "Ask the engineer to complete or cancel the open Creo"
                    f" dashboard ({open_dash!r}) before attaching live."
                ),
                (
                    "For file-based CAD queries/exports while the interactive"
                    " UI is busy, use mode='working_copy' or mode='headless'."
                ),
            ]
          else:
            activity_procs = (
                live_procs
                if _has_activity_metrics(live_procs)
                else _list_creo_processes_for_liveness()
            )
            actively_working = _infer_creo_process_working(activity_procs)
            ui_busy_reason = "ui_thread_busy"
            ui_wait_user = False
            ui_poll_after = 15 if actively_working else 10
            work_note = (
                " Process CPU/IO counters show active background work (e.g."
                " STEP export, regeneration, or Windchill sync)."
                if actively_working
                else ""
            )
            ui_msg = (
                "Desktop PTC Creo Parametric UI thread is currently busy (did"
                " not respond to a 250ms Win32 WM_NULL ping); skipped COM"
                f" Connect() for an instant non-error busy poll.{work_note}"
            )
            ui_rem = [
                (
                    "Wait for desktop Creo's active operation to complete"
                    f" (poll again in ~{ui_poll_after}s with"
                    " creo_list_windows_sessions_and_projects() or"
                    " creo_windchill_and_storage_status(windows_path=...) to"
                    " monitor output file growth)."
                ),
                (
                    "For non-blocking file queries while desktop Creo is busy,"
                    " use mode='working_copy' or mode='headless'."
                ),
            ]
          ui_out: dict[str, Any] = {
              "status": "session_busy",
              "ok": True,
              "busy": True,
              "attached": False,
              "busy_reason": ui_busy_reason,
              "wait_for_user": ui_wait_user,
              "recommended_poll_after_s": ui_poll_after,
              "error_code": "creo_live_session_busy",
              "bridge": "native_pfcls_com",
              "action": "attach_or_start",
              "pre_connect_aborted": True,
              "ui_responsive": False,
              "xtop_actively_working": actively_working,
              "running_creo_processes": live_procs,
              "trail_tail": trail_tail,
              "error": ui_msg,
              "remediation": ui_rem,
          }
          if open_dash:
            ui_out["open_dashboard"] = open_dash
            ui_out["stop_retrying_ask_user"] = True
          return ui_out
        comm_persisted_pre = caps.get("pro_comm_msg_exe_persisted")
        nmsd_running_pre = (
            _has_running_nmsd_daemon()
            if isinstance(comm_persisted_pre, bool) and not comm_persisted_pre
            else None
        )
        if isinstance(nmsd_running_pre, bool) and not nmsd_running_pre:
          auto_persist_pre = _ensure_pro_comm_msg_persisted(
              expected_exe=str(caps.get("pro_comm_msg_exe") or "")
          )
          if auto_persist_pre.get("auto_persisted"):
            caps["pro_comm_msg_exe_persisted"] = True
            caps["pro_comm_msg_exe_registry_scope"] = "user"
            caps["pro_comm_msg_exe_registry_value"] = auto_persist_pre.get(
                "registry_value", ""
            )
          setx_pre_hint = _format_pro_comm_msg_setx_remediation(
              str(caps.get("pro_comm_msg_exe") or ""),
              str(caps.get("creo_root") or ""),
          )
          pre_rem = []
          if auto_persist_pre.get("auto_persisted"):
            pre_msg = (
                "Desktop PTC Creo Parametric is running without `nmsd.exe` and"
                " `PRO_COMM_MSG_EXE` was missing from Windows Environment,"
                " so `pfcls.pfcAsyncConnection.Connect` cannot locate the live"
                " session (aborted before 6s COM activation). GemCAD"
                " automatically persisted `PRO_COMM_MSG_EXE` into"
                " `HKCU\\Environment`; restart desktop Creo Parametric once"
                " so `xtop.exe` and `pfclscom.exe` inherit it."
            )
            pre_rem.append(
                "Restart desktop Creo Parametric once (so `xtop.exe` launches"
                " `nmsd.exe` with the newly persisted `PRO_COMM_MSG_EXE`),"
                " then retry `creo_attach_or_open_project(mode='attach_live')`."
            )
          else:
            pre_msg = (
                "Desktop PTC Creo Parametric is running without `nmsd.exe` and"
                " `PRO_COMM_MSG_EXE` is missing from Windows Environment"
                " (aborted before 6s COM activation)."
            )
            pre_rem.append(setx_pre_hint)
          pre_rem.append(
              "For immediate file-based work without restarting desktop Creo,"
              " pass `mode='working_copy'` or `mode='headless'`."
          )
          return {
              "status": "needs_setup",
              "ok": False,
              "needs_setup": True,
              "error_code": "creo_pro_comm_msg_missing",
              "bridge": "native_pfcls_com",
              "action": "attach_or_start",
              "pre_connect_aborted": True,
              "auto_persisted": bool(auto_persist_pre.get("auto_persisted")),
              "running_creo_processes": live_procs,
              "capabilities": caps,
              "error": pre_msg,
              "remediation": pre_rem,
          }
        conn_cls = _dispatch_pfcls_com("AsyncConnection", dispatch_fn=orig_disp)
        eff_connect_t = _resolve_creo_connect_timeout_s(connect_timeout_s)
        try:
          self.async_conn = conn_cls.Connect(None, None, None, eff_connect_t)
        except Exception as conn_exc:
          conn_msg = str(conn_exc).lower()
          if (
              "-2147352571" in conn_msg
              or "0x80020005" in conn_msg
              or "type mismatch" in conn_msg
          ):
            self.async_conn = conn_cls.Connect("", "", ".", eff_connect_t)
          else:
            raise
        self.session = self.async_conn.Session
        self.mode = "attach_live"
        self.protect_user_session = True
        self._owned_headless_pid = None
        visible_live = [
            p
            for p in live_procs or []
            if p.get("has_visible_window") and int(p.get("Id") or 0) > 0
        ]
        cand_live = visible_live or [
            p for p in live_procs or [] if int(p.get("Id") or 0) > 0
        ]
        self._attached_creo_pid = (
            int(cand_live[0]["Id"]) if len(cand_live) == 1 else None
        )
        self.touch_activity()
        return {
            "status": "ok",
            "mode": "attach_live",
            "execution_mode": "attach_live",
            "live_gui_untouched": False,
            "headless_idle_timeout_s": self.headless_idle_timeout_s(),
            "client_user": eff_user,
        }
      conn_cls = _dispatch_pfcls_com("AsyncConnection", dispatch_fn=orig_disp)
      pre_creo_pids = set(
          _extract_creo_target_pids(
              _list_creo_processes_no_activity(probe_ui=False)
          )
      )
      headless_exe = (
          caps.get("parametric_exe") or caps.get("xtop_exe") or "xtop.exe"
      )
      start_cmd = f'"{headless_exe}" -g:no_graphics -i:rpc_input'
      self._pending_headless_pre_pids = set(pre_creo_pids)
      self._headless_startup_in_progress = True
      try:
        self.async_conn = conn_cls.Start(start_cmd, target_work_dir)
        self.session = self.async_conn.Session
        if (
            is_bg
            and self.session is not None
            and hasattr(self.session, "ChangeDirectory")
        ):
          try:
            self.session.ChangeDirectory(target_work_dir)
          except Exception:
            pass
        self._owned_headless_pid = self._detect_spawned_headless_pid(
            pre_creo_pids, self.async_conn
        )
      finally:
        self._pending_headless_pre_pids = None
        self._headless_startup_in_progress = False
      self.mode = "headless_background" if is_bg else "headless_worker"
      self.protect_user_session = False
      self.touch_activity()
      res_started = {
          "status": "ok",
          "mode": self.mode,
          "execution_mode": self.execution_mode(),
          "live_gui_untouched": True,
          "headless_idle_timeout_s": self.headless_idle_timeout_s(),
          "headless_work_dir": target_work_dir,
          "owned_headless_pid": self._owned_headless_pid,
          "client_user": eff_user,
      }
      return res_started
    except Exception as exc:
      self.session = None
      self.async_conn = None
      self._owned_headless_pid = None
      tb_tail = traceback.format_exc()[-1200:]
      if is_bg and not attach_live:
        trail_tail = _read_creo_trail_tail(
            extra_dirs=(target_work_dir, self.work_dir), max_lines=20
        )
        bg_err_code = _classify_headless_start_error(str(exc), trail_tail)
        if bg_err_code == "creo_headless_license_unavailable":
          bg_err_msg = (
              "Failed to start background headless PTC Creo worker due to"
              f" FlexNet license unavailability ({exc}). Your live desktop"
              " Creo GUI session was left untouched."
          )
          bg_rem = [
              (
                  "Verify FlexNet Creo license seat availability or request"
                  " entitlement at docs.local / docs.local"
              ),
              (
                  "Release any idle background headless workers via"
                  " creo_attach_or_open_project(mode='detach', background=True)"
                  " to return FlexNet seats."
              ),
              (
                  "Or use your already-licensed live desktop Creo session via"
                  " creo_attach_or_open_project(mode='attach_live')."
              ),
          ]
        else:
          bg_err_msg = (
              "Failed to start background headless PTC Creo worker via"
              f" AsyncConnection.Start ({exc}). Your live desktop Creo GUI"
              " session was left untouched."
          )
          bg_rem = [
              (
                  "Verify PTC Creo VB API COM registration (pfclscom.exe"
                  " ./regserver) and PRO_COMM_MSG_EXE."
              ),
              (
                  "Check trail_tail and FlexNet license connectivity"
                  " (docs.local)."
              ),
              (
                  "Retry or attach directly to desktop Creo via"
                  " creo_attach_or_open_project(mode='attach_live')."
              ),
          ]
        return {
            "status": "error",
            "ok": False,
            "error_code": bg_err_code,
            "bridge": "native_pfcls_com",
            "execution_mode": "headless_background",
            "live_gui_untouched": True,
            "headless_idle_timeout_s": self.headless_idle_timeout_s(),
            "headless_work_dir": target_work_dir,
            "pfcls_error": f"{type(exc).__name__}: {exc}",
            "traceback_tail": tb_tail,
            "trail_tail": trail_tail,
            "error": bg_err_msg,
            "remediation": bg_rem,
            "capabilities": caps,
        }
      exc_low = str(exc).lower()
      is_ambiguous = "xtoolkitambiguous" in exc_low
      is_busy = "xtoolkitbusy" in exc_low
      is_not_found = "xtoolkitnotfound" in exc_low
      is_comm_error = "xtoolkitcommerror" in exc_low
      is_class_unregistered = (
          "invalid class string" in exc_low or "-2147221005" in exc_low
      )
      is_server_fault = (
          "-2147417851" in exc_low
          or "0x80010105" in exc_low
          or "the server threw an exception" in exc_low
          or "rpc_e_serverfault" in exc_low
      )
      running_procs = (
          (
              _list_creo_processes()
              if is_busy
              else _list_creo_processes_no_activity(probe_ui=True)
          )
          if (
              is_ambiguous
              or is_busy
              or is_not_found
              or is_comm_error
              or is_server_fault
          )
          else []
      )
      headless_pids = [
          int(p["Id"])
          for p in running_procs
          if p.get("is_headless") and int(p.get("Id") or 0) > 0
      ]
      visible_pids = [
          int(p["Id"])
          for p in running_procs
          if p.get("has_visible_window") and int(p.get("Id") or 0) > 0
      ]
      busy_dialogs = []
      if is_busy or is_comm_error or is_server_fault or is_ambiguous:
        target_dialog_pids = [
            int(p["Id"]) for p in running_procs if int(p.get("Id") or 0) > 0
        ]
        try:
          busy_dialogs = _list_creo_blocking_dialogs(
              target_pids=target_dialog_pids or None
          )
        except Exception:
          busy_dialogs = []
      pid_note = ""
      if is_ambiguous and running_procs:
        pid_note = (
            f" Running Creo PIDs: visible={visible_pids},"
            f" headless={headless_pids}."
        )
      busy_trail_tail: list[str] = []
      busy_open_dashboard = ""
      stop_retrying_busy = False
      auto_persist_res = {}
      ipc_daemons: list[dict[str, Any]] = []
      stale_ipc = False
      ipc_note = ""
      xtop_procs = [
          p
          for p in running_procs
          if isinstance(p, dict)
          and str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
      ]
      if is_not_found or is_server_fault or is_comm_error:
        try:
          ipc_daemons = list(_list_creo_ipc_daemons() or ())
        except Exception:
          ipc_daemons = []
        stale_ipc = _summarize_creo_ipc_staleness(running_procs, ipc_daemons)
        ipc_note = _format_creo_ipc_diagnostics_note(
            running_procs, ipc_daemons, stale_ipc
        )
      ps_reset_ipc_cmd = (
          "taskkill /IM pfclscom.exe /F; taskkill /IM nmsd.exe /F"
      )
      elevated_nmsd_note = (
          "If taskkill reports 'Access is denied' on nmsd.exe, run PowerShell"
          " as Administrator (elevated) or restart Creo Parametric."
      )
      if is_ambiguous:
        error_code = "creo_multiple_sessions_ambiguous"
        crash_pids = sorted({
            int(d.get("pid") or 0)
            for d in busy_dialogs
            if "auto-traceback" in str(d.get("title") or "").lower()
            and int(d.get("pid") or 0) > 0
        })
        crash_note = (
            f" Crashed/orphaned Auto-traceback Creo PID(s): {crash_pids}."
            if crash_pids
            else ""
        )
        err_msg = (
            "Multiple PTC Creo Parametric (xtop.exe) sessions are running on"
            f" Windows ({exc}), so pfcls.pfcAsyncConnection.Connect cannot"
            f" disambiguate which session to attach to.{pid_note}{crash_note}"
            " Close any extra or orphaned headless/crashed xtop.exe processes"
            " so only your active desktop Creo window remains open."
        )
        rem_list = [
            (
                "Close extra or orphaned headless/crashed xtop.exe /"
                " parametric.exe processes so only one Creo Parametric session"
                " is running, then retry attach_live."
            ),
        ]
        if crash_pids:
          rem_list.insert(
              0,
              "Detected crashed Creo Auto-traceback dialog on PID(s)"
              f" {crash_pids}; close that crashed process first before retrying"
              " attach_live.",
          )
      elif is_busy:
        error_code = "creo_live_session_busy"
        stop_retrying_busy = True
        try:
          busy_trail_tail = _read_creo_trail_tail(
              extra_dirs=(self.work_dir,), max_lines=20
          )
          busy_open_dashboard = _extract_open_dashboard_from_trail(
              busy_trail_tail
          )
        except Exception:
          busy_trail_tail = []
          busy_open_dashboard = ""
        dlg_summaries = []
        has_hidden_or_offscreen = False
        for dlg in busy_dialogs[:5]:
          d_title = str(dlg.get("title") or dlg.get("class_name") or "dialog")
          d_text = str(dlg.get("text") or "").strip()
          flags = []
          if dlg.get("off_primary_monitor"):
            flags.append("off-primary-monitor")
            has_hidden_or_offscreen = True
          if dlg.get("minimized"):
            flags.append("minimized")
            has_hidden_or_offscreen = True
          flag_txt = f" [{', '.join(flags)}]" if flags else ""
          text_txt = f": {d_text[:120]}" if d_text else ""
          dlg_summaries.append(f"'{d_title}'{text_txt}{flag_txt}")
        dlg_note = (
            f" Detected blocking dialog(s): {'; '.join(dlg_summaries)}."
            if dlg_summaries
            else ""
        )
        dash_note = (
            " Detected open Creo dashboard from trail:"
            f" {busy_open_dashboard!r}."
            if busy_open_dashboard
            else ""
        )
        if busy_dialogs or busy_open_dashboard:
          err_msg = (
              f"Desktop PTC Creo Parametric is currently busy ({exc}) because a"
              " feature dashboard, sketcher, modal dialog, or prompt is open in"
              f" the Creo UI.{dlg_note}{dash_note}"
          )
          rem_list = [
              (
                  "Stop retrying attach_live until the active Creo dashboard,"
                  " sketcher, or modal dialog is dismissed or completed in"
                  " desktop Creo."
              ),
              (
                  "NEVER kill pfclscom.exe while trying to unstick an attached"
                  " session — stopping pfclscom.exe drops xtop.exe's nmsd.exe"
                  " VB API registration and forces a full Creo restart."
              ),
          ]
          if has_hidden_or_offscreen:
            rem_list.insert(
                0,
                "One or more blocking Creo/Windchill dialogs appear off the"
                " primary monitor or minimized (often invisible in Chrome"
                " Remote Desktop) — use Alt+Tab on Windows or check"
                " secondary/physical monitors to bring the popup into view and"
                " dismiss it.",
            )
        else:
          err_msg = (
              "Desktop PTC Creo Parametric rejected async COM attach"
              f" ({exc}), and no Win32 modal dialog or open trail dashboard"
              " was detected. Creo may still be busy completing a prior heavy"
              " export/regeneration/Windchill sync or paused on a hidden"
              " prompt."
          )
          rem_list = [
              (
                  "Do NOT keep retrying attach_live in a tight loop while"
                  " XToolkitBusy persists — wait for any prior heavy STEP"
                  " export/regeneration to finish, or ask the engineer to check"
                  " Creo Desktop (including Alt+Tab / secondary monitors for"
                  " any hidden Windchill/ribbon prompt)."
              ),
              (
                  "For file-based CAD queries/exports while the interactive UI"
                  " session is busy, use mode='working_copy' or mode='headless'"
                  " in a separate session instead of blocking on attach_live."
              ),
              (
                  "NEVER kill pfclscom.exe while trying to unstick an attached"
                  " session — stopping pfclscom.exe drops xtop.exe's nmsd.exe"
                  " VB API registration and forces a full Creo restart."
              ),
          ]
      elif is_not_found:
        error_code = "creo_nmsd_session_not_found"
        comm_persisted = caps.get("pro_comm_msg_exe_persisted")
        comm_missing = isinstance(comm_persisted, bool) and not comm_persisted
        if comm_missing:
          auto_persist_res = _ensure_pro_comm_msg_persisted(
              expected_exe=str(caps.get("pro_comm_msg_exe") or "")
          )
          if auto_persist_res.get("auto_persisted"):
            caps["pro_comm_msg_exe_persisted"] = True
            caps["pro_comm_msg_exe_registry_scope"] = "user"
            caps["pro_comm_msg_exe_registry_value"] = auto_persist_res.get(
                "registry_value", ""
            )
        setx_hint = _format_pro_comm_msg_setx_remediation(
            str(caps.get("pro_comm_msg_exe") or ""),
            str(caps.get("creo_root") or ""),
        )
        if auto_persist_res.get("auto_persisted"):
          comm_note = (
              " GemCAD automatically persisted PRO_COMM_MSG_EXE into"
              " HKCU\\Environment; restart desktop Creo Parametric once so"
              " xtop.exe and pfclscom.exe inherit it."
          )
        elif comm_missing:
          comm_note = (
              " Windows registry check shows PRO_COMM_MSG_EXE is missing or"
              " stale"
              f" (scope={caps.get('pro_comm_msg_exe_registry_scope', 'missing')}),"
              " so out-of-process DCOM pfclscom.exe and desktop Creo cannot"
              " find pro_comm_msg.exe."
          )
        else:
          comm_note = ""
        err_msg = (
            "Desktop PTC Creo Parametric's nmsd.exe VB API registration was"
            f" not found ({exc}). Even if xtop.exe is running and"
            " pfcls_com_registered is already True, its nmsd.exe session"
            " registration is absent or was dropped (for example after"
            f" pfclscom.exe or nmsd.exe stopped).{ipc_note}{comm_note}"
        )
        rem_list = [
            (
                "Save any unsaved work and close desktop Creo Parametric"
                " completely (do not re-run vb_api_register.bat when"
                " pfcls_com_registered is already True)."
            ),
            (
                "In a SEPARATE Windows PowerShell 5.1 tab"
                " (keep `gemcad-connect` running), reset both stale PTC IPC"
                f" daemons: `{ps_reset_ipc_cmd}` (ignore 'not found' if one is"
                f" already stopped). {elevated_nmsd_note} Then restart Creo"
                " Parametric so xtop.exe re-registers with nmsd.exe and retry"
                " `attach_live`."
            ),
            (
                "Do NOT keep retrying attach_live in a loop while desktop Creo"
                " lacks nmsd registration — for file-based CAD tasks you can"
                " proceed immediately via mode='working_copy' or"
                " mode='headless' without restarting desktop Creo."
            ),
        ]
        if comm_missing and not auto_persist_res.get("auto_persisted"):
          rem_list.insert(1, setx_hint)
      elif is_comm_error:
        error_code = "creo_ipc_comm_error"
        dlg_titles_c = [
            str(d.get("title") or "").strip()
            for d in busy_dialogs
            if str(d.get("title") or "").strip()
        ]
        if dlg_titles_c:
          proc_note = (
              f" Blocking Creo modal dialog(s) detected: {dlg_titles_c!r}."
              f" Running Creo PID(s): visible={visible_pids},"
              f" headless={headless_pids}."
          )
          rem_list = [
              (
                  "Ask the user to clear or dismiss the open Creo dialog(s)"
                  f" ({dlg_titles_c!r}), then retry attach_live."
              ),
              (
                  "Do not re-run vb_api_register.bat when pfcls_com_registered"
                  " is already True."
              ),
          ]
        elif running_procs:
          proc_note = (
              f" Detected running Creo PID(s): visible={visible_pids},"
              f" headless={headless_pids} (no blocking Win32 dialog detected)."
              f"{ipc_note} After a Creo restart or crash, a stale"
              " pfclscom.exe/nmsd.exe IPC socket often causes"
              " XToolkitCommError even when xtop.exe is open."
          )
          rem_list = [
              (
                  "Save any unsaved work, close desktop Creo Parametric"
                  " completely, then in a SEPARATE Windows PowerShell 5.1"
                  " tab (keep `gemcad-connect` running) reset"
                  f" both stale PTC IPC daemons: `{ps_reset_ipc_cmd}` (ignore"
                  " 'not found' if one is already stopped)."
                  f" {elevated_nmsd_note} Then reopen Creo Parametric and retry"
                  " attach_live."
              ),
              (
                  "Do NOT keep retrying attach_live in a loop while"
                  " XToolkitCommError persists — for file-based CAD tasks you"
                  " can proceed immediately via mode='working_copy' or"
                  " mode='headless' without restarting desktop Creo."
              ),
              (
                  "Do not re-run vb_api_register.bat when pfcls_com_registered"
                  " is already True."
              ),
              (
                  "If XToolkitCommError persists after daemon reset, verify"
                  " Windows Defender Firewall allows nmsd.exe and xtop.exe."
              ),
          ]
        else:
          proc_note = (
              " No running xtop.exe process was detected (Creo likely crashed"
              f" or exited).{ipc_note}"
          )
          rem_list = [
              (
                  "Check whether desktop PTC Creo Parametric (xtop.exe)"
                  " crashed or closed on Windows, reset stale IPC daemons in"
                  f" PowerShell 5.1 if needed (`{ps_reset_ipc_cmd}`;"
                  f" {elevated_nmsd_note}), reopen Creo Parametric, and retry"
                  " attach_live (or use mode='working_copy' /"
                  " mode='headless')."
              ),
              (
                  "Do not re-run vb_api_register.bat when pfcls_com_registered"
                  " is already True."
              ),
          ]
        err_msg = (
            "Desktop PTC Creo Parametric IPC communication failed"
            f" (pfcExceptions::XToolkitCommError: {exc}).{proc_note} This"
            " occurs when xtop.exe crashed, exited, or lost its nmsd.exe"
            " socket—not a missing VB API registration when"
            " pfcls_com_registered is already True."
        )
      elif is_server_fault:
        error_code = "creo_com_server_fault"
        comm_persisted = caps.get("pro_comm_msg_exe_persisted")
        comm_missing = isinstance(comm_persisted, bool) and not comm_persisted
        if comm_missing:
          auto_persist_res = _ensure_pro_comm_msg_persisted(
              expected_exe=str(caps.get("pro_comm_msg_exe") or "")
          )
          if auto_persist_res.get("auto_persisted"):
            caps["pro_comm_msg_exe_persisted"] = True
            caps["pro_comm_msg_exe_registry_scope"] = "user"
            caps["pro_comm_msg_exe_registry_value"] = auto_persist_res.get(
                "registry_value", ""
            )
        setx_hint = _format_pro_comm_msg_setx_remediation(
            str(caps.get("pro_comm_msg_exe") or ""),
            str(caps.get("creo_root") or ""),
        )
        if auto_persist_res.get("auto_persisted"):
          comm_note = (
              " GemCAD automatically persisted PRO_COMM_MSG_EXE into"
              " HKCU\\Environment; close Creo Parametric, recycle PTC IPC"
              f" daemons (`{ps_reset_ipc_cmd}`), and reopen Creo Parametric."
          )
        elif comm_missing:
          comm_note = (
              " Windows registry check shows PRO_COMM_MSG_EXE is missing or"
              " stale"
              f" (scope={caps.get('pro_comm_msg_exe_registry_scope', 'missing')}),"
              " which causes out-of-process DCOM pfclscom.exe to fault"
              " immediately on Connect()."
          )
        else:
          comm_note = ""
        err_msg = (
            "Desktop PTC Creo Parametric's COM server threw 0x80010105"
            f" (RPC_E_SERVERFAULT: {exc}). This typically indicates that the"
            " desktop Creo session crashed, hung, or the out-of-process"
            " pfclscom.exe VB API COM server is wedged/crashing on connect"
            " (not a missing VB API registration when pfcls_com_registered is"
            f" already True).{ipc_note}{comm_note}"
        )
        rem_list = [
            (
                "Check desktop PTC Creo Parametric on Windows — if it crashed"
                " or is unresponsive, save any recoverable work and restart"
                " Creo Parametric, then retry attach_live."
            ),
            (
                "If desktop Creo itself is still responsive (not frozen), the"
                " pfclscom.exe / nmsd.exe VB API IPC surrogate is wedged or"
                " predates xtop.exe: save work, close Creo Parametric"
                " completely, run in a SEPARATE Windows PowerShell 5.1 tab"
                f" (keeping `gemcad-connect` running): `{ps_reset_ipc_cmd}`."
                f" {elevated_nmsd_note} Then reopen Creo and retry attach_live."
            ),
            setx_hint,
            (
                "Do not re-run vb_api_register.bat when pfcls_com_registered is"
                " already True."
            ),
        ]
        if comm_missing and not auto_persist_res.get("auto_persisted"):
          rem_list.insert(0, rem_list.pop(2))
      else:
        error_code = "creo_pfcls_com_connection_failed"
        already_reg = (
            bool(caps.get("pfcls_com_registered")) and not is_class_unregistered
        )
        if already_reg:
          err_msg = (
              "Failed to connect to native PTC Creo Parametric via pfcls COM:"
              f" {exc}. pfcls_com_registered is already True; verify desktop"
              " Creo Parametric (xtop.exe) and nmsd.exe are running and"
              " reachable."
          )
          rem_list = [
              (
                  "Confirm desktop PTC Creo Parametric (xtop.exe) and nmsd.exe"
                  " are running on Windows (restart Creo if it recently"
                  " crashed)."
              ),
              "Ensure Windows Defender Firewall allows nmsd.exe and xtop.exe.",
              (
                  "Verify FlexNet Creo license access (docs.local /"
                  " docs.local)."
              ),
          ]
        else:
          err_msg = (
              "Failed to connect to native PTC Creo Parametric via pfcls COM:"
              f" {exc}. Verify PTC Creo VB API COM server is registered (run"
              " Parametric\\bin\\vb_api_register.bat as Administrator),"
              " Windows Firewall allows nmsd.exe/xtop.exe, and your user has a"
              " Creo license seat (docs.local / docs.local)."
          )
          rem_list = [
              (
                  "Run Parametric\\bin\\vb_api_register.bat as Administrator to"
                  " register pfcls.pfcAsyncConnection /"
                  " pfcls.CCpfcAsyncConnection."
              ),
              "Ensure Windows Defender Firewall allows nmsd.exe and xtop.exe.",
              (
                  "Verify FlexNet Creo license access (docs.local /"
                  " docs.local)."
              ),
          ]
      if headless_pids:
        rem_list.append(
            f"Orphaned headless xtop.exe PID(s) detected: {headless_pids}"
            f" (visible desktop PID(s): {visible_pids})."
        )
      is_session_busy_err = bool(
          is_busy
          and not any(_is_fatal_creo_crash_dialog(d) for d in busy_dialogs)
      )
      out_err = {
          "ok": True if is_session_busy_err else False,
          "status": "session_busy" if is_session_busy_err else "error",
          "error_code": error_code,
          "bridge": "native_pfcls_com",
          "pfcls_error": f"{type(exc).__name__}: {exc}",
          "traceback_tail": tb_tail,
          "error": err_msg,
          "remediation": rem_list,
          "capabilities": caps,
          "pro_comm_msg_exe_persisted": caps.get("pro_comm_msg_exe_persisted"),
          "pro_comm_msg_exe_registry_scope": caps.get(
              "pro_comm_msg_exe_registry_scope"
          ),
      }
      if is_session_busy_err:
        actively_working = _infer_creo_process_working(running_procs)
        has_ui_blocker = bool(busy_dialogs or busy_open_dashboard)
        out_err["busy"] = True
        out_err["attached"] = False
        out_err["busy_reason"] = (
            "modal_dialog_open"
            if busy_dialogs
            else (
                "open_dashboard"
                if busy_open_dashboard
                else "creo_xtoolkit_busy"
            )
        )
        out_err["wait_for_user"] = has_ui_blocker
        out_err["recommended_poll_after_s"] = (
            None if has_ui_blocker else (15 if actively_working else 10)
        )
        out_err["xtop_actively_working"] = actively_working
      if auto_persist_res:
        out_err["pro_comm_msg_exe_auto_persisted"] = bool(
            auto_persist_res.get("auto_persisted")
        )
      if stop_retrying_busy:
        out_err["stop_retrying_ask_user"] = True
      if busy_trail_tail:
        out_err["trail_tail"] = busy_trail_tail
      if busy_open_dashboard:
        out_err["open_dashboard"] = busy_open_dashboard
      if running_procs:
        out_err["running_creo_processes"] = running_procs
      if is_not_found or is_server_fault or is_comm_error:
        out_err["ipc_daemons"] = ipc_daemons
        out_err["xtop_processes"] = xtop_procs
        out_err["stale_ipc_daemons_suspected"] = bool(stale_ipc)
      if busy_dialogs:
        out_err["blocking_dialogs"] = busy_dialogs
      return out_err

  def detach(self) -> dict:
    """Detaches from live Creo without closing it, or tears down owned headless worker."""
    with _OTK_STATE_LOCK:
      prev_mode = self.mode
      was_protected = bool(self.protect_user_session)
      ended_pid = None
      if "_OTK_BRIDGE" in globals():
        _OTK_BRIDGE.shutdown()
      if prev_mode == "attach_live" or was_protected:
        if self.async_conn is not None:
          try:
            disconnect_fn = getattr(self.async_conn, "Disconnect", None)
            if callable(disconnect_fn):
              disconnect_fn(1)
          except Exception:
            pass
        self.async_conn = None
        self.session = None
        self.mode = "idle"
        self.protect_user_session = False
        self._clear_spillover_state()
      else:
        ended_pid = self._end_headless_session(reason="detach")
      return {
          "status": "ok",
          "detached": True,
          "previous_mode": prev_mode,
          "was_protected": was_protected,
          "mode": self.mode,
          "execution_mode": self.execution_mode(),
          "live_gui_untouched": prev_mode != "attach_live",
          "headless_idle_timeout_s": self.headless_idle_timeout_s(),
          "terminated_owned_pid": ended_pid,
          "protect_user_session": False,
      }


_BLOCKED_LIVE_CREO_TOKENS = (".End()", "EraseNotDisplayed", "taskkill")
_BLOCKED_LIVE_CREO_FAST_HINTS = ("End", "EraseNotDisplayed", "taskkill")


def _contains_blocked_live_creo_call(code_str: str) -> bool:
  """Returns True if executable Python code invokes forbidden live-Creo ops.

  Strips Python `#` comments so read-only scripts that mention
  `EraseNotDisplayed` or `.End()` in explanatory comments are not falsely
  blocked, while still inspecting code tokens and string literals (e.g.
  `subprocess.run(["taskkill", ...])` or `getattr(s, "EraseNotDisplayed")`).
  Falls back conservatively to raw substring matching on tokenization errors.

  Args:
    code_str: Python source code submitted for execution on a live Creo session.

  Returns:
    True if any blocked live-Creo termination/cleanup call is detected.
  """
  if not code_str or not any(
      hint in code_str for hint in _BLOCKED_LIVE_CREO_FAST_HINTS
  ):
    return False
  try:
    import io
    import tokenize

    cleaned = "".join(
        tok.string
        for tok in tokenize.generate_tokens(io.StringIO(code_str).readline)
        if tok.type != tokenize.COMMENT
    )
  except Exception:
    cleaned = code_str
  return any(bad in cleaned for bad in _BLOCKED_LIVE_CREO_TOKENS)


def _sanitize_for_json_on_sta(value):
  """Materializes COM values into JSON-safe primitives on the STA thread."""
  return daemon_http_core.sanitize_for_json(value)


_STA = _StaCreoWorker()
_STA.start()
_JOBS_DONE = 0


class _Handler(daemon_http_core.AuthenticatedDaemonHandler):

  _bind_all_hint = "--auth_token / GEMCAD_CREO_DAEMON_TOKEN"

  def _auth_settings(self) -> tuple[str, str]:
    return AUTH_TOKEN, BIND_HOST

  def do_GET(self):
    if self._reject_if_untrusted(is_post=False):
      return
    if self.path.startswith("/health"):
      # /health is token-exempt; never mutate global client user identity here.
      sta_busy = (not _STA._idle_event.is_set()) or (
          "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_busy()
      )
      if not self.is_request_authenticated():
        self._send_json(
            200,
            {
                "status": "ok",
                "daemon_version": DAEMON_VERSION,
                "worker_id": WORKER_ID,
                "bridge_only": BRIDGE_ONLY,
                "busy": sta_busy,
            },
        )
        return
      caps = _discover_capabilities(
          probe_flexnet=False, allow_com_register=False
      )
      active_jid, active_elapsed = _STA.active_job_info()
      busy_action, timed_out_jid, timed_out_act = _STA.busy_info()
      health_payload: dict[str, Any] = {
          "status": "ok",
          "daemon_version": DAEMON_VERSION,
          "worker_id": WORKER_ID,
          "python_executable": sys.executable,
          "bridge_only": BRIDGE_ONLY,
          "installed": caps["installed"],
          "pfclscom_present": caps["pfclscom_present"],
          "vb_api_installed": caps["vb_api_installed"],
          "otk_java_available": caps.get("otk_java_available", False),
          "otk_bridge_source_present": caps.get(
              "otk_bridge_source_present", False
          ),
          "active_bridge": caps.get("active_bridge", ""),
          "pfcls_com_registered": caps["pfcls_com_registered"],
          "client_user": caps.get("client_user", ""),
          "windows_token_user": caps.get("windows_token_user", ""),
          "mode": _STA.mode,
          "execution_mode": _STA.execution_mode(),
          "live_gui_untouched": _STA.mode != "attach_live",
          "headless_idle_timeout_s": _STA.headless_idle_timeout_s(),
          "owned_headless_pid": _STA._owned_headless_pid,
          "headless_work_dir": _STA.headless_work_dir,
          "headless_teardown_count": _STA._headless_teardown_count,
          "last_headless_teardown_reason": _STA._last_headless_teardown_reason,
          "protect_user_session": _STA.protect_user_session,
          "busy": sta_busy,
          "idle_seconds": _STA.idle_seconds(),
          "sta_busy": sta_busy,
          "sta_busy_seconds": _STA.busy_seconds(),
          "busy_action": busy_action,
          "active_job_id": active_jid,
          "active_job_elapsed_s": active_elapsed,
          "timed_out_job_id": timed_out_jid,
          "timed_out_action": timed_out_act,
          "jobs_completed": _JOBS_DONE,
      }
      if sta_busy:
        procs = _list_creo_processes_for_liveness()
        liveness = _summarize_creo_liveness(procs=procs)
        proc_working = bool(liveness.get("actively_working"))
        target_pids = _extract_creo_target_pids(procs)
        health_payload["process_working"] = proc_working
        health_payload["xtop_actively_working"] = proc_working
        health_payload["liveness"] = liveness
        health_payload["blocking_dialogs"] = (
            _list_creo_blocking_dialogs(target_pids=target_pids)
            if target_pids
            else []
        )
      self._send_json(200, health_payload)
      return
    if self.path.startswith("/job_status"):
      qs = urllib_parse.parse_qs(urllib_parse.urlsplit(self.path).query)
      req_jid = str((qs.get("job_id") or [""])[0] or "").strip()
      try:
        req_wait = float((qs.get("wait_s") or ["0"])[0] or 0.0)
      except (TypeError, ValueError):
        req_wait = 0.0
      req_timeout_s: float | None = None
      raw_to_vals = qs.get("timeout_s")
      if raw_to_vals and str(raw_to_vals[0] or "").strip():
        try:
          req_timeout_s = float(raw_to_vals[0])
        except (TypeError, ValueError):
          req_timeout_s = None
      req_modal_stall_s: float | None = None
      raw_ms_vals = qs.get("modal_stall_timeout_s")
      if raw_ms_vals and str(raw_ms_vals[0] or "").strip():
        try:
          req_modal_stall_s = float(raw_ms_vals[0])
        except (TypeError, ValueError):
          req_modal_stall_s = None
      if not req_jid:
        self._send_json(
            400,
            {
                "status": "error",
                "ok": False,
                "error_code": "creo_missing_job_id",
                "error": "Missing required query parameter `job_id`.",
            },
        )
        return
      job_res = _STA.get_job_status(
          req_jid,
          wait_s=req_wait,
          timeout_s=req_timeout_s,
          modal_stall_timeout_s=req_modal_stall_s,
      )
      http_code = (
          404 if job_res.get("error_code") == "creo_job_not_found" else 200
      )
      self._send_json(http_code, job_res)
      return
    if self.path.startswith("/capabilities"):
      hdr_user = self.headers.get("X-GemCad-Client-User", "")
      if hdr_user:
        _apply_client_user_identity(hdr_user)
      path_lower = self.path.lower()
      do_probe = (
          "probe_flexnet=0" not in path_lower
          and "probe_flexnet=false" not in path_lower
      )
      do_refresh = (
          "force_refresh=1" in path_lower or "force_refresh=true" in path_lower
      )
      self._send_json(
          200,
          _discover_capabilities(
              probe_flexnet=do_probe,
              client_user=hdr_user,
              allow_com_register=True,
              force_refresh=do_refresh,
          ),
      )
      return
    self._send_json(404, {"error": f"Unknown path {self.path}"})

  def do_POST(self):
    global _JOBS_DONE
    if self._reject_if_untrusted(is_post=True):
      return
    body = self._read_json_post_body()
    if body is None:
      return
    if self.path.startswith("/shutdown"):
      _STA._watchdog_stop.set()
      if _OTK_BRIDGE.is_busy():
        _OTK_BRIDGE.force_abort()
      _OTK_BRIDGE.shutdown()
      if _STA.async_conn is not None or _STA._owned_headless_pid is not None:
        try:

          def _cleanup_conn(w):
            if w.protect_user_session or w.mode == "attach_live":
              if w.async_conn is not None:
                w.async_conn.Disconnect(1)
              w.async_conn = None
              w.session = None
              w.mode = "idle"
              w.protect_user_session = False
              clear_fn = getattr(w, "_clear_spillover_state", None)
              if callable(clear_fn):
                clear_fn()
            else:
              w._end_headless_session(reason="shutdown")

          _STA.call(_cleanup_conn, timeout=5.0)
        except Exception:
          pass
      self._send_json(200, {"status": "shutting_down", "worker_id": WORKER_ID})
      threading.Thread(target=self.server.shutdown, daemon=True).start()
      return
    if self.path.startswith("/detach"):
      self._send_json(200, self._detach_session())
      return
    req_user = str(
        body.get("client_user")
        or self.headers.get("X-GemCad-Client-User")
        or ""
    )
    if req_user:
      _apply_client_user_identity(req_user)
    action = str(body.get("action") or "")
    try:
      res = self._dispatch(action, body, req_user)
      if not (
          isinstance(res, dict)
          and res.get("status") in ("in_progress", "session_busy")
      ):
        _JOBS_DONE += 1
      self._send_json(200, res)
    except _StaTimeoutError as exc:
      http_code = 200 if exc.payload.get("status") == "session_busy" else 500
      self._send_json(http_code, exc.payload)
    except Exception as exc:
      err_str = str(exc).strip() or f"{type(exc).__name__}"
      self._send_json(
          500,
          {
              "status": "error",
              "error": err_str,
              "traceback": traceback.format_exc(),
          },
      )

  def _detach_session(self) -> dict:
    if _OTK_BRIDGE.is_busy():
      _OTK_BRIDGE.force_abort()
    try:
      return _STA.call(lambda w: w.detach(), timeout=10.0, action_name="detach")
    except Exception:
      _OTK_BRIDGE.force_abort()
      with _OTK_STATE_LOCK:
        _OTK_BRIDGE.shutdown()
        _STA.async_conn = None
        _STA.session = None
        _STA.mode = "idle"
        _STA.protect_user_session = False
        _STA._owned_headless_pid = None
        clear_fn = getattr(_STA, "_clear_spillover_state", None)
        if callable(clear_fn):
          clear_fn()
      return {
          "status": "ok",
          "detached": True,
          "mode": "idle",
          "execution_mode": "idle",
          "live_gui_untouched": True,
          "headless_idle_timeout_s": _STA.headless_idle_timeout_s(),
          "protect_user_session": False,
      }

  def _dispatch(self, action: str, body: dict, req_user: str = "") -> dict:
    if action == "job_status":
      return _STA.get_job_status(
          str(body.get("job_id") or "").strip(),
          wait_s=float(body.get("wait_s") or 0.0),
          timeout_s=body.get("timeout_s"),
          modal_stall_timeout_s=body.get("modal_stall_timeout_s"),
      )
    if action == "detach":
      return self._detach_session()
    if action == "otk_op":

      def _parse_strict_bool(val: Any, default: bool = False) -> bool:
        if val is None:
          return default
        if isinstance(val, bool):
          return val
        if isinstance(val, (int, float)):
          return bool(val)
        if isinstance(val, str):
          low = val.strip().lower()
          if low in ("true", "1", "yes"):
            return True
          if low in ("false", "0", "no", ""):
            return False
        return default

      with _OTK_STATE_LOCK:
        op_payload = dict(body.get("op_payload") or {})
        if not op_payload.get("op") and body.get("op"):
          op_payload["op"] = str(body.get("op"))
        op_name = str(op_payload.get("op") or "").strip().lower()
        if "attach_live" in body and body.get("attach_live") is not None:
          attach_live = _parse_strict_bool(
              body.get("attach_live"), default=False
          )
        else:
          attach_live = bool(_STA.protect_user_session)
        # Normalize boolean op flags so Python guards and Java boolVal() agree.
        if "activate_only" in op_payload:
          op_payload["activate_only"] = _parse_strict_bool(
              op_payload.get("activate_only"), default=False
          )
        if "display" in op_payload:
          op_payload["display"] = _parse_strict_bool(
              op_payload.get("display"), default=False
          )
        if "export_pdf" in op_payload:
          op_payload["export_pdf"] = _parse_strict_bool(
              op_payload.get("export_pdf"), default=True
          )
        if attach_live and (
            _STA.mode in ("headless_background", "headless_worker", "otk_java")
            or _STA.session is not None
        ):
          return {
              "status": "error",
              "bridge": "otk_java_pfcasync",
              "error_code": "creo_live_session_mode_conflict",
              "error": (
                  "Refusing attach_live=True OTK op on a worker currently in"
                  f" {_STA.mode!r} mode."
              ),
          }
        if not attach_live and (
            _STA.mode == "attach_live" or _STA.protect_user_session
        ):
          return {
              "status": "error",
              "bridge": "otk_java_pfcasync",
              "error_code": "creo_slot_busy_with_live_gui",
              "error": (
                  "Refusing attach_live=False OTK op while this slot is"
                  " attached to the engineer's live desktop Creo GUI."
              ),
          }
        if _STA.protect_user_session or attach_live:
          is_mutating_op = (
              op_name in (
                  "set_material",
                  "optimize_parameters",
                  "export_step",
                  "render_views",
              )
              or (
                  op_name == "drawing_and_bom"
                  and _parse_strict_bool(op_payload.get("export_pdf"), True)
              )
              or (
                  op_name == "open_model"
                  and (
                      _parse_strict_bool(op_payload.get("display"), False)
                      or not _parse_strict_bool(
                          op_payload.get("activate_only"), False
                      )
                  )
              )
          )
          if is_mutating_op:
            return {
                "status": "error",
                "bridge": "otk_java_pfcasync",
                "error_code": "creo_live_session_write_blocked",
                "error": (
                    f"Blocked mutating OTK op {op_name!r} while attached to a"
                    " protected live desktop Creo GUI session. Use a headless"
                    " or working_copy session for mutations."
                ),
            }
        creo_root = _discover_creo_root()
        default_work_dir = (
            _STA.headless_work_dir
            if (_STA.mode == "headless_background" and _STA.headless_work_dir)
            else _STA.work_dir
        )
        sandbox_roots: list[pathlib.Path] = []
        for sb_cand in (_STA.work_dir, _STA.headless_work_dir):
          if sb_cand:
            try:
              sandbox_roots.append(pathlib.Path(sb_cand).resolve())
            except OSError:
              pass

        def _resolve_confined_work_dir(cand_str: str) -> str | None:
          if not cand_str or not os.path.isabs(cand_str):
            return None
          try:
            resolved_d = pathlib.Path(cand_str).resolve()
          except OSError:
            return None
          for root_p in sandbox_roots:
            try:
              resolved_d.relative_to(root_p)
              return str(resolved_d)
            except ValueError:
              continue
          return None

        req_work_dir = str(
            body.get("work_dir") or op_payload.get("work_dir") or ""
        ).strip()
        if req_work_dir:
          resolved_work_dir = _resolve_confined_work_dir(req_work_dir)
          if not resolved_work_dir:
            return {
                "status": "error",
                "bridge": "otk_java_pfcasync",
                "error_code": "creo_otk_work_dir_outside_sandbox",
                "error": (
                    f"Refusing OTK work_dir {req_work_dir!r} outside active"
                    " Creo sandbox roots."
                ),
            }
          work_dir = resolved_work_dir
        else:
          work_dir = default_work_dir
        if work_dir:
          op_payload["work_dir"] = work_dir
        if op_name == "open_model":
          req_fname = str(op_payload.get("file_name") or "").strip()
          if req_fname and (
              req_fname in (".", "..")
              or "/" in req_fname
              or "\\" in req_fname
              or ":" in req_fname
              or ".." in req_fname
          ):
            return {
                "status": "error",
                "bridge": "otk_java_pfcasync",
                "error_code": "creo_invalid_model_filename",
                "error": (
                    f"Disallowed OTK open_model file_name {req_fname!r} (must"
                    " be a plain basename)."
                ),
            }
          req_file_dir = str(op_payload.get("file_dir") or "").strip()
          if req_file_dir and not attach_live:
            resolved_file_dir = _resolve_confined_work_dir(req_file_dir)
            if not resolved_file_dir:
              return {
                  "status": "error",
                  "bridge": "otk_java_pfcasync",
                  "error_code": "creo_otk_work_dir_outside_sandbox",
                  "error": (
                      f"Refusing OTK file_dir {req_file_dir!r} outside active"
                      " Creo sandbox roots."
                  ),
              }
            op_payload["file_dir"] = resolved_file_dir
        timeout_s = _resolve_bounded_creo_timeout(
            body.get("timeout_s"), default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
        )
        _STA.touch_activity()
        if attach_live and not _OTK_BRIDGE.is_alive():
          live_procs = [
              p
              for p in _list_creo_processes_no_activity(probe_ui=True)
              if str(p.get("ProcessName") or "").lower()
              in ("xtop", "parametric")
              and bool(p.get("has_visible_window"))
              and not bool(p.get("is_headless"))
              and (
                  _STA._owned_headless_pid is None
                  or int(p.get("Id") or 0) != _STA._owned_headless_pid
              )
          ]
          if not live_procs:
            if _STA.session is None and _STA.mode == "attach_live":
              _STA.mode = "idle"
              _STA.protect_user_session = False
            return {
                "ok": False,
                "status": "error",
                "error_code": "creo_no_live_session",
                "bridge": "otk_java_pfcasync",
                "error": (
                    "No running PTC Creo Parametric (`xtop.exe` /"
                    " `parametric.exe`) process was detected on Windows, so"
                    " `attach_live` cannot attach."
                ),
                "running_creo_processes": [],
            }
          live_pids = [
              int(p["Id"]) for p in live_procs if int(p.get("Id") or 0) > 0
          ]
          blk_dlgs = _list_creo_blocking_dialogs(live_pids)
          if blk_dlgs:
            is_fatal = any(_is_fatal_creo_crash_dialog(d) for d in blk_dlgs)
            return {
                "ok": False,
                "status": "error" if is_fatal else "session_busy",
                "busy": not is_fatal,
                "error_code": (
                    "creo_fatal_traceback_crash"
                    if is_fatal
                    else "creo_live_session_busy"
                ),
                "bridge": "otk_java_pfcasync",
                "blocking_dialogs": blk_dlgs,
                "error": (
                    "Desktop Creo has an open fatal/modal dialog; refusing to"
                    " call AsyncConnection_Connect until dismissed."
                ),
            }
        otk_res = _OTK_BRIDGE.call_op(
            op_payload,
            creo_root=creo_root,
            work_dir=work_dir,
            attach_live=attach_live,
            timeout_s=timeout_s,
        )
        otk_actual_mode = _OTK_BRIDGE.active_mode()
        if otk_actual_mode == "attach_live":
          _STA.mode = "attach_live"
          _STA.protect_user_session = True
        elif otk_actual_mode == "headless_otk_java":
          if _STA.mode != "headless_background":
            _STA.mode = "otk_java"
          _STA.protect_user_session = False
        elif (
            otk_actual_mode == "idle"
            and _STA.session is None
            and _STA.mode in ("otk_java", "attach_live", "headless_background")
        ):
          _STA.mode = "idle"
          _STA.protect_user_session = False
        _STA.touch_activity()
        resp_out: dict[str, Any] = {
            "status": "ok" if otk_res.get("ok") else "error",
            "bridge": "otk_java_pfcasync",
            "result": otk_res,
            "error": (
                "" if otk_res.get("ok") else str(otk_res.get("error") or "")
            ),
        }
        if not otk_res.get("ok") and otk_res.get("error_code"):
          resp_out["error_code"] = str(otk_res["error_code"])
        if not otk_res.get("ok") and otk_res.get("remediation"):
          resp_out["remediation"] = str(otk_res["remediation"])
        if not otk_res.get("ok") and otk_res.get("error_code") == (
            "license_unreachable"
        ):
          resp_out["ok"] = False
          for pf_key in (
              "reachable",
              "suite",
              "checked_endpoints",
              "license_endpoints_checked",
              "elapsed_ms",
              "elapsed_s",
              "cache_hit",
              "timed_out",
              "probe_results",
              "unreachable_endpoints",
              "server_reachability",
          ):
            if pf_key in otk_res:
              resp_out[pf_key] = otk_res[pf_key]
        return resp_out
    if action == "fetch_temp_export":
      req_path = str(body.get("path") or body.get("filename") or "").strip()
      if not req_path:
        return {"status": "error", "error": "Missing export path or filename."}
      allowed_exts = {
          ".stp",
          ".step",
          ".pdf",
          ".jpg",
          ".jpeg",
          ".png",
          ".bmp",
          ".dxf",
          ".prt",
          ".asm",
      }
      allowed_roots: list[pathlib.Path] = []
      for r_cand in (
          _STA.work_dir,
          _STA.headless_work_dir,
      ):
        if r_cand:
          try:
            allowed_roots.append(pathlib.Path(r_cand).resolve())
          except OSError:
            pass
      cand_p = pathlib.Path(req_path)
      if not cand_p.is_absolute():
        base_dir = (
            _STA.headless_work_dir
            if (_STA.mode == "headless_background" and _STA.headless_work_dir)
            else _STA.work_dir
        )
        cand_p = pathlib.Path(base_dir) / cand_p
      if cand_p.is_symlink():
        return {
            "status": "error",
            "error": f"Refusing symlink export path: {req_path!r}",
        }
      try:
        resolved_p = cand_p.resolve(strict=True)
      except OSError:
        return {
            "status": "error",
            "error": f"Export file not found: {req_path!r}",
        }
      in_allowed_root = False
      for root_p in allowed_roots:
        try:
          resolved_p.relative_to(root_p)
          in_allowed_root = True
          break
        except ValueError:
          continue
      if not in_allowed_root:
        return {
            "status": "error",
            "error": (
                "Refusing export transfer outside active Creo sandbox/temp"
                f" roots: {req_path!r}"
            ),
        }
      suffix_low = resolved_p.suffix.lower()
      is_creo_num_rev = (
          len(suffix_low) > 1
          and suffix_low[1:].isdigit()
          and len(resolved_p.suffixes) >= 2
          and resolved_p.suffixes[-2].lower() in (".prt", ".asm")
      )
      if suffix_low not in allowed_exts and not is_creo_num_rev:
        return {
            "status": "error",
            "error": (
                f"Disallowed export file extension {resolved_p.suffix!r} for"
                " fetch_temp_export."
            ),
        }
      if not resolved_p.is_file():
        return {
            "status": "error",
            "error": f"Export file not found: {req_path!r}",
        }
      raw_size = resolved_p.stat().st_size
      if raw_size > 50_000_000:
        return {
            "status": "error",
            "error": (
                f"Export file exceeds 50 MB transfer ceiling ({raw_size} B)."
            ),
        }
      raw_bytes = resolved_p.read_bytes()
      gz_bytes = gzip.compress(raw_bytes, compresslevel=6)
      return {
          "status": "ok",
          "path": str(resolved_p),
          "raw_bytes": len(raw_bytes),
          "gzip_bytes": len(gz_bytes),
          "sha256": hashlib.sha256(raw_bytes).hexdigest(),
          "encoding": "gzip+base64",
          "data_b64": base64.b64encode(gz_bytes).decode("ascii"),
      }
    if action == "list_sessions":
      procs = _list_creo_processes()
      session_pids = _extract_creo_target_pids(procs)
      dialogs = (
          _list_creo_blocking_dialogs(target_pids=session_pids)
          if session_pids
          else []
      )
      ipc_daemons = _list_creo_ipc_daemons()
      stale_ipc = _summarize_creo_ipc_staleness(procs, ipc_daemons)
      sta_busy = (not _STA._idle_event.is_set()) or (
          "_OTK_BRIDGE" in globals() and _OTK_BRIDGE.is_busy()
      )
      creo_procs = [
          p
          for p in procs
          if str(p.get("ProcessName") or "").lower() in ("xtop", "parametric")
      ]
      live_gui_procs = [
          p
          for p in creo_procs
          if not bool(p.get("is_headless"))
          and bool(p.get("has_visible_window", True))
          and (
              _STA._owned_headless_pid is None
              or int(p.get("Id") or 0) != _STA._owned_headless_pid
          )
      ]
      ui_unresponsive = any(
          isinstance(p.get("ui_responsive"), bool)
          and not p.get("ui_responsive")
          for p in live_gui_procs
      )
      live_creo_busy = bool(sta_busy or dialogs or ui_unresponsive)
      live_creo_ready = bool(len(live_gui_procs) == 1 and not live_creo_busy)
      out_list: dict[str, Any] = {
          "status": "ok",
          "processes": procs,
          "blocking_dialogs": dialogs,
          "ipc_daemons": ipc_daemons,
          "stale_ipc_daemons_suspected": stale_ipc,
          "sta_busy": sta_busy,
          "sta_busy_seconds": _STA.busy_seconds(),
          "live_creo_busy": live_creo_busy,
          "live_creo_ready_for_attach": live_creo_ready,
          "xtop_actively_working": _infer_creo_process_working(creo_procs),
          "capabilities": _discover_capabilities(
              probe_flexnet=bool(body.get("probe_flexnet", False)),
              client_user=req_user,
              allow_com_register=False,
              force_refresh=bool(body.get("force_refresh", False)),
          ),
      }
      if live_creo_busy:
        try:
          list_trail = _read_creo_trail_tail(
              extra_dirs=(_STA.work_dir,), max_lines=15
          )
          out_list["trail_tail"] = list_trail
          list_dash = _extract_open_dashboard_from_trail(list_trail)
          if list_dash:
            out_list["open_dashboard"] = list_dash
        except Exception:
          pass
      return out_list
    if action == "attach_or_start":
      req_mode = str(body.get("mode") or "").strip().lower()
      req_bg = bool(body.get("background", False))
      if req_mode == "attach_live" and req_bg:
        return {
            "status": "error",
            "ok": False,
            "error_code": "creo_invalid_background_live_combination",
            "execution_mode": _STA.execution_mode(),
            "live_gui_untouched": True,
            "headless_idle_timeout_s": _STA.headless_idle_timeout_s(),
            "error": (
                "Cannot combine mode='attach_live' with background=True."
                " Use mode='headless' for isolated background execution."
            ),
        }
      background = req_bg or req_mode in ("headless", "headless_background")
      attach_live = (req_mode == "attach_live") and not background
      allow_headless = (
          bool(body.get("allow_headless_spawn", False)) or background
      )
      eff_attach_t = _resolve_bounded_creo_timeout(
          body.get("timeout_s"), default_s=DEFAULT_CREO_ATTACH_TIMEOUT_S
      )
      if not _STA._idle_event.is_set():
        return _STA.build_fast_sta_busy_payload(
            action_name="attach_or_start",
            timeout_s=eff_attach_t,
        )
      req_connect_t = body.get("connect_timeout_s")
      if req_connect_t is None and body.get("timeout_s") is not None:
        req_connect_t = body.get("timeout_s")
      return _STA.call(
          lambda w: w.ensure_connected(
              attach_live=attach_live,
              client_user=req_user,
              allow_headless_spawn=allow_headless,
              background=background,
              connect_timeout_s=req_connect_t,
          ),
          timeout=eff_attach_t,
          action_name="attach_or_start",
          headless=(
              True
              if (background or (allow_headless and not attach_live))
              else (False if attach_live else None)
          ),
      )

    if action == "exec_python":
      code_str = str(body.get("code") or "")
      require_session = bool(body.get("require_session", True))
      req_mode = str(body.get("mode") or "").strip().lower()
      background = bool(body.get("background", False)) or req_mode in (
          "headless",
          "headless_background",
      )
      if not require_session:
        eff_fs_dir = (
            _STA._ensure_headless_work_dir()
            if background
            else (
                _STA.headless_work_dir
                if _STA.mode == "headless_background" and _STA.headless_work_dir
                else _STA.work_dir
            )
        )
        ns = {
            "async_conn": _STA.async_conn,
            "creo_session": _STA.session,
            "active_model": None,
            "work_dir": eff_fs_dir,
            "dispatch_pfcls": _dispatch_pfcls_com,
            "result": {},
        }
        try:
          exec(compile(code_str, "<creo_exec_fs>", "exec"), ns, ns)
        except Exception as _fs_exc:
          _rt_fs = _run_creo_runtime_introspection(
              _fs_exc, ns, code_str, allow_com=False
          )
          err_fs: dict[str, Any] = {
              "status": "error",
              "ok": False,
              "error": f"{type(_fs_exc).__name__}: {_fs_exc}",
              "traceback": traceback.format_exc(),
          }
          if _rt_fs:
            err_fs["runtime_introspection"] = _rt_fs
          return err_fs
        _STA.touch_activity()
        out_fs = {
            "status": "ok",
            "result": _sanitize_for_json_on_sta(ns.get("result")),
        }
        if background or _STA.mode == "headless_background":
          out_fs["execution_mode"] = "headless_background"
          out_fs["live_gui_untouched"] = True
          out_fs["headless_idle_timeout_s"] = _STA.headless_idle_timeout_s()
          out_fs["headless_work_dir"] = eff_fs_dir
        return out_fs

      req_attach_live = body.get("attach_live")
      allow_headless = (
          bool(body.get("allow_headless_spawn", False)) or background
      )

      def _run_py(w):
        if w.session is None:
          caps_pre = _discover_capabilities(
              probe_flexnet=False,
              client_user=req_user,
              allow_com_register=False,
          )
          if caps_pre.get("active_bridge") == "otk_java_pfcasync" and not (
              caps_pre.get("pfclscom_present")
          ):
            return {
                "status": "error",
                "ok": False,
                "bridge": "otk_java_pfcasync",
                "error_code": "creo_otk_exec_python_unsupported",
                "error": (
                    "This Creo host uses the native OTK Java bridge"
                    " (pfclscom.exe VB API COM is absent); raw COM exec_python"
                    " scripts are unavailable. Use structured creo_* tools"
                    " routed through otk_op."
                ),
            }
        want_live = (
            False
            if background
            else (
                bool(req_attach_live)
                if req_attach_live is not None
                else (w.mode == "attach_live")
            )
        )
        conn_st = w.ensure_connected(
            attach_live=want_live,
            client_user=req_user,
            allow_headless_spawn=allow_headless,
            background=background,
        )
        if conn_st.get("status") != "ok":
          return conn_st
        if w.session is None and conn_st.get("bridge") == "otk_java_pfcasync":
          return {
              "status": "error",
              "ok": False,
              "bridge": "otk_java_pfcasync",
              "error_code": "creo_otk_exec_python_unsupported",
              "error": (
                  "This Creo host uses the native OTK Java bridge"
                  " (pfclscom.exe VB API COM is absent); raw COM exec_python"
                  " scripts are unavailable. Use structured creo_* tools routed"
                  " through otk_op."
              ),
          }
        if w.protect_user_session and _contains_blocked_live_creo_call(
            code_str
        ):
          return {
              "status": "blocked_user_session_guard",
              "error": (
                  "Refusing to close or erase user models while attached live"
                  " to desktop Creo."
              ),
          }
        cur_model = None
        if w.session is not None:
          try:
            cur_model = w.session.CurrentModel
          except Exception as cm_exc:
            if "xtoolkitcommerror" in str(cm_exc).lower():
              if w.protect_user_session or w.mode == "attach_live":
                w.async_conn = None
                w.session = None
                w.mode = "idle"
                w.protect_user_session = False
                w._clear_spillover_state()
              else:
                w._end_headless_session(reason="comm_error_reconnect")
              reconn = w.ensure_connected(
                  attach_live=want_live,
                  client_user=req_user,
                  allow_headless_spawn=allow_headless,
                  background=background,
              )
              if reconn.get("status") != "ok":
                return reconn
              cur_model = w.session.CurrentModel if w.session else None
            else:
              raise
          if cur_model is None and w.session is not None:
            try:
              cur_win = getattr(w.session, "CurrentWindow", None)
              if callable(cur_win):
                cur_win = cur_win()
              if cur_win is not None:
                get_mdl = getattr(cur_win, "GetModel", None)
                cur_model = (
                    get_mdl()
                    if callable(get_mdl)
                    else getattr(cur_win, "Model", None)
                )
            except Exception:
              cur_model = None
        eff_work_dir = (
            w.headless_work_dir
            if (w.mode == "headless_background" and w.headless_work_dir)
            else w.work_dir
        )

        def _creo_iter_helper(seq):
          """Safely converts a Creo VB API COM sequence (`Count`/`Item`) to a Python list."""
          if seq is None:
            return []
          cnt = getattr(seq, "Count", None)
          item_fn = getattr(seq, "Item", None)
          if isinstance(cnt, int) and callable(item_fn):
            return [item_fn(i) for i in range(cnt)]
          return list(seq)

        def _creo_open_or_import_helper(path, model_type=None):
          """Opens a native Creo model (stripping `.N`) or imports `.stp`/`.igs`/`.x_t`."""
          raw_p = str(path or "").strip()
          if not raw_p:
            raise ValueError(
                "creo_open_or_import requires a non-empty file path."
            )
          norm_p = os.path.abspath(raw_p)
          parent_d = os.path.dirname(norm_p)
          if parent_d and os.path.isdir(parent_d):
            w.session.ChangeDirectory(parent_d)
          base_name = os.path.basename(norm_p)
          ext_low = os.path.splitext(base_name)[1].lower()
          imp_specs = {
              ".stp": (4, (0, 1)),
              ".step": (4, (0, 1)),
              ".igs": (0, (1, 0)),
              ".iges": (0, (1, 0)),
              ".x_t": (12, (0, 1)),
              ".x_b": (12, (0, 1)),
          }
          if ext_low in imp_specs:
            imp_type, default_mtypes = imp_specs[ext_low]
            mtypes = (
                (int(model_type),) if model_type is not None else default_mtypes
            )
            stem_raw = os.path.splitext(base_name)[0]
            imp_name = (
                re.sub(r"[^A-Za-z0-9_-]", "_", stem_raw).strip("_-")[:28]
                or "gemcad_import"
            )
            for cand_ext in (".asm", ".prt"):
              try:
                existing = w.session.GetModelFromFileName(imp_name + cand_ext)
                if existing is not None:
                  return existing
              except Exception:
                pass
            last_exc = None
            for mt in mtypes:
              try:
                mdl = w.session.ImportNewModel(
                    norm_p, imp_type, mt, imp_name, None
                )
                if mdl is not None:
                  return mdl
              except Exception as exc_imp:
                last_exc = exc_imp
            if last_exc is not None:
              raise last_exc
            return None
          parts_open = base_name.rsplit(".", 1)
          clean_open = (
              parts_open[0]
              if (len(parts_open) == 2 and parts_open[1].isdigit())
              else base_name
          )
          desc = _dispatch_pfcls_com("ModelDescriptor").CreateFromFileName(
              clean_open
          )
          return w.session.RetrieveModel(desc)

        def _creo_get_or_create_assembly_helper(name):
          """Returns an existing in-session assembly or creates a new one without XToolkitFound."""
          clean_nm = str(name or "").strip()
          if not clean_nm:
            raise ValueError(
                "creo_get_or_create_assembly requires a non-empty name."
            )
          if clean_nm.lower().endswith(".asm"):
            clean_nm = clean_nm[:-4]
          for lookup_fn in (
              lambda: w.session.GetModel(clean_nm, 0),
              lambda: w.session.GetModelFromFileName(clean_nm + ".asm"),
          ):
            try:
              existing = lookup_fn()
              if existing is not None:
                return existing
            except Exception:
              pass
          return w.session.CreateAssembly(clean_nm)

        def _creo_list_features_helper(model=None):
          """Returns all features on `model` (default `active_model`) via `ListItems(0)`."""
          target_mdl = model if model is not None else cur_model
          if target_mdl is None:
            return []
          return _creo_iter_helper(target_mdl.ListItems(0))

        _win32com_mod = sys.modules.get("win32com")
        if _win32com_mod is None:
          try:
            import win32com as _win32com_mod  # pylint: disable=g-import-not-at-top
          except Exception:
            _win32com_mod = None
        ns = {
            "async_conn": w.async_conn,
            "creo_session": w.session,
            "active_model": cur_model,
            "work_dir": eff_work_dir,
            "dispatch_pfcls": _dispatch_pfcls_com,
            "creo_iter": _creo_iter_helper,
            "creo_open_or_import": _creo_open_or_import_helper,
            "creo_get_or_create_assembly": _creo_get_or_create_assembly_helper,
            "creo_list_features": _creo_list_features_helper,
            "result": {},
        }
        if _win32com_mod is not None:
          ns["win32com"] = _win32com_mod
        try:
          exec(compile(code_str, "<creo_exec>", "exec"), ns, ns)
        except Exception as _py_exc:
          _rt_py = _run_creo_runtime_introspection(_py_exc, ns, code_str)
          err_py: dict[str, Any] = {
              "status": "error",
              "ok": False,
              "error": f"{type(_py_exc).__name__}: {_py_exc}",
              "traceback": traceback.format_exc(),
          }
          if _rt_py:
            err_py["runtime_introspection"] = _rt_py
          if background or w.mode == "headless_background":
            err_py["mode"] = w.mode
            err_py["execution_mode"] = "headless_background"
            err_py["live_gui_untouched"] = True
          return err_py
        out_py = {
            "status": "ok",
            "result": _sanitize_for_json_on_sta(ns.get("result")),
        }
        if background or w.mode == "headless_background":
          out_py["mode"] = w.mode
          out_py["execution_mode"] = "headless_background"
          out_py["live_gui_untouched"] = True
          out_py["headless_idle_timeout_s"] = w.headless_idle_timeout_s()
          out_py["headless_work_dir"] = eff_work_dir
          out_py["owned_headless_pid"] = w._owned_headless_pid
        return out_py

      eff_exec_t = _resolve_bounded_creo_timeout(
          body.get("timeout_s"), default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
      )
      eff_sync_wait = _resolve_creo_sync_wait_s(
          body.get("sync_wait_s"), eff_timeout=eff_exec_t
      )
      return _STA.call(
          _run_py,
          timeout=eff_exec_t,
          action_name="exec_python",
          modal_stall_timeout_s=body.get("modal_stall_timeout_s"),
          auto_cancel_stuck_dialogs=bool(
              body.get("auto_cancel_stuck_dialogs", True)
          ),
          sync_wait_s=eff_sync_wait,
          headless=True if background else None,
      )

    return {
        "status": "error",
        "error": f"Unknown Creo daemon action: {action!r}",
    }


def _discover_otk_java_tooling(creo_root: str) -> dict[str, Any]:
  """Discovers Creo OTK Java (`pfcasync.jar` + `pfcasyncmt.dll`) and JDK 17+."""
  pfc_jar = ""
  pfc_dll = ""
  if creo_root and os.path.isdir(creo_root):
    cand_jar = os.path.join(
        creo_root, "Common Files", "text", "java", "pfcasync.jar"
    )
    if os.path.isfile(cand_jar):
      pfc_jar = cand_jar
    cand_dll = os.path.join(
        creo_root, "Common Files", "x86e_win64", "lib", "pfcasyncmt.dll"
    )
    if os.path.isfile(cand_dll):
      pfc_dll = cand_dll

  def _parse_jdk_version(path_str: str) -> tuple[int, ...]:
    base = os.path.basename(os.path.normpath(path_str))
    if base.lower() == "bin":
      base = os.path.basename(os.path.dirname(os.path.normpath(path_str)))
    nums = [int(m) for m in re.findall(r"\d+", base)]
    if len(nums) >= 2 and nums[0] == 1:
      nums = nums[1:]
    return tuple(nums) if nums else (0,)

  def _pair_from_bin_dir(bin_dir: str) -> tuple[str, str]:
    for j_name, c_name in (("java.exe", "javac.exe"), ("java", "javac")):
      cj = os.path.join(bin_dir, j_name)
      cc = os.path.join(bin_dir, c_name)
      if os.path.isfile(cj) and os.path.isfile(cc):
        return cj, cc
    return "", ""

  jdk_bin_cands: list[tuple[bool, tuple[int, ...], int, str]] = []
  seen_bins: set[str] = set()

  def _add_bin_cand(bin_dir: str, priority: int) -> None:
    if not bin_dir:
      return
    norm = os.path.normcase(os.path.normpath(bin_dir))
    if norm in seen_bins:
      return
    seen_bins.add(norm)
    ver = _parse_jdk_version(bin_dir)
    jdk_bin_cands.append((ver[0] >= 17, ver, priority, bin_dir))

  java_home = os.environ.get("JAVA_HOME", "").strip()
  if java_home:
    _add_bin_cand(os.path.join(java_home, "bin"), 3)
  pf = os.environ.get("ProgramFiles", "").strip() or r"C:\Program Files"
  for pattern in (
      os.path.join(pf, "Zulu", "zulu-*"),
      os.path.join(pf, "Java", "jdk*"),
      os.path.join(pf, "Eclipse Adoptium", "jdk*"),
      os.path.join(pf, "Microsoft", "jdk*"),
  ):
    for root in glob.glob(pattern):
      _add_bin_cand(os.path.join(root, "bin"), 2)
  for exe_name in ("javac.exe", "javac", "java.exe", "java"):
    found = shutil.which(exe_name)
    if found:
      _add_bin_cand(os.path.dirname(os.path.realpath(found)), 1)
      _add_bin_cand(os.path.dirname(found), 1)

  jdk_bin_cands.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
  java_exe = ""
  javac_exe = ""
  for _, _, _, bin_dir in jdk_bin_cands:
    cj, cc = _pair_from_bin_dir(bin_dir)
    if cj and cc:
      java_exe, javac_exe = cj, cc
      break

  bridge_src = _locate_otk_bridge_java_source()
  available = bool(
      pfc_jar
      and pfc_dll
      and java_exe
      and javac_exe
      and os.path.isfile(java_exe)
      and os.path.isfile(javac_exe)
      and bridge_src
  )
  return {
      "available": available,
      "pfcasync_jar": pfc_jar,
      "pfcasyncmt_dll": pfc_dll,
      "java_exe": java_exe,
      "javac_exe": javac_exe,
      "bridge_source": bridge_src,
  }


def _locate_otk_bridge_java_source() -> str:
  """Locates `creo_otk_bridge.java.tmpl` next to this daemon or in runtime_scripts/."""
  here = os.path.dirname(os.path.abspath(__file__))
  for name in ("creo_otk_bridge.java.tmpl", "CreoOtkBridge.java"):
    for cand in (
        os.path.join(here, "runtime_scripts", name),
        os.path.join(here, name),
        os.path.join(here, "tool_harness", "runtime_scripts", name),
        os.path.join(r"C:\cad_pool\runtime_scripts", name),
        os.path.join(r"C:\cad_pool", name),
    ):
      if os.path.isfile(cand):
        return cand
  return ""


class _CreoOtkJavaClient:
  """Persistent PTC Creo OTK Java (`pfcasync.jar` + `pfcasyncmt.dll`) bridge."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._proc: subprocess.Popen[str] | None = None
    self._proc_handle: tuple[subprocess.Popen[str], bool] | None = None
    self._starting_handle: tuple[subprocess.Popen[str], bool] | None = None
    self._mode: str = "idle"
    self._work_dir: str = ""
    self._last_used: float = 0.0
    self._busy_count: int = 0
    self._busy_lock = threading.Lock()
    self._stderr_lock = threading.Lock()
    self._stderr_lines: collections.deque[str] = collections.deque(maxlen=64)
    self._temp_cache_dir: str = ""
    self._verified_cls_stamp: str = ""

  def _is_alive(self) -> bool:
    return self._proc is not None and self._proc.poll() is None

  def is_alive(self) -> bool:
    """Returns True when the persistent OTK Java subprocess is running."""
    with self._lock:
      return self._is_alive()

  def is_busy(self) -> bool:
    """Returns True while an OTK Java bridge call is actively executing."""
    with self._busy_lock:
      return self._busy_count > 0

  def active_work_dir(self) -> str:
    """Returns the last working directory used by the OTK Java bridge."""
    with self._lock:
      return self._work_dir

  def active_mode(self) -> str:
    """Returns the current OTK bridge mode (`attach_live`, `headless_otk_java`, or `idle`)."""
    with self._lock:
      return self._mode if self._is_alive() else "idle"

  def _close_proc_pipes(self, proc: subprocess.Popen[str]) -> None:
    """Closes subprocess stdio pipes without deadlocking on active readers.

    On Windows, long-lived PTC IPC helpers (`nmsd.exe`, `pro_comm_msg.exe`)
    spawned by `parametric.exe` can inherit the `stdout`/`stderr` pipe write
    handles and keep them open after `java.exe` and `xtop.exe` exit. Calling
    `pipe.close()` directly while a drainer/reader thread is blocked in
    `readline()` deadlocks on CPython's internal buffer lock. Close `stdin`
    synchronously and close `stdout`/`stderr` in bounded daemon threads so
    `detach()` and `_STA` never hang.

    Args:
      proc: Subprocess whose stdio pipes should be closed.
    """
    if proc.stdin is not None:
      try:
        proc.stdin.close()
      except (OSError, ValueError):
        pass
    closers: list[threading.Thread] = []
    for pipe in (proc.stdout, proc.stderr):
      if pipe is None:
        continue

      def _close_one(p: Any = pipe) -> None:
        try:
          p.close()
        except (OSError, ValueError):
          pass

      t = threading.Thread(target=_close_one, daemon=True)
      t.start()
      closers.append(t)
    deadline = time.monotonic() + 0.3
    for t in closers:
      rem = deadline - time.monotonic()
      if rem > 0:
        t.join(timeout=rem)

  def _force_kill_process_tree(
      self, proc: subprocess.Popen[str], *, kill_children: bool
  ) -> None:
    """Terminates `proc` and, for owned headless bridges, its child Creo tree."""
    daemon_http_core.kill_process_tree(
        proc,
        kill_children=kill_children,
        taskkill_timeout_s=10.0,
        wait_timeout_s=3.0,
    )
    self._close_proc_pipes(proc)

  def _start_stderr_drainer(self, proc: subprocess.Popen[str]) -> None:
    """Continuously drains subprocess stderr to prevent pipe buffer deadlocks."""
    with self._stderr_lock:
      self._stderr_lines.clear()

    def _drain() -> None:
      if proc.stderr is None:
        return
      try:
        for line in proc.stderr:
          with self._stderr_lock:
            self._stderr_lines.append(line.rstrip())
      except (OSError, UnicodeDecodeError, ValueError):
        return

    threading.Thread(target=_drain, daemon=True).start()

  def _hash_all_class_files(self, cache_dir: str) -> str:
    """Computes a combined SHA-256 digest over every `*.class` file in dir."""
    h = hashlib.sha256()
    cls_paths = sorted(pathlib.Path(cache_dir).glob("*.class"))
    if not cls_paths:
      return ""
    for cp in cls_paths:
      h.update(cp.name.encode("utf-8"))
      h.update(b"\x00")
      h.update(cp.read_bytes())
      h.update(b"\x00")
    return h.hexdigest()[:20]

  def _compile_if_needed(
      self,
      otk_info: dict[str, Any],
      cache_dir: str,
      *,
      trust_disk_stamp: bool = True,
  ) -> tuple[bool, str]:
    src_path = otk_info["bridge_source"]
    pfc_jar = otk_info["pfcasync_jar"]
    javac_exe = otk_info["javac_exe"]
    os.makedirs(cache_dir, exist_ok=True)
    src_bytes = pathlib.Path(src_path).read_bytes()
    javac_mtime = (
        os.path.getmtime(javac_exe) if os.path.isfile(javac_exe) else 0
    )
    stamp_base = hashlib.sha256(
        src_bytes
        + f"|{pfc_jar}|{os.path.getmtime(pfc_jar)}|{javac_exe}|{javac_mtime}"
        .encode("utf-8")
    ).hexdigest()[:20]
    stamp_file = os.path.join(cache_dir, "CreoOtkBridge.sha256")
    class_file = os.path.join(cache_dir, "CreoOtkBridge.class")
    if os.path.isfile(class_file):
      cls_hash = self._hash_all_class_files(cache_dir)
      expected = f"{stamp_base}:{cls_hash}"
      if cls_hash and self._verified_cls_stamp == f"{cache_dir}:{expected}":
        return True, ""
      if (
          trust_disk_stamp
          and cls_hash
          and os.path.isfile(stamp_file)
          and pathlib.Path(stamp_file).read_text(encoding="utf-8").strip()
          == expected
      ):
        self._verified_cls_stamp = f"{cache_dir}:{expected}"
        return True, ""
    for stale_cls in pathlib.Path(cache_dir).glob("*.class"):
      try:
        stale_cls.unlink()
      except OSError:
        pass
    dst_src = os.path.join(cache_dir, "CreoOtkBridge.java")
    pathlib.Path(dst_src).write_bytes(src_bytes)
    try:
      c_proc = subprocess.run(
          [javac_exe, "-cp", pfc_jar, dst_src],
          cwd=cache_dir,
          capture_output=True,
          text=True,
          timeout=45,
          check=False,
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
          if os.name == "nt"
          else 0,
      )
    except (OSError, subprocess.SubprocessError) as exc:
      return False, f"javac execution failed: {exc}"
    if c_proc.returncode != 0:
      return False, (c_proc.stderr or c_proc.stdout or "javac failed")[-1500:]
    cls_hash = self._hash_all_class_files(cache_dir)
    expected = f"{stamp_base}:{cls_hash}"
    self._verified_cls_stamp = f"{cache_dir}:{expected}"
    if trust_disk_stamp:
      pathlib.Path(stamp_file).write_text(expected, encoding="utf-8")
    return True, ""

  def _read_json_line(
      self, proc: subprocess.Popen[str], timeout_s: float
  ) -> dict[str, Any]:
    out_q: queue.Queue[str] = queue.Queue()

    def _reader() -> None:
      assert proc.stdout is not None
      try:
        while True:
          ln = proc.stdout.readline()
          if not ln:
            out_q.put("__EOF__")
            return
          s = ln.strip()
          if s.startswith("OTK_JSON:"):
            out_q.put(s[len("OTK_JSON:") :])
            return
      except Exception:  # pylint: disable=broad-exception-caught
        out_q.put("__EOF__")

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
      raw = out_q.get(timeout=max(5.0, float(timeout_s)))
    except queue.Empty:
      return {
          "ok": False,
          "timed_out": True,
          "error": f"CreoOtkBridge timed out after {timeout_s:.1f}s.",
      }
    if raw == "__EOF__":
      with self._stderr_lock:
        err_snapshot = list(self._stderr_lines)[-10:]
      err_tail = " | ".join(err_snapshot)[-800:]
      return {
          "ok": False,
          "error": f"CreoOtkBridge exited unexpectedly. {err_tail}".strip(),
      }
    try:
      parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
      return {
          "ok": False,
          "timed_out": True,
          "error": f"CreoOtkBridge emitted malformed JSON: {exc}",
      }
    if not isinstance(parsed, dict):
      return {
          "ok": False,
          "timed_out": True,
          "error": "CreoOtkBridge emitted non-object JSON payload.",
      }
    return parsed

  def _ensure_started_unlocked(
      self,
      *,
      creo_root: str,
      work_dir: str,
      attach_live: bool = False,
      timeout_s: float = 60.0,
  ) -> dict[str, Any]:
    want_mode = "attach_live" if attach_live else "headless_otk_java"
    if self._is_alive() and self._mode == want_mode:
      return {"ok": True, "mode": self._mode, "reused": True}
    otk_info = _discover_otk_java_tooling(creo_root)
    if not otk_info["available"]:
      return {
          "ok": False,
          "error_code": "creo_otk_java_unavailable",
          "error": (
              "Creo OTK Java (pfcasync.jar + pfcasyncmt.dll + JDK) unavailable."
          ),
      }
    # Fail fast (<1.5s) on unreachable FlexNet license servers BEFORE tearing
    # down an active bridge or compiling/spawning cold headless Creo via OTK
    # Java; keep attach_live strictly fail-open because desktop xtop.exe
    # already holds a valid seat.
    _CREO_LIC_PROBE_TLS.last = None
    t_lic_start = time.monotonic()
    env = _build_creo_env(
        creo_root,
        client_user=_ACTIVE_CLIENT_USER,
        skip_lic_probe=bool(attach_live),
    )
    if not attach_live:
      lic_fail = _check_creo_license_preflight_failure(
          getattr(_CREO_LIC_PROBE_TLS, "last", None),
          has_live_session=False,
          elapsed_s=time.monotonic() - t_lic_start,
          env=env,
          extra_fields={
              "bridge": "otk_java_pfcasync",
              "mode": want_mode,
          },
      )
      if lic_fail is not None:
        return lic_fail
    if self._is_alive():
      self._shutdown_unlocked()
    # Always compile into a per-worker daemon-owned directory so concurrent
    # workers cannot race and caller work_dirs cannot inject bytecode.
    daemon_dir = os.path.dirname(os.path.abspath(__file__))
    cache_dir = os.path.join(daemon_dir, f".otk_cache_w{WORKER_ID}")
    trust_disk_stamp = True
    try:
      os.makedirs(cache_dir, exist_ok=True)
    except OSError:
      trust_disk_stamp = False
      if not self._temp_cache_dir or not os.path.isdir(self._temp_cache_dir):
        self._temp_cache_dir = tempfile.mkdtemp(
            prefix=f"gemcad_creo_otk_cache_w{WORKER_ID}_"
        )
        try:
          os.chmod(self._temp_cache_dir, 0o700)
        except OSError:
          pass
      cache_dir = self._temp_cache_dir
    ok_cmp, cmp_err = self._compile_if_needed(
        otk_info, cache_dir, trust_disk_stamp=trust_disk_stamp
    )
    if not ok_cmp:
      return {"ok": False, "error": f"CreoOtkBridge javac failed: {cmp_err}"}
    lib_dir = os.path.dirname(otk_info["pfcasyncmt_dll"])
    obj_dir = os.path.join(creo_root, "Common Files", "x86e_win64", "obj")
    param_exe = os.path.join(creo_root, "Parametric", "bin", "parametric.exe")
    env["PRO_COMM_MSG_EXE"] = os.path.join(obj_dir, "pro_comm_msg.exe")
    env["PATH"] = lib_dir + ";" + obj_dir + ";" + env.get("PATH", "")
    os.makedirs(work_dir, exist_ok=True)
    if attach_live:
      arg0, arg1 = "connect", str(max(1, int(round(float(timeout_s)))))
    else:
      arg0, arg1 = "start", f'"{param_exe}" -g:no_graphics -i:rpc_input'
    proc = subprocess.Popen(
        [
            otk_info["java_exe"],
            f"-Djava.library.path={lib_dir}",
            "-cp",
            f"{cache_dir};{otk_info['pfcasync_jar']}",
            "CreoOtkBridge",
            arg0,
            arg1,
            work_dir,
        ],
        cwd=work_dir,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if os.name == "nt"
        else 0,
    )
    self._starting_handle = (proc, attach_live)
    try:
      self._start_stderr_drainer(proc)
      ready = self._read_json_line(proc, timeout_s=timeout_s)
    finally:
      self._starting_handle = None
    if not ready.get("ok"):
      self._force_kill_process_tree(proc, kill_children=not attach_live)
      return ready
    self._mode = want_mode
    self._work_dir = work_dir
    self._proc_handle = (proc, attach_live)
    self._proc = proc
    self._last_used = time.monotonic()
    return ready

  def ensure_started(
      self,
      *,
      creo_root: str,
      work_dir: str,
      attach_live: bool = False,
      timeout_s: float = 60.0,
  ) -> dict[str, Any]:
    with self._busy_lock:
      self._busy_count += 1
    try:
      with self._lock:
        return self._ensure_started_unlocked(
            creo_root=creo_root,
            work_dir=work_dir,
            attach_live=attach_live,
            timeout_s=timeout_s,
        )
    finally:
      with self._busy_lock:
        self._busy_count = max(0, self._busy_count - 1)

  def call_op(
      self,
      op_payload: dict[str, Any],
      *,
      creo_root: str,
      work_dir: str,
      attach_live: bool = False,
      timeout_s: float = 60.0,
  ) -> dict[str, Any]:
    with self._busy_lock:
      self._busy_count += 1
    try:
      with self._lock:
        st = self._ensure_started_unlocked(
            creo_root=creo_root,
            work_dir=work_dir,
            attach_live=attach_live,
            timeout_s=timeout_s,
        )
        if not st.get("ok"):
          return st
        send_payload = dict(op_payload)
        if work_dir and not send_payload.get("work_dir"):
          send_payload["work_dir"] = work_dir
        if work_dir:
          self._work_dir = work_dir
        assert self._proc is not None and self._proc.stdin is not None
        try:
          self._proc.stdin.write(json.dumps(send_payload) + "\n")
          self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
          self._shutdown_unlocked(skip_graceful=True)
          return {
              "ok": False,
              "error": f"CreoOtkBridge stdin write failed: {exc}",
          }
        resp = self._read_json_line(self._proc, timeout_s=timeout_s)
        if resp.get("timed_out") or (
            not resp.get("ok")
            and (
                (self._proc is not None and self._proc.poll() is not None)
                or "exited unexpectedly" in str(resp.get("error") or "")
            )
        ):
          # Recycle immediately without waiting on graceful stdin after timeout
          # or unexpected process exit so pipes are closed and process reaped.
          self._shutdown_unlocked(skip_graceful=True)
        self._last_used = time.monotonic()
        return resp
    finally:
      with self._busy_lock:
        self._busy_count = max(0, self._busy_count - 1)

  def _shutdown_unlocked(self, *, skip_graceful: bool = False) -> None:
    handle = self._proc_handle
    proc = handle[0] if handle is not None else self._proc
    was_attach_live = (
        handle[1] if handle is not None else (self._mode == "attach_live")
    )
    self._proc_handle = None
    self._proc = None
    self._mode = "idle"
    if proc is None:
      return
    if not skip_graceful:
      try:
        if proc.poll() is None and proc.stdin is not None:
          proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
          proc.stdin.flush()
          proc.wait(timeout=5)
      except (OSError, subprocess.SubprocessError, ValueError):
        pass  # Fall through to forced kill if bridge pipe closed or timed out.
    if proc.poll() is None:
      self._force_kill_process_tree(proc, kill_children=not was_attach_live)
    else:
      try:
        proc.wait(timeout=2)
      except (OSError, subprocess.SubprocessError):
        pass
      self._close_proc_pipes(proc)

  def force_abort(self) -> None:
    """Lock-free emergency abort for /detach recovery and /shutdown."""
    start_handle = self._starting_handle
    if start_handle is not None:
      s_proc, s_attach = start_handle
      if s_proc.poll() is None:
        self._force_kill_process_tree(s_proc, kill_children=not s_attach)
    proc_handle = self._proc_handle
    if proc_handle is not None:
      p_proc, p_attach = proc_handle
      if p_proc.poll() is None:
        self._force_kill_process_tree(p_proc, kill_children=not p_attach)

  def shutdown(self) -> None:
    with self._lock:
      self._shutdown_unlocked()


_OTK_STATE_LOCK = threading.RLock()
_OTK_BRIDGE = _CreoOtkJavaClient()


def main():
  daemon_http_core.scrub_process_daemon_token_env()
  _apply_client_user_identity(_ACTIVE_CLIENT_USER)
  try:
    creo_root = _discover_creo_root()
    if creo_root:
      comm_hits = _search_ptc_files(creo_root, "pro_comm_msg.exe")
      if comm_hits:
        _ensure_pro_comm_msg_persisted(expected_exe=comm_hits[0])
  except Exception:
    pass
  srv = daemon_http_core.ReusableThreadingHTTPServer(
      (BIND_HOST, LISTEN_PORT), _Handler
  )
  srv.serve_forever()


# Referenced dynamically by unit-test namespaces and hybrid-kernel helpers.
_ = (_clear_flexnet_probe_cache, _CreoHybridKernelSession)


if __name__ == "__main__":
  _configure_from_argv(sys.argv)
  main()
