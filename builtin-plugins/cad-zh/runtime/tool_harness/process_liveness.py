"""Cross-platform process-tree activity and liveness monitoring (pure stdlib).

Distinguishes genuinely active long-running CAD/CAE/FEA jobs (advancing CPU,
I/O, RSS, child PIDs, or output/artifact bytes across the full process tree)
from provably wedged zero-activity stalls without ever fabricating stalls when
OS counters are unavailable.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import ctypes
import importlib.util
import os
import pathlib
import subprocess
import sys
import threading
import time
from typing import Any

_daemon_http_core: Any = None
try:
  from tool_harness import daemon_http_core as _daemon_http_core  # pylint: disable=g-import-not-at-top
except ImportError:
  try:
    import daemon_http_core as _daemon_http_core  # type: ignore[import-not-found,no-redef]  # pylint: disable=g-import-not-at-top
  except ImportError:
    _dhc_here = pathlib.Path(__file__).resolve().parent
    for _dhc_cand in (
        _dhc_here / "daemon_http_core.py",
        _dhc_here.parent / "daemon_http_core.py",
    ):
      if _dhc_cand.is_file():
        _dhc_name = "_gemcad_daemon_http_core"
        try:
          _dhc_spec = importlib.util.spec_from_file_location(
              _dhc_name, str(_dhc_cand)
          )
          if _dhc_spec is not None and _dhc_spec.loader is not None:
            _dhc_mod = importlib.util.module_from_spec(_dhc_spec)
            sys.modules[_dhc_name] = _dhc_mod
            try:
              _dhc_spec.loader.exec_module(_dhc_mod)
            except Exception:  # pylint: disable=broad-exception-caught
              sys.modules.pop(_dhc_name, None)
              raise
            _daemon_http_core = _dhc_mod
            break
        except Exception:  # pylint: disable=broad-exception-caught
          _daemon_http_core = None

DEFAULT_IDLE_SUSPECTED_THRESHOLD_S = 15.0
SLEEP_WAKE_GAP_THRESHOLD_S = 15.0
_PROGRESS_TLS = threading.local()
_DARWIN_RUSAGE_INFO_V2 = 2
_WIN_PROCESS_QUERY_LIMITED_INFO = 0x1000
_WIN_TH32CS_SNAPPROCESS = 0x00000002
_WIN_STILL_ACTIVE = 259
_WIN_ERROR_ACCESS_DENIED = 5


class _DarwinMachTimebaseInfo(ctypes.Structure):
  """ABI layout of macOS `mach_timebase_info_data_t` (`mach/mach_time.h`)."""

  _fields_ = [
      ("numer", ctypes.c_uint32),
      ("denom", ctypes.c_uint32),
  ]


class _DarwinRusageInfoV2(ctypes.Structure):
  """ABI layout of macOS `struct rusage_info_v2` (`sys/resource.h`)."""

  _fields_ = [
      ("ri_uuid", ctypes.c_uint8 * 16),
      ("ri_user_time", ctypes.c_uint64),
      ("ri_system_time", ctypes.c_uint64),
      ("ri_pkg_idle_wkups", ctypes.c_uint64),
      ("ri_interrupt_wkups", ctypes.c_uint64),
      ("ri_pageins", ctypes.c_uint64),
      ("ri_wired_size", ctypes.c_uint64),
      ("ri_resident_size", ctypes.c_uint64),
      ("ri_phys_footprint", ctypes.c_uint64),
      ("ri_proc_start_abstime", ctypes.c_uint64),
      ("ri_proc_exit_abstime", ctypes.c_uint64),
      ("ri_child_user_time", ctypes.c_uint64),
      ("ri_child_system_time", ctypes.c_uint64),
      ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
      ("ri_child_interrupt_wkups", ctypes.c_uint64),
      ("ri_child_pageins", ctypes.c_uint64),
      ("ri_child_elapsed_abstime", ctypes.c_uint64),
      ("ri_diskio_bytesread", ctypes.c_uint64),
      ("ri_diskio_byteswritten", ctypes.c_uint64),
  ]


def unbiased_working_clock_s() -> float:
  """Returns monotonic seconds excluding Windows sleep/hibernate time."""
  if _daemon_http_core is not None and hasattr(
      _daemon_http_core, "unbiased_working_clock_s"
  ):
    return float(_daemon_http_core.unbiased_working_clock_s())
  if os.name == "nt":
    try:
      ticks = ctypes.c_uint64(0)
      if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(  # type: ignore[attr-defined]
          ctypes.byref(ticks)
      ):
        return float(ticks.value) / 10_000_000.0
    except (AttributeError, OSError):
      pass
  return time.monotonic()


def detect_sleep_wake_gap(
    prev_wall_s: float,
    prev_work_s: float,
    *,
    now_wall_s: float | None = None,
    now_work_s: float | None = None,
    threshold_s: float = SLEEP_WAKE_GAP_THRESHOLD_S,
) -> float:
  """Detects OS sleep/hibernate by comparing wall-clock vs awake-clock delta.

  Args:
    prev_wall_s: Earlier `time.time()` reading.
    prev_work_s: Earlier `unbiased_working_clock_s()` reading.
    now_wall_s: Optional current `time.time()` reading.
    now_work_s: Optional current `unbiased_working_clock_s()` reading.
    threshold_s: Minimum excess wall-clock seconds over awake seconds treated as
      a sleep/wake gap (clamped to `>= 1.0`).

  Returns:
    Estimated sleep duration in seconds when a sleep/wake gap is detected, else
    `0.0`.
  """
  cur_wall = time.time() if now_wall_s is None else float(now_wall_s)
  cur_work = (
      unbiased_working_clock_s() if now_work_s is None else float(now_work_s)
  )
  wall_delta = cur_wall - float(prev_wall_s)
  work_delta = max(0.0, cur_work - float(prev_work_s))
  if wall_delta <= 0.0:
    return 0.0
  gap_s = wall_delta - work_delta
  if gap_s >= max(1.0, float(threshold_s)):
    return round(gap_s, 1)
  return 0.0


def set_active_progress_reporter(
    reporter: Callable[[str, float | None, float | None], None] | None,
) -> Callable[[str, float | None, float | None], None] | None:
  """Binds a thread-local live progress callback and returns the prior one."""
  prev = getattr(_PROGRESS_TLS, "reporter", None)
  _PROGRESS_TLS.reporter = reporter
  return prev


def get_active_progress_reporter() -> (
    Callable[[str, float | None, float | None], None] | None
):
  """Returns the active thread-local live progress callback, or `None`."""
  return getattr(_PROGRESS_TLS, "reporter", None)


def bind_watchdog_thread_context(
    os_tools_mod: Any,
    cancel_event: Any,
    entry: Any,
) -> Callable[[], None]:
  """Binds cancel event and progress reporter for a watchdog worker thread."""
  prev_cancel = None
  set_cancel_fn = None
  if cancel_event is not None and os_tools_mod is not None:
    set_cancel_fn = getattr(os_tools_mod, "set_active_cancel_event", None)
    get_cancel_fn = getattr(os_tools_mod, "get_active_cancel_event", None)
    if callable(get_cancel_fn):
      prev_cancel = get_cancel_fn()
    if callable(set_cancel_fn):
      set_cancel_fn(cancel_event)
  restore_progress = (
      bind_entry_progress_reporter(entry) if entry is not None else None
  )

  def _restore() -> None:
    if callable(restore_progress):
      restore_progress()
    if callable(set_cancel_fn):
      set_cancel_fn(prev_cancel)

  return _restore


def bind_entry_progress_reporter(
    entry: Any,
) -> Callable[[], None]:
  """Binds a thread-local reporter for `entry` and returns a restore hook."""

  def _update(
      msg: str,
      progress_val: float | None = None,
      total_val: float | None = None,
  ) -> None:
    entry.progress_state = (msg, progress_val, total_val)

  prev = set_active_progress_reporter(_update)

  def _restore() -> None:
    set_active_progress_reporter(prev)

  return _restore


def report_active_progress(
    message: str,
    *,
    progress: float | None = None,
    total: float | None = None,
) -> None:
  """Reports live healthy tool progress to the active MCP call if present."""
  reporter = getattr(_PROGRESS_TLS, "reporter", None)
  if callable(reporter) and message:
    try:
      reporter(str(message), progress, total)
    except Exception:  # pylint: disable=broad-exception-caught
      pass


def resolve_optional_stall_timeout(
    explicit_s: float | None,
    env_var: str,
    default_s: float | None,
    *,
    minimum_s: float = 2.0,
) -> float | None:
  """Resolves an optional stall timeout (`<= 0` or `'off'` disables it)."""
  if explicit_s is not None:
    try:
      val = float(explicit_s)
    except (TypeError, ValueError):
      return default_s
    return max(minimum_s, val) if val > 0.0 else None
  raw = os.environ.get(env_var, "").strip()
  if raw:
    if raw.lower() in ("0", "off", "false", "none", "disabled"):
      return None
    try:
      val = float(raw)
    except ValueError:
      return default_s
    return max(minimum_s, val) if val > 0.0 else None
  if default_s is None or default_s <= 0.0:
    return None
  return max(minimum_s, float(default_s))


def _collect_linux_proc_tree(root_pid: int) -> dict[str, Any]:
  """Samples aggregate CPU, I/O, and RSS for `root_pid` + descendants via /proc."""
  pid_int = int(root_pid or 0)
  if pid_int <= 0 or not os.path.isdir("/proc"):
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}

  try:
    clk_tck = float(os.sysconf("SC_CLK_TCK"))
    if clk_tck <= 0.0:
      clk_tck = 100.0
  except (AttributeError, OSError, ValueError):
    clk_tck = 100.0
  try:
    page_size = int(os.sysconf("SC_PAGE_SIZE"))
    if page_size <= 0:
      page_size = 4096
  except (AttributeError, OSError, ValueError):
    page_size = 4096

  children_by_ppid: dict[int, list[int]] = {}
  stat_by_pid: dict[int, tuple[str, float, int]] = {}
  try:
    entries = os.listdir("/proc")
  except OSError:
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}

  for name in entries:
    if not name.isdigit():
      continue
    pid_val = int(name)
    try:
      with open(
          f"/proc/{pid_val}/stat", "r", encoding="ascii", errors="replace"
      ) as f:
        raw_stat = f.read()
    except OSError:
      continue
    rparen = raw_stat.rfind(")")
    if rparen < 0:
      continue
    fields = raw_stat[rparen + 2 :].split()
    if len(fields) < 22:
      continue
    state_ch = fields[0]
    try:
      ppid_val = int(fields[1])
      utime = int(fields[11])
      stime = int(fields[12])
      rss_pages = max(0, int(fields[21]))
    except ValueError:
      continue
    children_by_ppid.setdefault(ppid_val, []).append(pid_val)
    stat_by_pid[pid_val] = (
        state_ch,
        (utime + stime) / clk_tck,
        rss_pages * page_size,
    )

  root_entry = stat_by_pid.get(pid_int)
  if root_entry is None or root_entry[0] == "Z":
    return {
        "available": False,
        "root_pid": pid_int,
        "root_alive": False,
        "pids": [pid_int],
        "proc_tree_count": 0,
        "cpu_time_s": 0.0,
        "io_total_bytes": 0,
        "rss_bytes": 0,
    }

  tree_pids: list[int] = [pid_int]
  seen: set[int] = {pid_int}
  idx = 0
  while idx < len(tree_pids):
    cur_p = tree_pids[idx]
    idx += 1
    for ch in children_by_ppid.get(cur_p, ()):
      if ch not in seen:
        seen.add(ch)
        tree_pids.append(ch)

  total_cpu_s = 0.0
  total_rss_bytes = 0
  total_io_bytes = 0
  io_counters_available = False
  live_pids: list[int] = []
  for p in tree_pids:
    entry = stat_by_pid.get(p)
    if entry is None or entry[0] == "Z":
      continue
    live_pids.append(p)
    total_cpu_s += entry[1]
    total_rss_bytes += entry[2]
    try:
      with open(
          f"/proc/{p}/io", "r", encoding="ascii", errors="replace"
      ) as f_io:
        for line in f_io:
          if line.startswith(("rchar:", "wchar:")):
            parts = line.split(":", 1)
            if len(parts) == 2:
              total_io_bytes += max(0, int(parts[1].strip()))
              io_counters_available = True
    except (OSError, ValueError):
      pass

  return {
      "available": bool(live_pids),
      "root_pid": pid_int,
      "root_alive": True,
      "pids": live_pids or [pid_int],
      "proc_tree_count": len(live_pids),
      "cpu_time_s": round(total_cpu_s, 4),
      "io_total_bytes": int(total_io_bytes),
      "io_counters_available": io_counters_available,
      "rss_bytes": int(total_rss_bytes),
  }


def _parse_ps_cputime_s(raw: str) -> float:
  """Parses `ps` `[[dd-]hh:]mm:ss[.ff]` CPU time strings into seconds."""
  text = str(raw or "").strip()
  if not text:
    return 0.0
  days = 0
  if "-" in text:
    d_part, text = text.split("-", 1)
    try:
      days = int(d_part)
    except ValueError:
      return 0.0
  parts = text.split(":")
  try:
    if len(parts) == 3:
      return (
          days * 86400.0
          + int(parts[0]) * 3600.0
          + int(parts[1]) * 60.0
          + float(parts[2])
      )
    if len(parts) == 2:
      return days * 86400.0 + int(parts[0]) * 60.0 + float(parts[1])
    if len(parts) == 1:
      return days * 86400.0 + float(parts[0])
  except ValueError:
    return 0.0
  return 0.0


def _sample_darwin_rusage_v2(
    pids: Sequence[int],
) -> dict[int, tuple[float, int, int]]:
  """Samples `(cpu_s, io_bytes, rss_bytes)` per PID via macOS `proc_pid_rusage`.

  Uses `libSystem.B.dylib` `proc_pid_rusage(..., RUSAGE_INFO_V2, ...)` and
  `mach_timebase_info` to convert Mach absolute ticks into seconds on both
  Apple Silicon (`125/3` ns/tick) and Intel (`1` ns/tick).

  Args:
    pids: Process IDs to sample.

  Returns:
    Mapping from PID to `(cpu_time_s, io_total_bytes, rss_bytes)` for each PID
    where `proc_pid_rusage` succeeded; empty dict on non-macOS hosts or if
    `libSystem.B.dylib` cannot be queried.
  """
  if sys.platform != "darwin" or not pids:
    return {}
  cdll_cls: Any = getattr(ctypes, "CDLL", None)
  if not callable(cdll_cls):
    return {}
  lib: Any = None
  for lib_name in ("/usr/lib/libSystem.B.dylib", "libSystem.B.dylib"):
    try:
      lib = cdll_cls(lib_name)
      break
    except OSError:
      continue
  if lib is None:
    return {}
  proc_pid_rusage: Any = getattr(lib, "proc_pid_rusage", None)
  if not callable(proc_pid_rusage):
    return {}
  rusage_fn: Any = proc_pid_rusage
  try:
    rusage_fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    rusage_fn.restype = ctypes.c_int
  except (AttributeError, TypeError):
    pass

  tick_to_s = 1e-9
  mach_timebase_info: Any = getattr(lib, "mach_timebase_info", None)
  if callable(mach_timebase_info):
    timebase_fn: Any = mach_timebase_info
    try:
      timebase_fn.argtypes = [ctypes.POINTER(_DarwinMachTimebaseInfo)]
      timebase_fn.restype = ctypes.c_int
    except (AttributeError, TypeError):
      pass
    try:
      timebase = _DarwinMachTimebaseInfo()
      if (
          timebase_fn(ctypes.byref(timebase)) == 0
          and int(timebase.numer) > 0
          and int(timebase.denom) > 0
      ):
        tick_to_s = (float(timebase.numer) / float(timebase.denom)) / 1e9
    except (OSError, TypeError, ValueError):
      tick_to_s = 1e-9

  results: dict[int, tuple[float, int, int]] = {}
  for pid in pids:
    pid_int = int(pid or 0)
    if pid_int <= 0:
      continue
    info = _DarwinRusageInfoV2()
    try:
      rc = int(rusage_fn(pid_int, _DARWIN_RUSAGE_INFO_V2, ctypes.byref(info)))
    except (OSError, TypeError, ValueError):
      continue
    if rc != 0:
      continue
    cpu_ticks = int(info.ri_user_time) + int(info.ri_system_time)
    cpu_s = max(0.0, float(cpu_ticks) * tick_to_s)
    io_bytes = max(
        0,
        int(info.ri_diskio_bytesread) + int(info.ri_diskio_byteswritten),
    )
    rss_bytes = max(0, int(info.ri_resident_size))
    results[pid_int] = (cpu_s, io_bytes, rss_bytes)
  return results


def _collect_posix_ps_tree(root_pid: int) -> dict[str, Any]:
  """Samples POSIX (macOS) process-tree CPU/IO/RSS via `ps` + `proc_pid_rusage`."""
  pid_int = int(root_pid or 0)
  if pid_int <= 0:
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}
  try:
    proc = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,stat=,cputime=,rss="],
        capture_output=True,
        text=True,
        check=False,
        timeout=2.0,
    )
  except (OSError, subprocess.SubprocessError):
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}
  if proc.returncode != 0 or not proc.stdout:
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}

  children_by_ppid: dict[int, list[int]] = {}
  metrics_by_pid: dict[int, tuple[float, int]] = {}
  for line in proc.stdout.splitlines():
    cols = line.split()
    if len(cols) < 5:
      continue
    if cols[2].startswith("Z"):
      continue
    try:
      p_val = int(cols[0])
      pp_val = int(cols[1])
      cpu_s = _parse_ps_cputime_s(cols[3])
      rss_b = max(0, int(cols[4])) * 1024
    except ValueError:
      continue
    children_by_ppid.setdefault(pp_val, []).append(p_val)
    metrics_by_pid[p_val] = (cpu_s, rss_b)

  if pid_int not in metrics_by_pid:
    return {
        "available": False,
        "root_pid": pid_int,
        "root_alive": False,
        "pids": [pid_int],
        "proc_tree_count": 0,
        "cpu_time_s": 0.0,
        "io_total_bytes": 0,
        "io_counters_available": False,
        "rss_bytes": 0,
    }

  tree_pids: list[int] = [pid_int]
  seen: set[int] = {pid_int}
  idx = 0
  while idx < len(tree_pids):
    cur_p = tree_pids[idx]
    idx += 1
    for ch in children_by_ppid.get(cur_p, ()):
      if ch not in seen:
        seen.add(ch)
        tree_pids.append(ch)

  darwin_rusage = _sample_darwin_rusage_v2(tree_pids)
  total_cpu_s = 0.0
  total_io_bytes = 0
  total_rss_bytes = 0
  for p in tree_pids:
    rusage_m = darwin_rusage.get(p)
    ps_m = metrics_by_pid.get(p)
    if rusage_m is not None:
      total_cpu_s += rusage_m[0]
      total_io_bytes += rusage_m[1]
      total_rss_bytes += (
          rusage_m[2]
          if rusage_m[2] > 0
          else (ps_m[1] if ps_m is not None else 0)
      )
    elif ps_m is not None:
      total_cpu_s += ps_m[0]
      total_rss_bytes += ps_m[1]
  return {
      "available": True,
      "root_pid": pid_int,
      "root_alive": True,
      "pids": tree_pids,
      "proc_tree_count": len(tree_pids),
      "cpu_time_s": round(total_cpu_s, 4),
      "io_total_bytes": int(total_io_bytes),
      "io_counters_available": bool(darwin_rusage),
      "rss_bytes": int(total_rss_bytes),
  }


def _collect_win32_proc_tree(root_pid: int) -> dict[str, Any]:
  """Samples aggregate Win32 process-tree CPU and Read/Write/Other I/O bytes."""
  pid_int = int(root_pid or 0)
  if os.name != "nt" or pid_int <= 0:
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll_cls):
      return {"available": False, "root_pid": pid_int, "pids": [pid_int]}
    k32: Any = win_dll_cls("kernel32", use_last_error=True)

    class _Pe32W(ctypes.Structure):
      _fields_ = [
          ("dwSize", wintypes.DWORD),
          ("cntUsage", wintypes.DWORD),
          ("th32ProcessID", wintypes.DWORD),
          ("th32DefaultHeapID", ctypes.c_size_t),
          ("th32ModuleID", wintypes.DWORD),
          ("cntThreads", wintypes.DWORD),
          ("th32ParentProcessID", wintypes.DWORD),
          ("pcPriClassBase", wintypes.LONG),
          ("dwFlags", wintypes.DWORD),
          ("szExeFile", wintypes.WCHAR * 260),
      ]

    class _IoCounters(ctypes.Structure):
      _fields_ = [
          ("ReadOperationCount", ctypes.c_uint64),
          ("WriteOperationCount", ctypes.c_uint64),
          ("OtherOperationCount", ctypes.c_uint64),
          ("ReadTransferCount", ctypes.c_uint64),
          ("WriteTransferCount", ctypes.c_uint64),
          ("OtherTransferCount", ctypes.c_uint64),
      ]

    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetProcessIoCounters.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL

    children_by_ppid: dict[int, list[int]] = {}
    snap = k32.CreateToolhelp32Snapshot(_WIN_TH32CS_SNAPPROCESS, 0)
    invalid_h = ctypes.c_void_p(-1).value
    if snap and snap != invalid_h:
      try:
        pe = _Pe32W()
        pe.dwSize = ctypes.sizeof(_Pe32W)  # pylint: disable=invalid-name
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
          cpid = int(pe.th32ProcessID)
          ppid = int(pe.th32ParentProcessID)
          if cpid > 0:
            children_by_ppid.setdefault(ppid, []).append(cpid)
          ok = k32.Process32NextW(snap, ctypes.byref(pe))
      finally:
        k32.CloseHandle(snap)

    tree_pids: list[int] = [pid_int]
    seen: set[int] = {pid_int}
    idx = 0
    while idx < len(tree_pids):
      cur_p = tree_pids[idx]
      idx += 1
      for ch in children_by_ppid.get(cur_p, ()):
        if ch not in seen:
          seen.add(ch)
          tree_pids.append(ch)

    total_cpu_s = 0.0
    total_io_bytes = 0
    io_counters_available = False
    sampled_pids: list[int] = []
    root_alive: bool | None = None
    for p in tree_pids:
      h_proc = k32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFO, False, p)
      if not h_proc:
        if p == pid_int:
          get_last_err: Any = getattr(ctypes, "get_last_error", None)
          last_err = int(get_last_err()) if callable(get_last_err) else 0
          if last_err != _WIN_ERROR_ACCESS_DENIED:
            root_alive = False
        continue
      try:
        ec = wintypes.DWORD(0)
        alive_p = bool(
            k32.GetExitCodeProcess(h_proc, ctypes.byref(ec))
            and int(ec.value) == _WIN_STILL_ACTIVE
        )
        if p == pid_int:
          root_alive = alive_p
        if not alive_p:
          continue
        ft_c = wintypes.FILETIME()
        ft_e = wintypes.FILETIME()
        ft_k = wintypes.FILETIME()
        ft_u = wintypes.FILETIME()
        got_metric = False
        if k32.GetProcessTimes(
            h_proc,
            ctypes.byref(ft_c),
            ctypes.byref(ft_e),
            ctypes.byref(ft_k),
            ctypes.byref(ft_u),
        ):
          k100 = (int(ft_k.dwHighDateTime) << 32) | int(ft_k.dwLowDateTime)
          u100 = (int(ft_u.dwHighDateTime) << 32) | int(ft_u.dwLowDateTime)
          total_cpu_s += (k100 + u100) / 1e7
          got_metric = True
        io_c = _IoCounters()
        if k32.GetProcessIoCounters(h_proc, ctypes.byref(io_c)):
          total_io_bytes += (
              int(io_c.ReadTransferCount)
              + int(io_c.WriteTransferCount)
              + int(io_c.OtherTransferCount)
          )
          io_counters_available = True
          got_metric = True
        if got_metric:
          sampled_pids.append(p)
      finally:
        k32.CloseHandle(h_proc)

    return {
        "available": bool(sampled_pids),
        "root_pid": pid_int,
        "root_alive": True if root_alive is None else root_alive,
        "pids": sampled_pids or [pid_int],
        "proc_tree_count": len(sampled_pids),
        "cpu_time_s": round(total_cpu_s, 4),
        "io_total_bytes": int(total_io_bytes),
        "io_counters_available": io_counters_available,
        "rss_bytes": 0,
    }
  except Exception:  # pylint: disable=broad-exception-caught
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}


def sample_process_tree_activity(root_pid: int) -> dict[str, Any]:
  """Samples cross-platform process-tree CPU, I/O, RSS, and descendant PIDs."""
  pid_int = int(root_pid or 0)
  if pid_int <= 0:
    return {"available": False, "root_pid": pid_int, "pids": []}
  if os.name == "nt":
    return _collect_win32_proc_tree(pid_int)
  if os.path.isdir("/proc"):
    return _collect_linux_proc_tree(pid_int)
  return _collect_posix_ps_tree(pid_int)


class ProcessTreeActivityMonitor:
  """Tracks process-tree compute progress vs provable zero-activity stalls."""

  def __init__(
      self,
      *,
      engine: str,
      root_pid: int,
      idle_stall_timeout_s: float | None = None,
      idle_suspected_threshold_s: float = DEFAULT_IDLE_SUSPECTED_THRESHOLD_S,
      started_mono: float | None = None,
      enable_output_spin_detection: bool = True,
      spin_confirm_growth_polls: int = 2,
  ) -> None:
    self.engine = str(engine or "subprocess")
    self.root_pid = int(root_pid or 0)
    self.idle_stall_timeout_s = idle_stall_timeout_s
    self.idle_suspected_threshold_s = max(
        1.0, float(idle_suspected_threshold_s)
    )
    self.started_mono = (
        float(started_mono)
        if started_mono is not None
        else unbiased_working_clock_s()
    )
    self._last_active_mono = self.started_mono
    self._prev_cpu_s: float | None = None
    self._prev_io_bytes: int | None = None
    self._prev_rss_bytes: int | None = None
    self._prev_pids: frozenset[int] | None = None
    self._baseline_cpu_s: float | None = None
    self._baseline_io_bytes: int | None = None
    self._baseline_rss_bytes: int | None = None
    self._baseline_pids: frozenset[int] | None = None
    self._prev_output_bytes: int = 0
    self._prev_activity_mtime: float = 0.0
    self._sample_count: int = 0
    self.sleep_wake_count: int = 0
    self.sleep_wake_total_s: float = 0.0
    self._spin_tracker: Any = None
    if (
        enable_output_spin_detection
        and _daemon_http_core is not None
        and hasattr(_daemon_http_core, "RepeatingOutputSpinTracker")
    ):
      self._spin_tracker = _daemon_http_core.RepeatingOutputSpinTracker(
          min_confirm_growth_polls=spin_confirm_growth_polls
      )
    self.last_snapshot: dict[str, Any] = {}

  def record_sleep_wake(
      self,
      *,
      sleep_gap_s: float = 0.0,
      now_mono: float | None = None,
  ) -> None:
    """Resets idle-stall tracking after an OS sleep/wake gap."""
    now = (
        float(now_mono) if now_mono is not None else unbiased_working_clock_s()
    )
    self._last_active_mono = now
    self.sleep_wake_count += 1
    if sleep_gap_s > 0.0:
      self.sleep_wake_total_s += float(sleep_gap_s)
    if self._spin_tracker is not None:
      self._spin_tracker.reset()

  def record_sample(
      self,
      sample: Mapping[str, Any],
      *,
      output_bytes: int = 0,
      extra_activity_mtime: float = 0.0,
      output_tail: str | Sequence[str] = "",
      output_stream_bytes: Sequence[int] | None = None,
      now_mono: float | None = None,
  ) -> dict[str, Any]:
    """Records one OS process-tree sample and computes liveness state."""
    now = (
        float(now_mono) if now_mono is not None else unbiased_working_clock_s()
    )
    elapsed_s = max(0.0, now - self.started_mono)
    avail = bool(sample.get("available"))
    cur_cpu = float(sample.get("cpu_time_s") or 0.0)
    cur_io = int(sample.get("io_total_bytes") or 0)
    cur_rss = int(sample.get("rss_bytes") or 0)
    cur_pids = frozenset(
        int(p) for p in sample.get("pids") or () if int(p or 0) > 0
    )
    out_bytes = max(0, int(output_bytes or 0))
    act_mtime = float(extra_activity_mtime or 0.0)

    cpu_delta_s = (
        max(0.0, cur_cpu - self._prev_cpu_s)
        if avail and self._prev_cpu_s is not None
        else 0.0
    )
    io_delta_bytes = (
        max(0, cur_io - self._prev_io_bytes)
        if avail and self._prev_io_bytes is not None
        else 0
    )
    out_delta_bytes = max(0, out_bytes - self._prev_output_bytes)
    mtime_changed = act_mtime > self._prev_activity_mtime > 0.0 or (
        act_mtime > 0.0 and self._prev_activity_mtime == 0.0
    )
    pids_changed = False
    rss_changed = False
    made_progress = False

    if self._sample_count == 0:
      made_progress = True
    else:
      if out_delta_bytes > 0 or mtime_changed:
        made_progress = True
      if avail:
        if self._baseline_cpu_s is not None:
          if abs(cur_cpu - self._baseline_cpu_s) > 0.01:
            made_progress = True
        else:
          made_progress = True
        if self._baseline_io_bytes is not None:
          if cur_io != self._baseline_io_bytes:
            made_progress = True
        else:
          made_progress = True
        if (
            self._baseline_rss_bytes is not None
            and abs(cur_rss - self._baseline_rss_bytes) > 65536
        ):
          rss_changed = True
          made_progress = True
        if self._baseline_pids is not None and cur_pids != self._baseline_pids:
          pids_changed = True
          made_progress = True
      else:
        # Never fabricate an idle stall when OS counters are unavailable.
        made_progress = True

    if made_progress:
      self._last_active_mono = now
    self._sample_count += 1
    self._prev_output_bytes = out_bytes
    if act_mtime > self._prev_activity_mtime:
      self._prev_activity_mtime = act_mtime
    if avail:
      self._prev_cpu_s = cur_cpu
      self._prev_io_bytes = cur_io
      self._prev_rss_bytes = cur_rss
      self._prev_pids = cur_pids
      if made_progress or self._baseline_cpu_s is None:
        self._baseline_cpu_s = cur_cpu
        self._baseline_io_bytes = cur_io
        self._baseline_rss_bytes = cur_rss
        self._baseline_pids = cur_pids

    idle_streak_s = max(0.0, now - self._last_active_mono) if avail else 0.0
    stall_reason = ""
    stall_message = ""
    spin_hit: dict[str, Any] | None = None
    if self._spin_tracker is not None:
      if isinstance(output_tail, str):
        raw_tails: tuple[str, ...] = (output_tail,) if output_tail else ()
      elif output_tail:
        raw_tails = tuple(str(t or "") for t in output_tail)
      else:
        raw_tails = ()
      eff_stream_bytes: tuple[int, ...] | None = None
      if output_stream_bytes is not None and len(output_stream_bytes) == len(
          raw_tails
      ):
        eff_stream_bytes = tuple(
            max(0, int(b or 0)) for b in output_stream_bytes
        )
      if any(raw_tails):
        spin_hit = self._spin_tracker.observe(
            *raw_tails,
            total_output_bytes=out_bytes,
            stream_bytes=eff_stream_bytes,
            artifact_progressed=mtime_changed,
        )
      elif mtime_changed:
        self._spin_tracker.reset()

    if spin_hit is not None:
      spin_unit = str(
          spin_hit.get("unit_display") or spin_hit.get("unit") or ""
      ).strip()
      spin_repeats = int(spin_hit.get("repeats") or 0)
      stall_reason = "repeating_output_spin"
      stall_message = (
          f"{self.engine} (pid={self.root_pid}) entered a repeating output spin"
          f" ({spin_unit!r} repeated {spin_repeats}+ times across consecutive"
          " polls with zero artifact progress); aborted fast instead of waiting"
          " for the full execution timeout."
      )
    elif (
        avail
        and self._sample_count >= 2
        and self.idle_stall_timeout_s is not None
        and elapsed_s >= self.idle_stall_timeout_s
        and idle_streak_s >= self.idle_stall_timeout_s
    ):
      stall_reason = "idle_stall_timeout"
      stall_message = (
          f"{self.engine} (pid={self.root_pid}) stalled with zero CPU, I/O,"
          f" RSS, and output progress across {max(1, len(cur_pids))}"
          f" process(es) for {idle_streak_s:.1f}s (threshold"
          f" {self.idle_stall_timeout_s:.1f}s); aborted fast instead of"
          " waiting for the full execution timeout."
      )

    if stall_reason == "repeating_output_spin":
      state = "output_spin_stalled"
    elif stall_reason:
      state = "idle_stalled"
    elif avail and idle_streak_s >= self.idle_suspected_threshold_s:
      state = "idle_suspected"
    elif avail:
      state = "computing"
    else:
      state = "unknown"

    process_working = bool(
        not stall_reason
        and (
            cpu_delta_s > 0.01
            or io_delta_bytes > 0
            or out_delta_bytes > 0
            or mtime_changed
            or pids_changed
            or rss_changed
            or (avail and idle_streak_s < 5.0)
        )
    )
    snap: dict[str, Any] = {
        "engine": self.engine,
        "root_pid": self.root_pid,
        "state": state,
        "metrics_available": avail,
        "process_working": process_working,
        "elapsed_s": round(elapsed_s, 2),
        "cpu_time_s": round(cur_cpu, 3),
        "cpu_delta_s": round(cpu_delta_s, 3),
        "io_total_bytes": int(cur_io),
        "io_delta_bytes": int(io_delta_bytes),
        "rss_bytes": int(cur_rss),
        "rss_mb": round(cur_rss / (1024.0 * 1024.0), 1),
        "output_bytes": int(out_bytes),
        "proc_tree_count": int(sample.get("proc_tree_count") or len(cur_pids)),
        "idle_s": round(idle_streak_s, 2),
        "idle_streak_s": round(idle_streak_s, 2),
    }
    if stall_reason:
      snap["stall_reason"] = stall_reason
      snap["stall_message"] = stall_message
    if spin_hit is not None:
      snap["spin_unit"] = str(
          spin_hit.get("unit_display") or spin_hit.get("unit") or ""
      ).strip()
      snap["spin_repeats"] = int(spin_hit.get("repeats") or 0)
    self.last_snapshot = snap
    return snap


def format_in_progress_liveness_summary(
    liveness: Mapping[str, Any] | None,
) -> str:
  """Returns a concise plain-English liveness summary for `in_progress` polls."""
  if not isinstance(liveness, Mapping):
    return ""
  state = str(liveness.get("state") or "")
  if state == "computing":
    cpu_d = float(liveness.get("cpu_delta_s") or 0.0)
    io_d = int(liveness.get("io_delta_bytes") or 0)
    rss_mb = float(liveness.get("rss_mb") or 0.0)
    p_cnt = int(liveness.get("proc_tree_count") or 1)
    parts = [f"CPU +{cpu_d:.2f}s"]
    if io_d >= 1024 * 1024:
      parts.append(f"I/O +{io_d / (1024.0 * 1024.0):.1f} MB")
    elif io_d >= 1024:
      parts.append(f"I/O +{io_d // 1024} KB")
    if rss_mb > 0.0:
      parts.append(f"RSS {rss_mb:.0f} MB")
    return f"actively computing ({', '.join(parts)} across {p_cnt} process(es))"
  if state == "output_spin_stalled":
    spin_u = str(liveness.get("spin_unit") or "").strip()
    if spin_u:
      return f"repeating output spin ({spin_u!r}) with zero artifact progress"
    return "repeating output spin with zero artifact progress"
  if state in ("idle_suspected", "idle_stalled"):
    idle_s = float(liveness.get("idle_streak_s") or 0.0)
    return (
        f"showing zero CPU/I/O/output progress for {idle_s:.1f}s"
        " (may be stalled)"
    )
  return ""


def build_mcp_progress_params(
    progress_token: Any,
    tool_name: str,
    elapsed_s: float,
    progress_state: tuple[str, float | None, float | None] | None = None,
) -> dict[str, Any]:
  """Builds JSON-RPC `notifications/progress` params with live phase context."""
  if progress_state is not None and progress_state[0]:
    p_msg, p_val, p_total = progress_state
    params: dict[str, Any] = {
        "progressToken": progress_token,
        "progress": elapsed_s if p_val is None else p_val,
        "message": f"{p_msg} ({elapsed_s:.1f}s awake)",
    }
    if p_total is not None and p_total > 0:
      params["total"] = p_total
    return params
  return {
      "progressToken": progress_token,
      "progress": elapsed_s,
      "message": f"Running {tool_name} ({elapsed_s:.1f}s elapsed)...",
  }


def emit_mcp_progress_keepalive_tick(
    active_entries: Any,
    *,
    prev_wall_t: float,
    prev_work_t: float,
    now_wall_t: float,
    now_work_t: float,
    write_fn: Callable[[dict[str, Any]], None],
    stderr_stream: Any = None,
) -> bool:
  """Logs sleep/wake gaps and emits `notifications/progress` for active calls.

  Args:
    active_entries: Active MCP in-flight call entries with progress tokens.
    prev_wall_t: Prior wall-clock timestamp in seconds.
    prev_work_t: Prior working-clock timestamp in seconds.
    now_wall_t: Current wall-clock timestamp in seconds.
    now_work_t: Current working-clock timestamp in seconds.
    write_fn: Callback writing a JSON-RPC notification dict.
    stderr_stream: Optional stderr stream for sleep/wake log lines.

  Returns:
    True if all writes succeeded, False if `write_fn` raised an exception.
  """
  sleep_gap_s = detect_sleep_wake_gap(
      prev_wall_t,
      prev_work_t,
      now_wall_s=now_wall_t,
      now_work_s=now_work_t,
  )
  if sleep_gap_s > 0.0 and active_entries and stderr_stream is not None:
    try:
      stderr_stream.write(
          f"[gemcad-mcp] Sleep/wake detected (~{sleep_gap_s:.1f}s asleep)"
          f" with {len(active_entries)} in-flight call(s); awake clock"
          " preserved.\n"
      )
      stderr_stream.flush()
    except OSError:
      pass
  for active_entry in active_entries:
    start_w = getattr(active_entry, "started_working_s", None)
    if start_w is None:
      start_w = active_entry.started_monotonic
    elapsed_s = round(max(0.0, now_work_t - start_w), 1)
    params = build_mcp_progress_params(
        active_entry.progress_token,
        active_entry.tool_name,
        elapsed_s,
        getattr(active_entry, "progress_state", None),
    )
    try:
      write_fn({
          "jsonrpc": "2.0",
          "method": "notifications/progress",
          "params": params,
      })
    except Exception:  # pylint: disable=broad-exception-caught
      return False
  return True


def run_mcp_progress_keepalive_loop(
    stop_event: Any,
    interval_s: float,
    get_entries_fn: Callable[[], Any],
    work_clock_fn: Callable[[], float],
    write_fn: Callable[[dict[str, Any]], None],
    stderr_stream: Any = None,
) -> None:
  """Runs the MCP progress keepalive loop with unbiased clock and sleep logs."""
  prev_wall_t = time.time()
  prev_work_t = work_clock_fn()
  while not stop_event.wait(interval_s):
    now_wall_t = time.time()
    now_work_t = work_clock_fn()
    ok = emit_mcp_progress_keepalive_tick(
        get_entries_fn(),
        prev_wall_t=prev_wall_t,
        prev_work_t=prev_work_t,
        now_wall_t=now_wall_t,
        now_work_t=now_work_t,
        write_fn=write_fn,
        stderr_stream=stderr_stream,
    )
    prev_wall_t, prev_work_t = now_wall_t, now_work_t
    if not ok:
      return
