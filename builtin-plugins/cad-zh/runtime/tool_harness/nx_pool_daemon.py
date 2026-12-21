r"""Windows HTTP worker daemon for Siemens NX 2412 (NXOpen + run_journal.exe).

Executes headless `NXOpen` journals via `NXBIN\run_journal.exe` and STEP AP214 /
STL translators inside isolated sandboxes (`C:\cad_pool\gemcad_sandboxes\nx_*`)
with a hybrid Parasolid/B-Rep kernel fallback while preserving any interactive
desktop `ugraf.exe` sessions.
"""
# Standalone Windows NXOpen pool daemon extracted verbatim from
# `nx_stateful_tools.py`. Uses NXOpen CamelCase APIs, pure-stdlib Windows
# Python, and template placeholders injected by `nx_stateful_tools.py`.
# pylint: disable=bad-whitespace,broad-exception-caught,exec-used
# pylint: disable=g-bare-generic,g-bool-id-comparison,g-builtin-op
# pylint: disable=g-complex-comprehension,g-doc-args,g-doc-return-or-yield
# pylint: disable=g-docstring-has-escape,g-import-not-at-top,g-importing-member
# pylint: disable=g-long-ternary,g-multiple-import,implicit-str-concat
# pylint: disable=invalid-name,line-too-long,missing-class-docstring
# pylint: disable=missing-function-docstring,possibly-unused-variable
# pylint: disable=protected-access,raise-missing-from,redefined-outer-name
# pylint: disable=subprocess-run-check,undefined-variable,unnecessary-lambda
# pylint: disable=unused-import,unused-variable

from __future__ import annotations

import ast
import base64
from collections.abc import Mapping, Sequence
from concurrent import futures
import contextlib
import ctypes
import glob
import hashlib
from http.server import ThreadingHTTPServer
import importlib
import importlib.util
import json
import math
import os
import pathlib
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types as py_types
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
try:
  import winreg
except ImportError:
  winreg = None

try:
  from tool_harness import daemon_http_core  # type: ignore[import-not-found]
except ImportError:
  try:
    _dhc_mod = importlib.import_module("daemon_http_core")
  except ImportError:
    _cur_file = globals().get("__file__")
    if not _cur_file:
      raise
    _dhc_path = (
        pathlib.Path(_cur_file).resolve().with_name("daemon_http_core.py")
    )
    _dhc_spec = importlib.util.spec_from_file_location(
        "daemon_http_core", str(_dhc_path)
    )
    if _dhc_spec is None or _dhc_spec.loader is None:
      raise
    _dhc_mod = importlib.util.module_from_spec(_dhc_spec)
    sys.modules["daemon_http_core"] = _dhc_mod
    try:
      _dhc_spec.loader.exec_module(_dhc_mod)
    except BaseException:
      sys.modules.pop("daemon_http_core", None)
      raise
  daemon_http_core = _dhc_mod  # type: ignore[assignment,no-redef]


def _ensure_sibling_runtime_paths() -> None:
  """Appends daemon directory and packaged parent (`runtime/`) to `sys.path`."""
  daemon_http_core.ensure_sibling_runtime_paths(globals().get("__file__"))


try:
  import corp_overlay
except ImportError:
  _ensure_sibling_runtime_paths()
  try:
    import corp_overlay  # type: ignore[import-not-found,no-redef]
  except ImportError:
    corp_overlay = None  # type: ignore[assignment]

try:
  import license_preflight
except ImportError:
  _ensure_sibling_runtime_paths()
  try:
    import license_preflight  # type: ignore[import-not-found,no-redef]
  except ImportError:
    license_preflight = None  # type: ignore[assignment]

DAEMON_VERSION = "v11_gemcad_nx_dynamic_uplink"
_DEFAULT_MAX_POST_BODY_BYTES = 36 * 1024 * 1024
_MIN_MAX_POST_BODY_BYTES = 1 * 1024 * 1024
_MAX_MAX_POST_BODY_BYTES = 256 * 1024 * 1024
_NX_AUTH_TOKEN_ENV_KEYS = (
    "GEMCAD_NX_DAEMON_TOKEN",
    "GEMCAD_DAEMON_TOKEN",
    "GEMCAD_LOOPBACK_TOKEN",
)
_NX_CHILD_STRIPPED_ENV_KEYS = (
    "GEMCAD_NX_DAEMON_TOKEN",
    "GEMCAD_DAEMON_TOKEN",
    "GEMCAD_LOOPBACK_TOKEN",
    "GEMCAD_LOOPBACK_TOKEN_PATH",
)


def _resolve_max_post_body_bytes() -> int:
  """Resolves bounded POST body limit from `GEMCAD_NX_MAX_POST_BODY_BYTES`."""
  raw = os.environ.get("GEMCAD_NX_MAX_POST_BODY_BYTES", "").strip()
  if raw:
    try:
      val = int(raw)
    except ValueError:
      return _DEFAULT_MAX_POST_BODY_BYTES
    if val <= 0:
      return _DEFAULT_MAX_POST_BODY_BYTES
    return max(_MIN_MAX_POST_BODY_BYTES, min(_MAX_MAX_POST_BODY_BYTES, val))
  return _DEFAULT_MAX_POST_BODY_BYTES


WORKER_ID = 0
LISTEN_PORT = 8776
BRIDGE_ONLY = False
BIND_HOST = "127.0.0.1"
AUTH_TOKEN = ""
_MAX_POST_BODY_BYTES = _DEFAULT_MAX_POST_BODY_BYTES


def _configure_from_argv(argv) -> None:
  """Applies `<worker_id> <port> [--bridge_only] [--bind_all]` CLI args."""
  global WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST, AUTH_TOKEN
  global _MAX_POST_BODY_BYTES
  args = list(argv or ())
  WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST = (
      daemon_http_core.parse_worker_cli_args(args, default_port=8776)
  )
  AUTH_TOKEN = daemon_http_core.resolve_daemon_auth_token(
      args,
      os.environ,
      _NX_AUTH_TOKEN_ENV_KEYS,
      include_loopback_token_path=True,
  )
  _MAX_POST_BODY_BYTES = _resolve_max_post_body_bytes()
  handler_cls = globals().get("_Handler")
  if handler_cls is not None:
    handler_cls._max_post_body_bytes = _MAX_POST_BODY_BYTES


DEFAULT_NX_JOURNAL_TIMEOUT_S = 300.0
MAX_NX_TIMEOUT_CEILING_S = 600.0
DEFAULT_NX_PRINTWINDOW_TIMEOUT_S = 15.0
DEFAULT_NX_LIVE_FALLBACK_TIMEOUT_S = 45.0
DEFAULT_NX_SYNC_WAIT_S = 45.0
MIN_NX_SYNC_WAIT_S = 0.05
MAX_NX_CALLER_SYNC_WAIT_S = 60.0
DEFAULT_NX_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_NX_PRE_EXISTING_MODAL_STALL_S = 6.0
DEFAULT_NX_IDLE_STALL_TIMEOUT_S = 45.0
DEFAULT_NX_WARM_STARTUP_TIMEOUT_S = 60.0
DEFAULT_NX_WARM_STARTUP_IDLE_STALL_S = 20.0
DEFAULT_NX_WARM_STARTUP_COOLDOWN_S = 120.0
_JM_RUN_ENABLE_RETRY_BUDGET_S = 1.5
_JM_RUN_ENABLE_POLL_INTERVAL_S = 0.25
_JM_RUN_ENABLE_POLL_STEPS = 6
_LIVE_SESSION_BLOCKED_WITHOUT_LOCAL_PRT_REASONS = (
    "desktop_session_disconnected_or_locked",
    "nx_busy_progress_dialog",
    "nx_modal_dialog_blocking_alt_f8",
    "nx_ui_thread_busy",
    "journal_manager_run_disabled",
)
_NX_IDLE_SUSPECTED_THRESHOLD_S = 15.0
_NX_SUBPROCESS_OUTPUT_MAX_CHARS = 1_048_576
_MAX_NX_ASYNC_JOBS = 32
_WIN_CREATE_NO_WINDOW = 0x08000000
_WIN_STATUS_CONTROL_C_EXIT_CODES = frozenset({3221225786, -1073741510})
# Keep in sync with `nx_stateful_tools.fast_nx_license_tcp_preflight` default.
DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S = 2.0
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_SMTO_ABORTIFHUNG = 0x0002
_DEFAULT_WM_GETTEXT_TIMEOUT_MS = 200
_MAX_WM_GETTEXT_CHARS = 4096


def _win_no_window_flags() -> int:
  """Returns Windows `CREATE_NO_WINDOW` creationflags for headless subprocesses."""
  if os.name != "nt":
    return 0
  return int(getattr(subprocess, "CREATE_NO_WINDOW", _WIN_CREATE_NO_WINDOW))


def _win_no_window_kwargs() -> dict[str, int]:
  """Returns `{'creationflags': CREATE_NO_WINDOW}` on Windows, else `{}`."""
  flags = _win_no_window_flags()
  return {"creationflags": flags} if flags else {}


def _install_win32_console_ctrl_guard() -> bool:
  """Ignores Windows console Ctrl-C events in the detached daemon and children."""
  if os.name != "nt":
    return False
  try:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_ctrl_handler = kernel32.SetConsoleCtrlHandler
    set_ctrl_handler.argtypes = [ctypes.c_void_p, wintypes.BOOL]
    set_ctrl_handler.restype = wintypes.BOOL
    return bool(set_ctrl_handler(None, True))
  except Exception:
    return False


def _is_win32_edit_like_class(class_name: str) -> bool:
  cls_low = str(class_name or "").strip().lower()
  return cls_low in ("edit", "combobox") or cls_low.startswith("richedit")


def _read_win32_window_caption(user32, hwnd: int, max_chars: int) -> str:
  # GetWindowTextW reads the stored caption of another process's window
  # without sending it a message, so it never blocks on a busy/hung UI thread.
  try:
    n = int(user32.GetWindowTextLengthW(hwnd) or 0)
    if n <= 0:
      return ""
    buf = ctypes.create_unicode_buffer(min(n, max_chars) + 1)
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value.strip()
  except Exception:
    return ""


_MAX_NX_MODAL_CHILD_TEXT_PROBES = 12


def _read_win32_window_text(
    user32,
    hwnd: int,
    *,
    class_name: str = "",
    timeout_ms: int = _DEFAULT_WM_GETTEXT_TIMEOUT_MS,
    max_chars: int = _MAX_WM_GETTEXT_CHARS,
    fallback_on_empty_caption: bool = False,
    probe_budget: list[int] | None = None,
    timed_out_out: list[bool] | None = None,
) -> str:
  """Reads Win32 window text without ever blocking on a hung target window.

  Captions, buttons, and static labels are read via non-blocking
  `GetWindowTextW`. Edit/ComboBox/RichEdit controls (and opt-in `#32770` modal
  dialog children when `fallback_on_empty_caption=True` and caption is empty)
  additionally query a bounded `SendMessageTimeoutW(WM_GETTEXT,
  SMTO_ABORTIFHUNG)`, guarded by `IsHungAppWindow`, `probe_budget`, and
  `timed_out_out` bail-out so non-modal sweeps never stall on busy NX windows.
  """
  if user32 is None or not hwnd:
    return ""
  eff_max = max(1, int(max_chars))
  caption = _read_win32_window_caption(user32, hwnd, eff_max)
  is_edit_like = _is_win32_edit_like_class(class_name)
  need_sendmsg = is_edit_like or (fallback_on_empty_caption and not caption)
  if not need_sendmsg or not hasattr(user32, "SendMessageTimeoutW"):
    return caption
  if timed_out_out:
    return caption
  if probe_budget is not None:
    if probe_budget[0] <= 0:
      return caption
    probe_budget[0] -= 1
  try:
    from ctypes import wintypes

    win_hwnd = wintypes.HWND(int(hwnd))
    if isinstance(user32, ctypes.CDLL):
      smto = user32.SendMessageTimeoutW
      if getattr(smto, "argtypes", None) is None:
        smto.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            ctypes.c_size_t,
            ctypes.c_void_p,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        smto.restype = ctypes.c_size_t
  except Exception:
    win_hwnd = int(hwnd)
  try:
    if hasattr(user32, "IsHungAppWindow") and user32.IsHungAppWindow(win_hwnd):
      return caption
  except Exception:
    return caption
  eff_timeout_ms = max(50, int(timeout_ms))
  try:
    len_res = ctypes.c_size_t(0)
    if not user32.SendMessageTimeoutW(
        win_hwnd,
        _WM_GETTEXTLENGTH,
        0,
        0,
        _SMTO_ABORTIFHUNG,
        eff_timeout_ms,
        ctypes.byref(len_res),
    ):
      if timed_out_out is not None:
        timed_out_out.append(True)
      return caption
    text_len = int(len_res.value or 0)
    if text_len <= 0:
      return "" if is_edit_like else caption
    buf_cap = min(text_len, eff_max) + 1
    buf = ctypes.create_unicode_buffer(buf_cap)
    copied = ctypes.c_size_t(0)
    if not user32.SendMessageTimeoutW(
        win_hwnd,
        _WM_GETTEXT,
        ctypes.c_size_t(buf_cap),
        ctypes.byref(buf),
        _SMTO_ABORTIFHUNG,
        eff_timeout_ms,
        ctypes.byref(copied),
    ):
      if timed_out_out is not None:
        timed_out_out.append(True)
      return caption
    return buf.value.strip() or caption
  except Exception:
    return caption


def _resolve_nx_optional_stall_timeout(
    raw,
    env_key: str,
    default_s: float | None,
    *,
    minimum_s: float = 2.0,
) -> float | None:
  """Resolves an optional fail-fast stall timeout (`0`/`off` disables)."""
  for cand in (raw, os.environ.get(env_key, "").strip()):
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
    return max(minimum_s, val)
  if default_s is None or default_s <= 0.0:
    return None
  return max(minimum_s, float(default_s))


def _resolve_nx_sync_wait_s(
    raw=None, eff_timeout: float | None = None
) -> float | None:
  """Resolves bounded sync wait before handing long NX journals to job_id."""
  sync_s: float | None = DEFAULT_NX_SYNC_WAIT_S
  for idx, cand in enumerate(
      (raw, os.environ.get("GEMCAD_NX_SYNC_WAIT_S", "").strip())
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
    clamped = max(MIN_NX_SYNC_WAIT_S, val)
    sync_s = min(MAX_NX_CALLER_SYNC_WAIT_S, clamped) if idx == 0 else clamped
    break
  if sync_s is None:
    return None
  if eff_timeout is not None and float(eff_timeout) <= sync_s:
    return None
  return sync_s


def _resolve_env_positive_float(env_key: str, default_s: float, minimum_s: float = 1.0) -> float:
  raw = os.environ.get(env_key, "").strip()
  if raw:
    try:
      val = float(raw)
      if val > 0:
        return max(minimum_s, val)
    except ValueError:
      pass
  return max(minimum_s, float(default_s))


def _normalize_optional_timeout(raw, minimum_s: float = 5.0):
  return daemon_http_core.normalize_optional_timeout(raw, minimum_s=minimum_s)


def _resolve_bounded_nx_timeout(
    raw,
    *,
    default_s: float | None = None,
    max_s: float | None = None,
    minimum_s: float = 5.0,
) -> float:
  return daemon_http_core.resolve_bounded_timeout(
      raw,
      default_s=DEFAULT_NX_JOURNAL_TIMEOUT_S
      if default_s is None
      else default_s,
      max_s=MAX_NX_TIMEOUT_CEILING_S if max_s is None else max_s,
      minimum_s=minimum_s,
      default_env_key="GEMCAD_NX_DEFAULT_TIMEOUT_S",
      max_env_key="GEMCAD_NX_MAX_TIMEOUT_S",
  )


_USER_LOCK = threading.Lock()
_sanitize_client_user = daemon_http_core.sanitize_client_user


def _initial_client_user() -> str:
  for arg in sys.argv[1:]:
    if arg.startswith("--client_user="):
      val = _sanitize_client_user(arg.split("=", 1)[1])
      if val:
        return val
  for env_k in ("GEMCAD_CLIENT_USER", "USER", "USERNAME"):
    val = _sanitize_client_user(os.environ.get(env_k, ""))
    if val:
      return val
  return _sanitize_client_user(os.environ.get("USERNAME", "")) or "user"


_ACTIVE_CLIENT_USER = _initial_client_user()


def _get_windows_username() -> str:
  return daemon_http_core.get_windows_username(
      posix_fallback="user", win_default="user"
  )


def _apply_client_user(client_user: str = "") -> str:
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
    os.environ.setdefault("UGS_LICENSE_BUNDLE", "NX91110;NX11110;NX93100")
    os.environ.setdefault("UGII_FLEX_BUNDLE", "NX91110;NX11110;NX93100")
  return eff


def _sync_guest_clock(host_utc_epoch: int) -> None:
  # Setting the Windows system clock from an unauthenticated request header is
  # unsafe on shared/user desktops; only isolated XBox guests opt in.
  if os.environ.get("GEMCAD_ALLOW_GUEST_CLOCK_SYNC", "").strip() != "1":
    return
  if os.name != "nt" or not host_utc_epoch or abs(time.time() - host_utc_epoch) <= 60:
    return
  try:
    import datetime
    from ctypes import wintypes

    class _SYSTEMTIME(ctypes.Structure):
      _fields_ = [
          ("wYear", wintypes.WORD),
          ("wMonth", wintypes.WORD),
          ("wDayOfWeek", wintypes.WORD),
          ("wDay", wintypes.WORD),
          ("wHour", wintypes.WORD),
          ("wMinute", wintypes.WORD),
          ("wSecond", wintypes.WORD),
          ("wMilliseconds", wintypes.WORD),
      ]

    class _LUID(ctypes.Structure):
      _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class _LUID_AND_ATTRIBUTES(ctypes.Structure):
      _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]

    class _TOKEN_PRIVILEGES(ctypes.Structure):
      _fields_ = [
          ("PrivilegeCount", wintypes.DWORD),
          ("Privileges", _LUID_AND_ATTRIBUTES * 1),
      ]

    h_tok = wintypes.HANDLE()
    if ctypes.windll.advapi32.OpenProcessToken(
        ctypes.windll.kernel32.GetCurrentProcess(), 0x0028, ctypes.byref(h_tok)
    ):
      luid = _LUID()
      if ctypes.windll.advapi32.LookupPrivilegeValueW(
          None, "SeSystemtimePrivilege", ctypes.byref(luid)
      ):
        tp = _TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = 0x00000002
        ctypes.windll.advapi32.AdjustTokenPrivileges(
            h_tok, False, ctypes.byref(tp), 0, None, None
        )
      ctypes.windll.kernel32.CloseHandle(h_tok)
    utc_dt = datetime.datetime.fromtimestamp(
        int(host_utc_epoch), tz=datetime.timezone.utc
    )
    st = _SYSTEMTIME(
        utc_dt.year,
        utc_dt.month,
        (utc_dt.weekday() + 1) % 7,
        utc_dt.day,
        utc_dt.hour,
        utc_dt.minute,
        utc_dt.second,
        0,
    )
    ctypes.windll.kernel32.SetSystemTime(ctypes.byref(st))
  except Exception:
    pass
  if abs(time.time() - host_utc_epoch) <= 60:
    return
  try:
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "Set-Date -Date"
                f" ([DateTimeOffset]::FromUnixTimeSeconds({int(host_utc_epoch)}).LocalDateTime)"
            ),
        ],
        stdin=subprocess.DEVNULL,
        check=False,
        capture_output=True,
        timeout=15.0,
        **_win_no_window_kwargs(),
    )
  except Exception:
    pass


_SPAWNED_NX_ROUTER_LOCK = threading.Lock()
_SPAWNED_NX_ROUTER_PROCS: list = []


def _kill_pid_tree(pid: int | None) -> None:
  """Terminates a single GemCAD-spawned child process tree by exact PID."""
  if not pid or int(pid) <= 0:
    return
  pid_int = int(pid)
  if os.name == "nt":
    try:
      subprocess.run(
          ["taskkill.exe", "/F", "/T", "/PID", str(pid_int)],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          timeout=5.0,
          check=False,
          **_win_no_window_kwargs(),
      )
    except Exception:
      pass
  else:
    try:
      os.kill(pid_int, 9)
    except Exception:
      pass


def _cleanup_spawned_nx_routers() -> None:
  """Terminates only still-running ugs_router.exe children spawned by GemCAD.

  Uses single-process `prev.kill()` (without `/T`) so terminating a lingering
  router never kills a `ugraf.exe` GUI process it launched.
  """
  with _SPAWNED_NX_ROUTER_LOCK:
    prev_procs = list(_SPAWNED_NX_ROUTER_PROCS)
    _SPAWNED_NX_ROUTER_PROCS.clear()
  for prev in prev_procs:
    try:
      if prev.poll() is None:
        prev.kill()
        try:
          prev.wait(timeout=2.0)
        except Exception:
          pass
    except Exception:
      pass


_WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN_PROCESS_QUERY_LIMITED_INFO = 0x1000
_WIN_TH32CS_SNAPPROCESS = 0x00000002


class _NxStallError(RuntimeError):
  """Raised when an NX execution path hits a provable modal or idle stall."""

  def __init__(
      self,
      *,
      reason: str,
      error_code: str,
      message: str,
      liveness: dict[str, Any] | None = None,
      blocking_dialogs: list[dict[str, Any]] | None = None,
      stdout: str = "",
      stderr: str = "",
  ) -> None:
    super().__init__(message)
    self.reason = reason
    self.error_code = error_code
    self.message = message
    self.liveness = dict(liveness) if isinstance(liveness, dict) else {}
    self.blocking_dialogs = list(blocking_dialogs or ())
    self.stdout = stdout
    self.stderr = stderr


def _collect_win32_process_tree_pids(root_pid: int) -> list[int]:
  """Returns `root_pid` and all descendant PIDs via Win32 Toolhelp32."""
  pid_int = int(root_pid or 0)
  if pid_int <= 0:
    return []
  if os.name != "nt":
    return [pid_int]
  try:
    from ctypes import wintypes

    windll: Any = getattr(ctypes, "windll", None)
    k32: Any = getattr(windll, "kernel32", None)
    if k32 is None:
      return [pid_int]

    class _ProcEntry32W(ctypes.Structure):
      _fields_ = [
          ("dwSize", wintypes.DWORD),
          ("cntUsage", wintypes.DWORD),
          ("th32ProcessID", wintypes.DWORD),
          ("th32DefaultHeapID", ctypes.c_size_t),
          ("th32ModuleID", wintypes.DWORD),
          ("cntThreads", wintypes.DWORD),
          ("th32ParentProcessID", wintypes.DWORD),
          ("pcPriClassBase", ctypes.c_long),
          ("dwFlags", wintypes.DWORD),
          ("szExeFile", ctypes.c_wchar * 260),
      ]

    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL

    snap = k32.CreateToolhelp32Snapshot(_WIN_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _WIN_INVALID_HANDLE_VALUE:
      return [pid_int]
    children_by_ppid: dict[int, list[int]] = {}
    all_pids: set[int] = set()
    try:
      entry = _ProcEntry32W()
      entry.dwSize = ctypes.sizeof(_ProcEntry32W)
      ok = k32.Process32FirstW(snap, ctypes.byref(entry))
      while ok:
        cid = int(entry.th32ProcessID)
        ppid = int(entry.th32ParentProcessID)
        if cid > 0:
          all_pids.add(cid)
          children_by_ppid.setdefault(ppid, []).append(cid)
        ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
      k32.CloseHandle(snap)
    tree: list[int] = [pid_int]
    seen: set[int] = {pid_int}
    idx = 0
    while idx < len(tree):
      cur = tree[idx]
      idx += 1
      for ch in children_by_ppid.get(cur, ()):
        if ch not in seen:
          seen.add(ch)
          tree.append(ch)
    return tree
  except Exception:
    return [pid_int]


def _sample_win32_process_tree_activity(root_pid: int) -> dict[str, Any]:
  """Samples aggregate CPU time and Read/Write/Other I/O across a PID tree."""
  pid_int = int(root_pid or 0)
  if pid_int <= 0 or os.name != "nt":
    return {
        "available": False,
        "root_pid": pid_int,
        "pids": [pid_int] if pid_int > 0 else [],
    }
  try:
    from ctypes import wintypes

    windll: Any = getattr(ctypes, "windll", None)
    k32: Any = getattr(windll, "kernel32", None)
    if k32 is None:
      return {"available": False, "root_pid": pid_int, "pids": [pid_int]}

    class _IoCounters(ctypes.Structure):
      _fields_ = [
          ("ReadOperationCount", ctypes.c_uint64),
          ("WriteOperationCount", ctypes.c_uint64),
          ("OtherOperationCount", ctypes.c_uint64),
          ("ReadTransferCount", ctypes.c_uint64),
          ("WriteTransferCount", ctypes.c_uint64),
          ("OtherTransferCount", ctypes.c_uint64),
      ]

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetProcessIoCounters.restype = wintypes.BOOL
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL

    tree_pids = _collect_win32_process_tree_pids(pid_int)
    total_cpu_s = 0.0
    total_io_bytes = 0
    sampled_pids: list[int] = []
    root_alive: bool | None = None
    root_creation_ft100 = 0
    root_access_denied = False
    for p in tree_pids:
      h_proc = k32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFO, False, p)
      if not h_proc:
        if p == pid_int:
          get_err = getattr(k32, "GetLastError", None)
          last_err = int(get_err()) if callable(get_err) else 0
          if last_err == 5:  # ERROR_ACCESS_DENIED: uninspectable / foreign PID.
            root_access_denied = True
            root_alive = False
          else:
            root_alive = False
        continue
      try:
        ec = wintypes.DWORD(0)
        alive_p = bool(
            k32.GetExitCodeProcess(h_proc, ctypes.byref(ec))
            and int(ec.value) == 259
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
          if p == pid_int:
            root_creation_ft100 = (int(ft_c.dwHighDateTime) << 32) | int(
                ft_c.dwLowDateTime
            )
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
          got_metric = True
        if got_metric:
          sampled_pids.append(p)
      finally:
        k32.CloseHandle(h_proc)
    return {
        "available": bool(sampled_pids),
        "root_pid": pid_int,
        "root_alive": False if root_alive is None else root_alive,
        "root_creation_ft100": root_creation_ft100,
        "root_access_denied": root_access_denied,
        "pids": sampled_pids or [pid_int],
        "proc_tree_count": len(sampled_pids) if sampled_pids else 0,
        "cpu_time_s": round(total_cpu_s, 4),
        "io_total_bytes": int(total_io_bytes),
    }
  except Exception:
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}


def _publish_active_nx_liveness(token: str, snapshot: dict[str, Any]) -> None:
  """Stores the current NX job liveness snapshot under `_STATE_LOCK`."""
  stored = dict(snapshot)
  stored["_token"] = token
  with _STATE_LOCK:
    _STATE["active_job_liveness"] = stored


def _clear_active_nx_liveness(token: str) -> None:
  """Clears `_STATE['active_job_liveness']` only if still owned by `token`."""
  with _STATE_LOCK:
    cur = _STATE.get("active_job_liveness")
    if isinstance(cur, dict) and cur.get("_token") == token:
      _STATE.pop("active_job_liveness", None)


def _get_active_nx_liveness_snapshot() -> dict[str, Any] | None:
  """Returns a sanitized copy of the active NX job liveness snapshot."""
  with _STATE_LOCK:
    raw = _STATE.get("active_job_liveness")
    if not isinstance(raw, dict):
      return None
    snap = {k: v for k, v in raw.items() if k != "_token"}
    return snap if snap else None


def _format_nx_in_progress_remediation(
    *,
    job_id: str,
    elapsed_s: float,
    liveness: dict[str, Any] | None,
    sync_wait_s: float | None = None,
) -> str:
  """Builds an informative in_progress remediation message with live signals."""
  poll_hint = (
      f"Poll `nx_execute_nxopen_python(job_id={job_id!r}, sync_wait_s=15)`"
      " without re-submitting (holds up to 15s per poll)."
  )
  if sync_wait_s is not None:
    prefix = (
        f"Siemens NX journal exceeded the {sync_wait_s:.1f}s synchronous wait"
        " window"
    )
  else:
    prefix = f"Siemens NX journal is running ({elapsed_s:.1f}s elapsed)"
  if isinstance(liveness, dict):
    state = str(liveness.get("state") or "")
    blk_dlgs = liveness.get("blocking_dialogs") or []
    if state == "modal_blocked" and blk_dlgs:
      dlg_summary = _format_blocking_nx_dialogs_summary(blk_dlgs)
      return (
          f"{prefix} and appears blocked by NX modal dialog(s): {dlg_summary}."
          f" Dismiss the dialog in Siemens NX or {poll_hint}"
      )
    if state == "computing":
      cpu_d = float(liveness.get("cpu_delta_s") or 0.0)
      io_d = int(liveness.get("io_delta_bytes") or 0)
      p_cnt = int(liveness.get("proc_tree_count") or 1)
      if io_d >= 1024 * 1024:
        io_lbl = f", I/O +{io_d / (1024.0 * 1024.0):.1f} MB"
      elif io_d >= 1024:
        io_lbl = f", I/O +{io_d // 1024} KB"
      else:
        io_lbl = ""
      return (
          f"{prefix} and is actively computing ({elapsed_s:.1f}s elapsed,"
          f" CPU +{cpu_d:.2f}s{io_lbl} across {p_cnt} process(es))."
          f" Keep waiting -- do not reset the session. {poll_hint}"
      )
    if state in ("idle_suspected", "idle_stalled"):
      idle_s = float(liveness.get("idle_streak_s") or 0.0)
      return (
          f"{prefix}, but the NX worker tree has shown zero CPU/I/O/output"
          f" progress for {idle_s:.1f}s (stall watchdog active). {poll_hint}"
      )
  return f"{prefix} and is still executing on the worker. {poll_hint}"


class _NxJobLivenessTracker:
  """Distinguishes active NX compute from modal dialogs and zero-activity stalls."""

  def __init__(
      self,
      *,
      engine: str,
      root_pid: int,
      modal_stall_timeout_s: float | None = None,
      pre_existing_modal_stall_s: float | None = None,
      idle_stall_timeout_s: float | None = None,
      pre_existing_hwnds: set[int] | None = None,
      started_mono: float | None = None,
      publish_liveness: bool = True,
  ) -> None:
    self.token = uuid.uuid4().hex
    self.engine = engine
    self.root_pid = int(root_pid or 0)
    self.started_mono = (
        float(started_mono)
        if started_mono is not None
        else daemon_http_core.unbiased_working_clock_s()
    )
    self.modal_stall_timeout_s = modal_stall_timeout_s
    self.pre_existing_modal_stall_s = pre_existing_modal_stall_s
    self.idle_stall_timeout_s = idle_stall_timeout_s
    self.pre_existing_hwnds = set(pre_existing_hwnds or ())
    self.publish_liveness = bool(publish_liveness)
    self._first_seen_new_modal: dict[int, float] = {}
    self._last_active_mono = self.started_mono
    self._prev_sample_mono: float | None = None
    self._prev_cpu_s: float | None = None
    self._prev_io_bytes: int | None = None
    self._prev_pids: frozenset[int] | None = None
    self._prev_output_bytes: int = 0
    self._sample_count: int = 0
    self.last_snapshot: dict[str, Any] = {}

  def record_sample(
      self,
      sample: dict[str, Any],
      *,
      blocking_dialogs: list[dict[str, Any]] | None = None,
      output_bytes: int = 0,
      now_mono: float | None = None,
  ) -> dict[str, Any]:
    """Updates liveness state from one OS process-tree + modal sample."""
    now = (
        float(now_mono)
        if now_mono is not None
        else daemon_http_core.unbiased_working_clock_s()
    )
    elapsed_s = max(0.0, now - self.started_mono)
    dlgs = list(blocking_dialogs or ())
    avail = bool(sample.get("available"))
    cur_cpu = float(sample.get("cpu_time_s") or 0.0)
    cur_io = int(sample.get("io_total_bytes") or 0)
    cur_pids = frozenset(
        int(p) for p in sample.get("pids") or () if int(p or 0) > 0
    )
    out_bytes = max(0, int(output_bytes or 0))

    cpu_delta_s = 0.0
    io_delta_bytes = 0
    out_delta_bytes = max(0, out_bytes - self._prev_output_bytes)
    pids_changed = False
    made_progress = False

    if self._sample_count == 0:
      made_progress = True
    else:
      if out_delta_bytes > 0:
        made_progress = True
      if avail:
        if self._prev_cpu_s is not None:
          cpu_delta_s = max(0.0, cur_cpu - self._prev_cpu_s)
          if abs(cur_cpu - self._prev_cpu_s) > 0.01:
            made_progress = True
        else:
          made_progress = True
        if self._prev_io_bytes is not None:
          io_delta_bytes = max(0, cur_io - self._prev_io_bytes)
          if cur_io != self._prev_io_bytes:
            made_progress = True
        if self._prev_pids is not None and cur_pids != self._prev_pids:
          pids_changed = True
          made_progress = True
      else:
        # Never fabricate an idle stall when OS counters are unavailable.
        made_progress = True

    if made_progress:
      self._last_active_mono = now
    self._sample_count += 1
    self._prev_sample_mono = now
    self._prev_output_bytes = out_bytes
    if avail:
      self._prev_cpu_s = cur_cpu
      self._prev_io_bytes = cur_io
      self._prev_pids = cur_pids

    idle_streak_s = max(0.0, now - self._last_active_mono) if avail else 0.0

    # Separate non-interactive progress bars ("Loading...", "Work in Progress")
    # from true interactive blocking modals so complex loads/exports never
    # trigger a false modal fast-fail.
    progress_dlgs = [
        d
        for d in dlgs
        if _is_transient_nx_progress_dialog(str(d.get("title") or ""))
    ]
    blocking_dlgs = [
        d
        for d in dlgs
        if not _is_transient_nx_progress_dialog(str(d.get("title") or ""))
    ]

    # Track modal dialog persistence (separating pre-existing vs newly opened).
    stall_reason = ""
    stall_message = ""
    active_new_hwnds: set[int] = set()
    pre_existing_open: list[dict[str, Any]] = []
    for dlg in blocking_dlgs:
      hwnd = int(dlg.get("hwnd") or 0)
      if hwnd in self.pre_existing_hwnds and hwnd > 0:
        pre_existing_open.append(dlg)
        continue
      dlg_key = (
          hwnd
          if hwnd > 0
          else hash((str(dlg.get("title") or ""), str(dlg.get("text") or "")))
      )
      active_new_hwnds.add(dlg_key)
      seen_at = self._first_seen_new_modal.setdefault(dlg_key, now)
      if (
          self.modal_stall_timeout_s is not None
          and (now - seen_at) >= self.modal_stall_timeout_s
          and not stall_reason
      ):
        dlg_summary = _format_blocking_nx_dialogs_summary(blocking_dlgs)
        stall_reason = "nx_modal_dialog_timeout"
        stall_message = (
            "Siemens NX modal dialog persisted for"
            f" >={self.modal_stall_timeout_s:.1f}s"
            f" ({dlg_summary or 'blocking dialog'}); aborted fast instead of"
            " waiting for the full execution timeout."
        )
    for stale_k in list(self._first_seen_new_modal):
      if stale_k not in active_new_hwnds:
        self._first_seen_new_modal.pop(stale_k, None)

    if (
        not stall_reason
        and pre_existing_open
        and not active_new_hwnds
        and self.pre_existing_modal_stall_s is not None
        and elapsed_s >= self.pre_existing_modal_stall_s
    ):
      dlg_summary = _format_blocking_nx_dialogs_summary(pre_existing_open)
      stall_reason = "nx_modal_dialog_timeout"
      stall_message = (
          "Pre-existing Siemens NX modal dialog blocked execution for"
          f" >={self.pre_existing_modal_stall_s:.1f}s ({dlg_summary});"
          " preserved user dialog without dismissing."
      )

    if (
        not stall_reason
        and avail
        and self._sample_count >= 2
        and self.idle_stall_timeout_s is not None
        and elapsed_s >= self.idle_stall_timeout_s
        and idle_streak_s >= self.idle_stall_timeout_s
    ):
      stall_reason = "nx_idle_stall_timeout"
      stall_message = (
          f"Siemens NX worker ({self.engine}, pid={self.root_pid}) stalled"
          " with zero CPU, I/O, and output activity across"
          f" {max(1, len(cur_pids))} process(es) for {idle_streak_s:.1f}s"
          f" (threshold {self.idle_stall_timeout_s:.1f}s); aborted fast instead"
          " of waiting for the full execution timeout."
      )

    if blocking_dlgs:
      state = "modal_blocked"
    elif stall_reason == "nx_idle_stall_timeout":
      state = "idle_stalled"
    elif avail and idle_streak_s >= _NX_IDLE_SUSPECTED_THRESHOLD_S:
      state = "idle_suspected"
    elif avail or progress_dlgs:
      state = "computing"
    else:
      state = "unknown"

    process_working = bool(
        not blocking_dlgs
        and not stall_reason
        and (
            cpu_delta_s > 0.01
            or io_delta_bytes > 0
            or out_delta_bytes > 0
            or pids_changed
            or bool(progress_dlgs)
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
        "output_bytes": int(out_bytes),
        "proc_tree_count": int(sample.get("proc_tree_count") or len(cur_pids)),
        "idle_streak_s": round(idle_streak_s, 2),
        "blocking_dialogs": blocking_dlgs,
    }
    if progress_dlgs:
      snap["progress_dialogs"] = progress_dlgs
    if stall_reason:
      snap["stall_reason"] = stall_reason
      snap["stall_message"] = stall_message
    self.last_snapshot = snap
    if self.publish_liveness:
      _publish_active_nx_liveness(self.token, snap)
    return snap

  def close(self) -> None:
    """Clears this tracker's published snapshot from global daemon state."""
    if self.publish_liveness:
      _clear_active_nx_liveness(self.token)


def _drain_stream_to_chunks(
    stream, chunks: list[str], byte_counter: list[int], lock: threading.Lock
) -> None:
  """Reads text chunks from a subprocess pipe into bounded tail storage."""
  if stream is None:
    return
  total_chars = 0
  try:
    while True:
      chunk = stream.read(4096)
      if not chunk:
        break
      with lock:
        byte_counter[0] += len(chunk)
        chunks.append(chunk)
        total_chars += len(chunk)
        while total_chars > _NX_SUBPROCESS_OUTPUT_MAX_CHARS and len(chunks) > 1:
          dropped = chunks.pop(0)
          total_chars -= len(dropped)
  except (OSError, ValueError):
    pass


def _run_subprocess_with_pid_timeout(
    cmd_args: list,
    *,
    cwd: str,
    env: dict,
    timeout_s: float | None,
    creationflags: int = 0,
    enable_stall_watchdog: bool = False,
    modal_stall_timeout_s: float | None = None,
    idle_stall_timeout_s: float | None = None,
    watched_output_path: str = "",
):
  """Runs a subprocess and kills only its exact child PID tree on timeout or stall."""
  popen_kwargs = {
      "cwd": cwd,
      "env": env,
      "stdin": subprocess.DEVNULL,
      "stdout": subprocess.PIPE,
      "stderr": subprocess.PIPE,
      "text": True,
      "errors": "replace",
  }
  if creationflags and os.name == "nt":
    popen_kwargs["creationflags"] = creationflags
  proc = subprocess.Popen(cmd_args, **popen_kwargs)
  if not enable_stall_watchdog:
    try:
      stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
      _kill_pid_tree(proc.pid)
      try:
        proc.kill()
      except Exception:
        pass
      try:
        stdout, stderr = proc.communicate(timeout=5.0)
      except Exception:
        stdout, stderr = "", ""
      raise subprocess.TimeoutExpired(
          cmd_args,
          timeout_s if timeout_s is not None else 0.0,
          output=stdout,
          stderr=stderr,
      )
    return subprocess.CompletedProcess(
        cmd_args, proc.returncode, stdout, stderr
    )

  out_chunks: list[str] = []
  err_chunks: list[str] = []
  out_lock = threading.Lock()
  io_bytes_box = [0]
  t_out = threading.Thread(
      target=_drain_stream_to_chunks,
      args=(proc.stdout, out_chunks, io_bytes_box, out_lock),
      daemon=True,
  )
  t_err = threading.Thread(
      target=_drain_stream_to_chunks,
      args=(proc.stderr, err_chunks, io_bytes_box, out_lock),
      daemon=True,
  )
  t_out.start()
  t_err.start()

  eff_modal_s = _resolve_nx_optional_stall_timeout(
      modal_stall_timeout_s,
      "GEMCAD_NX_MODAL_STALL_TIMEOUT_S",
      DEFAULT_NX_MODAL_STALL_TIMEOUT_S,
      minimum_s=2.0,
  )
  eff_idle_s = _resolve_nx_optional_stall_timeout(
      idle_stall_timeout_s,
      "GEMCAD_NX_IDLE_STALL_TIMEOUT_S",
      DEFAULT_NX_IDLE_STALL_TIMEOUT_S,
      minimum_s=2.0,
  )
  t0 = daemon_http_core.unbiased_working_clock_s()
  tracker = _NxJobLivenessTracker(
      engine="nx_run_journal_live",
      root_pid=int(proc.pid or 0),
      modal_stall_timeout_s=eff_modal_s,
      pre_existing_modal_stall_s=None,
      idle_stall_timeout_s=eff_idle_s,
      started_mono=t0,
  )
  deadline = (t0 + float(timeout_s)) if timeout_s is not None else None
  last_sample_m = 0.0
  stall_exc: _NxStallError | None = None
  timed_out = False

  def _collect_streams(join_timeout: float = 2.0) -> tuple[str, str]:
    t_out.join(timeout=join_timeout)
    t_err.join(timeout=join_timeout)
    for pipe, thr in ((proc.stdout, t_out), (proc.stderr, t_err)):
      if pipe is not None and not thr.is_alive():
        try:
          pipe.close()
        except OSError:
          pass
    with out_lock:
      return "".join(out_chunks), "".join(err_chunks)

  try:
    while True:
      if proc.poll() is not None:
        break
      now_m = daemon_http_core.unbiased_working_clock_s()
      if deadline is not None and now_m >= deadline:
        timed_out = True
        break
      if (now_m - last_sample_m) >= 1.0:
        last_sample_m = now_m
        sample = _sample_win32_process_tree_activity(int(proc.pid or 0))
        tree_pids = list(sample.get("pids") or [int(proc.pid or 0)])
        dlgs = _list_blocking_nx_dialogs(target_pids=tree_pids)
        with out_lock:
          cur_out_bytes = io_bytes_box[0]
        if watched_output_path and os.path.isfile(watched_output_path):
          try:
            cur_out_bytes += os.path.getsize(watched_output_path)
          except OSError:
            pass
        snap = tracker.record_sample(
            sample,
            blocking_dialogs=dlgs,
            output_bytes=cur_out_bytes,
            now_mono=now_m,
        )
        if snap.get("stall_reason"):
          _kill_pid_tree(proc.pid)
          try:
            proc.kill()
          except Exception:
            pass
          try:
            proc.wait(timeout=2.0)
          except Exception:
            pass
          so, se = _collect_streams(join_timeout=1.5)
          stall_exc = _NxStallError(
              reason=str(snap["stall_reason"]),
              error_code=str(snap["stall_reason"]),
              message=str(snap.get("stall_message") or snap["stall_reason"]),
              liveness=snap,
              blocking_dialogs=list(snap.get("blocking_dialogs") or []),
              stdout=so,
              stderr=se,
          )
          break
      sleep_s = (
          0.25
          if deadline is None
          else min(
              0.25,
              max(0.02, deadline - daemon_http_core.unbiased_working_clock_s()),
          )
      )
      time.sleep(sleep_s)
  except BaseException:
    if proc.poll() is None:
      _kill_pid_tree(proc.pid)
      try:
        proc.kill()
      except Exception:
        pass
    raise
  finally:
    tracker.close()

  if stall_exc is not None:
    raise stall_exc
  if timed_out:
    _kill_pid_tree(proc.pid)
    try:
      proc.kill()
    except Exception:
      pass
    try:
      proc.wait(timeout=2.0)
    except Exception:
      pass
    so, se = _collect_streams(join_timeout=1.5)
    raise subprocess.TimeoutExpired(
        cmd_args,
        timeout_s if timeout_s is not None else 0.0,
        output=so,
        stderr=se,
    )
  so, se = _collect_streams(join_timeout=2.0)
  return subprocess.CompletedProcess(cmd_args, proc.returncode, so, se)


def _run_cmd_as_client_user(
    cmd_args: list,
    cwd: str,
    env: dict,
    timeout_s: float | None = None,
    *,
    enable_stall_watchdog: bool = False,
    modal_stall_timeout_s: float | None = None,
    idle_stall_timeout_s: float | None = None,
    watched_output_path: str = "",
):
  eff_timeout_s = _normalize_optional_timeout(timeout_s)
  return _run_subprocess_with_pid_timeout(
      cmd_args,
      cwd=cwd,
      env=env,
      timeout_s=eff_timeout_s,
      creationflags=_win_no_window_flags(),
      enable_stall_watchdog=enable_stall_watchdog,
      modal_stall_timeout_s=modal_stall_timeout_s,
      idle_stall_timeout_s=idle_stall_timeout_s,
      watched_output_path=watched_output_path,
  )


DEFAULT_SPLM_LIC = "28000@localhost"
DEFAULT_BUNDLES = "NX91110;NX11110;NX93100"
DSPA_VPN_TUNNEL_SERVICE = "license_vpn"
DSPA_VPN_TUNNEL_BACKEND_URL = "https://license_vpn.example.invalid"
DSPA_VPN_TUNNEL_EXE = r"C:\Program Files\VpnClient\vpn_tunnel.exe"
DSPA_VPN_TUNNEL_REMEDIATION_PS = (
    '& "C:\\Program Files\\VpnClient\\vpn_tunnel.exe" disconnect license_vpn'
    ' 2>$null; & "C:\\Program Files\\VpnClient\\vpn_tunnel.exe" connect'
    " --backend_url=https://license_vpn.example.invalid --dns=DO_NOT_MODIFY"
)
DSPA_VPN_TUNNEL_PASTE_WARNING = (
    "Run this single-line command by itself in Windows PowerShell. NEVER paste"
    " extra lines or trailing commands after an interactive `SSO password:`"
    " prompt, or PowerShell will feed line 2 as the password (`BAD_PASSWORD`)."
)
_CACHED_REACHABLE_SPLM_LIC = ""
_WINDOWS_DESKTOP_ENV_SYNCED = False

_STATE_LOCK = threading.Lock()
_STATE = {
    "active_part_path": "",
    "headless_sandbox_last_part": "",
    "busy_executing": False,
    "active_exec_count": 0,
    "jobs_completed": 0,
    "mode": "headless_worker",
    "protect_user_session": False,
    "bound_ugraf_pid": 0,
    "last_known_live_part": "",
}


def _enter_busy_executing() -> None:
  with _STATE_LOCK:
    _STATE["active_exec_count"] = int(_STATE.get("active_exec_count", 0)) + 1
    _STATE["busy_executing"] = True


def _exit_busy_executing() -> None:
  with _STATE_LOCK:
    remaining = max(0, int(_STATE.get("active_exec_count", 0)) - 1)
    _STATE["active_exec_count"] = remaining
    _STATE["busy_executing"] = remaining > 0


_ASYNC_JOBS_LOCK = threading.Lock()
_ASYNC_JOBS: dict[str, dict[str, Any]] = {}
_ASYNC_JOB_ORDER: list[str] = []
_ACTIVE_JOB_ID: str = ""
_ACTIVE_JOB_STARTED_MONO: float = 0.0
_DAEMON_INSTANCE_ID: str = secrets.token_hex(6)


_NX_DISK_JOB_MAX_STALE_S = 3600.0


def _is_nx_worker_pid_alive(
    pid: int, *, expected_creation_ft100: int = 0
) -> bool:
  """Returns True if `pid` refers to the same live NX worker OS process."""
  pid_int = int(pid or 0)
  if pid_int <= 0:
    return False
  if os.name == "nt":
    snap = _sample_win32_process_tree_activity(pid_int)
    if not bool(snap.get("root_alive", False)):
      return False
    if expected_creation_ft100 > 0:
      return int(snap.get("root_creation_ft100") or 0) == int(
          expected_creation_ft100
      )
    return True
  try:
    os.kill(pid_int, 0)
    return True
  except OSError:
    return False


def _get_active_nx_job_info() -> tuple[str, float]:
  with _ASYNC_JOBS_LOCK:
    jid = _ACTIVE_JOB_ID
    started = _ACTIVE_JOB_STARTED_MONO
  if not jid or started <= 0.0:
    return "", 0.0
  return jid, round(max(0.0, time.monotonic() - started), 2)


def _prune_nx_async_jobs_locked() -> None:
  while len(_ASYNC_JOB_ORDER) > _MAX_NX_ASYNC_JOBS:
    oldest_id = _ASYNC_JOB_ORDER[0]
    oldest = _ASYNC_JOBS.get(oldest_id)
    if oldest is not None and oldest.get("status") == "in_progress":
      break
    _ASYNC_JOB_ORDER.pop(0)
    _ASYNC_JOBS.pop(oldest_id, None)


_NX_ASYNC_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _nx_async_jobs_dir() -> str:
  override = os.environ.get("GEMCAD_NX_ASYNC_JOBS_DIR", "").strip()
  if override:
    return override
  if os.name == "nt":
    return r"C:\cad_pool\nx_async_jobs"
  return os.path.join(tempfile.gettempdir(), "gemcad_nx_async_jobs")


def _nx_async_job_file(job_id: str) -> str:
  clean = str(job_id or "").strip()
  if not _NX_ASYNC_JOB_ID_RE.fullmatch(clean):
    return ""
  return os.path.join(_nx_async_jobs_dir(), f"{clean}.json")


def _persist_nx_async_job(
    job_id: str,
    *,
    status: str,
    action: str = "run_journal",
    result: dict[str, Any] | None = None,
) -> None:
  fpath = _nx_async_job_file(job_id)
  if not fpath:
    return
  pid_now = os.getpid()
  pid_creation_ft100 = (
      int(
          _sample_win32_process_tree_activity(pid_now).get(
              "root_creation_ft100"
          )
          or 0
      )
      if os.name == "nt"
      else 0
  )
  rec: dict[str, Any] = {
      "job_id": job_id,
      "status": status,
      "action": action,
      "worker_id": WORKER_ID,
      "pid": pid_now,
      "pid_creation_ft100": pid_creation_ft100,
      "instance_id": _DAEMON_INSTANCE_ID,
      "updated_epoch": round(time.time(), 3),
  }
  if isinstance(result, dict):
    rec["result"] = result
  daemon_http_core.persist_async_job_json(
      fpath, rec, max_history=_MAX_NX_ASYNC_JOBS
  )


def _load_nx_async_job_disk(job_id: str) -> dict[str, Any] | None:
  return daemon_http_core.load_async_job_json(_nx_async_job_file(job_id))


def _get_nx_job_status(job_id: str, *, wait_s: float = 0.0) -> dict[str, Any]:
  clean_id = str(job_id or "").strip()
  if not clean_id:
    return {
        "status": "error",
        "ok": False,
        "error_code": "nx_missing_job_id",
        "error": "Missing required `job_id` for Siemens NX job status poll.",
    }
  eff_wait = 0.0
  try:
    raw_w = float(wait_s or 0.0)
    if raw_w > 0.0:
      eff_wait = min(15.0, raw_w)
  except (TypeError, ValueError):
    eff_wait = 0.0
  with _ASYNC_JOBS_LOCK:
    entry = _ASYNC_JOBS.get(clean_id)
    done_ev = entry.get("done_event") if isinstance(entry, dict) else None
  if (
      entry is not None
      and eff_wait > 0.0
      and isinstance(done_ev, threading.Event)
      and not done_ev.is_set()
  ):
    done_ev.wait(timeout=eff_wait)
  with _ASYNC_JOBS_LOCK:
    entry = _ASYNC_JOBS.get(clean_id)
    if entry is None:
      disk_rec = _load_nx_async_job_disk(clean_id)
      if disk_rec is not None:
        disk_res = disk_rec.get("result")
        if disk_rec.get("status") == "done" and isinstance(disk_res, dict):
          recovered = dict(disk_res)
          recovered.setdefault("job_id", clean_id)
          recovered.setdefault("async_completed", True)
          recovered["recovered_from_disk"] = True
          return recovered
        disk_pid = int(disk_rec.get("pid") or 0)
        disk_status = str(disk_rec.get("status") or "")
        disk_updated_epoch = float(disk_rec.get("updated_epoch") or 0.0)
        disk_fresh = (
            disk_updated_epoch > 0.0
            and (time.time() - disk_updated_epoch) <= _NX_DISK_JOB_MAX_STALE_S
        )
        disk_creation_ft100 = int(disk_rec.get("pid_creation_ft100") or 0)
        if (
            disk_status == "in_progress"
            and disk_fresh
            and disk_pid > 0
            and disk_pid != os.getpid()
            and _is_nx_worker_pid_alive(
                disk_pid, expected_creation_ft100=disk_creation_ft100
            )
        ):
          return {
              "status": "in_progress",
              "ok": True,
              "job_id": clean_id,
              "action": str(disk_rec.get("action") or "run_journal"),
              "busy_executing": True,
              "poll_after_s": 3.0,
              "owner_pid": disk_pid,
              "cross_worker_disk_view": True,
              "remediation": (
                  f"Siemens NX async job {clean_id!r} is still running under"
                  f" worker PID {disk_pid}. Poll"
                  f" `nx_execute_nxopen_python(job_id={clean_id!r},"
                  " sync_wait_s=15)` every 3-5s without re-submitting."
              ),
          }
        return {
            "status": "error",
            "ok": False,
            "error_code": "nx_job_interrupted",
            "job_id": clean_id,
            "error": (
                f"Siemens NX async job {clean_id!r} was interrupted when the"
                " NX worker daemon restarted before completion."
            ),
            "remediation": (
                "Re-run `nx_execute_nxopen_python` once; the NX worker daemon"
                " restarted while the prior journal was in flight."
            ),
        }
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_job_not_found",
          "job_id": clean_id,
          "error": (
              f"Siemens NX async job {clean_id!r} was not found (worker"
              " restarted or job history evicted)."
          ),
      }
    if entry.get("status") == "done" and isinstance(entry.get("result"), dict):
      return dict(entry["result"])
    started_mono = float(entry.get("started_mono") or time.monotonic())
    timeout_s = entry.get("timeout_s")
    action_name = str(entry.get("action") or "run_journal")
  elapsed_s = round(max(0.0, time.monotonic() - started_mono), 2)
  with _STATE_LOCK:
    busy_now = bool(_STATE.get("busy_executing", False))
    state_blk_dlgs = list(_STATE.get("blocking_dialogs") or [])
  liveness = _get_active_nx_liveness_snapshot()
  blk_dlgs = (
      list(liveness.get("blocking_dialogs") or [])
      if isinstance(liveness, dict)
      else state_blk_dlgs
  )
  out: dict[str, Any] = {
      "status": "in_progress",
      "ok": True,
      "job_id": clean_id,
      "action": action_name,
      "elapsed_s": elapsed_s,
      "busy_executing": busy_now,
      "poll_after_s": 3.0,
      "remediation": _format_nx_in_progress_remediation(
          job_id=clean_id,
          elapsed_s=elapsed_s,
          liveness=liveness,
      ),
  }
  if isinstance(liveness, dict):
    out["liveness"] = liveness
    out["process_working"] = bool(liveness.get("process_working"))
  if blk_dlgs:
    out["blocking_dialogs"] = blk_dlgs
  if timeout_s is not None:
    out["timeout_s"] = round(float(timeout_s), 2)
  return out


def _can_connect_tcp(host: str, port: int, timeout_s: float = 0.35) -> bool:
  return daemon_http_core.probe_tcp(host, port, timeout_s=timeout_s)


_ORIG_CAN_CONNECT_TCP = _can_connect_tcp


def _probe_endpoints_parallel(
    candidates: list[tuple[str, int, str]],
    timeout_s: float = 0.35,
) -> list[tuple[str, int, str, bool]]:
  """Probes `(host, port, spec)` endpoints in parallel, preserving input order."""
  if not candidates:
    return []
  if len(candidates) == 1:
    h, p, s = candidates[0]
    return [(h, p, s, bool(_can_connect_tcp(h, p, timeout_s=timeout_s)))]
  with futures.ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
    futs = [
        (h, p, s, pool.submit(_can_connect_tcp, h, p, timeout_s))
        for h, p, s in candidates
    ]
    out = []
    for h, p, s, fut in futs:
      try:
        ok = bool(fut.result())
      except Exception:
        ok = False
      out.append((h, p, s, ok))
    return out


_LAST_VPN_TUNNEL_CONNECT_TS = 0.0
_LAST_NX_PREFLIGHT_UNREACHABLE_TS = 0.0
_CACHED_REACHABLE_SPLM_TS = 0.0
_SPLM_CACHE_TTL_S = 30.0
_NX_LICENSE_DEFAULT_PORT = 28000
_NX_INTERNAL_LICENSE_ENV_VARS = (
    "SPLM_LICENSE_SERVER",
    "UGS_LICENSE_SERVER",
    "SALT_LICENSE_SERVER",
    "UGSLMD_LICENSE_FILE",
)
_NX_LICENSE_ENV_VARS = (
    *_NX_INTERNAL_LICENSE_ENV_VARS,
    "LM_LICENSE_FILE",
)
_NX_LOOPBACK_TUNNEL_ENDPOINTS = (
    ("127.0.0.8", 28000),
    ("127.0.0.1", 28001),
)


def _is_nx_external_mode(env: Mapping[str, str] | None = None) -> bool:
  """Returns True when running in external (non-corp) mode."""
  return daemon_http_core.is_external_mode(
      corp_overlay, env=env, check_sentinel=False
  )


def _get_corp_endpoints_for_suite(
    suite: str, env: Mapping[str, str] | None = None
) -> tuple[tuple[str, int], ...]:
  return daemon_http_core.get_corp_default_license_endpoints(
      corp_overlay, suite, env=env, pass_env=True
  )


def _resolve_nx_non_serving_clh_hosts(
    env: Mapping[str, str] | None = None,
) -> frozenset[str]:
  """Returns non-NX CLH hosts (empty in external mode) via `corp_overlay`."""
  return daemon_http_core.resolve_nx_non_serving_license_hosts(
      corp_overlay, env=env
  )


def _resolve_nx_corp_default_endpoints(
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[str, int], ...]:
  """Returns corp NX license endpoints ONLY in internal mode."""
  return daemon_http_core.resolve_nx_corp_default_endpoints(
      corp_overlay, _NX_LOOPBACK_TUNNEL_ENDPOINTS, env=env
  )


def _parse_configured_license_endpoints(*raw_specs: str) -> list[tuple[str, int, str]]:
  endpoints: list[tuple[str, int, str]] = []
  seen: set[tuple[str, int]] = set()
  for raw_spec in raw_specs:
    if license_preflight is not None:
      parsed = license_preflight.parse_license_spec(
          str(raw_spec or ""),
          default_port=_NX_LICENSE_DEFAULT_PORT,
          is_windows=(os.name == "nt"),
      )
      for host, port in parsed.endpoints:
        key = (host.lower(), port)
        if key not in seen:
          seen.add(key)
          endpoints.append((host, port, f"{port}@{host}"))
      continue
    for raw_tok in re.split(r"[;,]+", str(raw_spec or "")):
      tok = raw_tok.strip()
      if not tok or "@" not in tok:
        continue
      port_s, host = tok.split("@", 1)
      host = host.strip()
      try:
        port = int(port_s.strip())
      except ValueError:
        continue
      if not host or port <= 0:
        continue
      key = (host.lower(), port)
      if key in seen:
        continue
      seen.add(key)
      endpoints.append((host, port, f"{port}@{host}"))
  return endpoints


def _resolve_reachable_splm_servers() -> str:
  global _CACHED_REACHABLE_SPLM_LIC, _CACHED_REACHABLE_SPLM_TS, _LAST_VPN_TUNNEL_CONNECT_TS
  now = time.monotonic()
  is_ext = _is_nx_external_mode()

  # 1. Always honor explicit NX license environment overrides first.
  # In internal mode, restrict standalone overrides to NX-specific env vars so
  # a generic `LM_LICENSE_FILE` configured for another CAD tool on a multi-CAD
  # workstation never overwrites `SPLM_LICENSE_SERVER` instead of falling back
  # to corporate NX servers.
  override_vars = (
      _NX_LICENSE_ENV_VARS if is_ext else _NX_INTERNAL_LICENSE_ENV_VARS
  )
  non_empty_overrides = [
      val
      for var_name in override_vars
      if (val := str(os.environ.get(var_name) or "").strip())
  ]
  if is_ext:
    # External mode: never probe corporate CLH/DSPA servers or invoke VpnTunnel.
    return ";".join(non_empty_overrides)

  if non_empty_overrides:
    if license_preflight is not None:
      for ov_val in non_empty_overrides:
        parsed_ov = license_preflight.parse_license_spec(
            ov_val,
            default_port=_NX_LICENSE_DEFAULT_PORT,
            is_windows=(os.name == "nt"),
        )
        if parsed_ov.has_nodelocked_or_local_file:
          return ov_val
    override_eps = _parse_configured_license_endpoints(*non_empty_overrides)
    reachable_override = [
        spec
        for _, _, spec, ok in _probe_endpoints_parallel(
            override_eps, timeout_s=DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S
        )
        if ok
    ]
    if reachable_override:
      return ";".join(reachable_override)
    return ";".join(non_empty_overrides)

  # 2. Honor short 30s TTL cache for verified primary license servers only.
  if (
      _CACHED_REACHABLE_SPLM_LIC
      and (now - _CACHED_REACHABLE_SPLM_TS) < _SPLM_CACHE_TTL_S
  ):
    return _CACHED_REACHABLE_SPLM_LIC

  # 3. Probe primary corporate CLH & DSPA endpoints in parallel.
  primary_candidates = [
      ("license-server.local", 1717, "28000@localhost"),
      ("license-server.local.example.invalid", 1717, "1717@license-server.local.example.invalid"),
      ("127.0.0.1", 28000, "28000@localhost"),
      ("license-server.local", 28000, "28000@localhost"),
  ]
  probed_primary = _probe_endpoints_parallel(
      primary_candidates, timeout_s=DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S
  )
  if probed_primary and probed_primary[0][3]:
    _CACHED_REACHABLE_SPLM_LIC = "28000@localhost"
    _CACHED_REACHABLE_SPLM_TS = now
    return _CACHED_REACHABLE_SPLM_LIC

  reachable_primary = [
      spec for _, _, spec, ok in probed_primary[1:] if ok
  ]
  if reachable_primary:
    _CACHED_REACHABLE_SPLM_LIC = ";".join(reachable_primary)
    _CACHED_REACHABLE_SPLM_TS = now
    return _CACHED_REACHABLE_SPLM_LIC

  # 4. If primary corporate endpoints are unreachable on Windows, attempt a
  #    non-interactive DSPA `license_vpn` VpnTunnel connect (throttled to 60s),
  #    unless preflight already proved endpoints unreachable moments ago or
  #    auto-connect is explicitly disabled.
  recently_unreachable = (
      _LAST_NX_PREFLIGHT_UNREACHABLE_TS > 0.0
      and (now - _LAST_NX_PREFLIGHT_UNREACHABLE_TS) < 10.0
  )
  skip_vpn_tunnel_auto = (
      os.environ.get("GEMCAD_SKIP_NX_VPN_TUNNEL_AUTOCONNECT", "").strip() == "1"
  )
  if (
      os.name == "nt"
      and not recently_unreachable
      and not skip_vpn_tunnel_auto
      and (now - _LAST_VPN_TUNNEL_CONNECT_TS) > 60.0
  ):
    _LAST_VPN_TUNNEL_CONNECT_TS = now
    ice_exe = r"C:\Program Files\VpnClient\vpn_tunnel.exe"
    if os.path.isfile(ice_exe):
      try:
        subprocess.run(
            [ice_exe, "connect", "license_vpn"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=6.0,
            check=False,
            **_win_no_window_kwargs(),
        )
      except Exception:
        pass
      reachable_after = [
          spec
          for _, _, spec, ok in _probe_endpoints_parallel(
              primary_candidates, timeout_s=DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S
          )
          if ok
      ]
      if reachable_after:
        _CACHED_REACHABLE_SPLM_LIC = ";".join(reachable_after)
        _CACHED_REACHABLE_SPLM_TS = time.monotonic()
        return _CACHED_REACHABLE_SPLM_LIC

  # 5. Loopback fallbacks are never cached so an VpnTunnel reconnect promotes
  #    immediately on the very next call without restarting the MCP/daemon.
  loopback_candidates = [
      ("127.0.0.1", 1717, "1717@127.0.0.1"),
      ("127.0.0.2", 1717, "1717@127.0.0.2"),
      ("127.0.0.8", 28000, "28000@127.0.0.8"),
  ]
  reachable_loopback = [
      spec
      for _, _, spec, ok in _probe_endpoints_parallel(
          loopback_candidates, timeout_s=0.35
      )
      if ok
  ]
  if reachable_loopback:
    _CACHED_REACHABLE_SPLM_LIC = ""
    _CACHED_REACHABLE_SPLM_TS = 0.0
    return ";".join(reachable_loopback)

  _CACHED_REACHABLE_SPLM_LIC = ""
  _CACHED_REACHABLE_SPLM_TS = 0.0
  return "28000@localhost"


def _ensure_windows_nx_desktop_env(ugii_base: str, lic_servers: str, bundles: str) -> None:
  """Ensures translator DLL availability without mutating persistent Windows registry env vars.

  All UGII_* and license variables stay strictly process-scoped inside the env
  dict returned by `_build_nx_env()` (no writes to HKCU\\Environment or
  HKCU\\Software\\Siemens_PLM_Software\\Common_Licensing and no
  WM_SETTINGCHANGE broadcasts).
  """
  del lic_servers, bundles
  global _WINDOWS_DESKTOP_ENV_SYNCED
  if _WINDOWS_DESKTOP_ENV_SYNCED or os.name != "nt":
    return
  _WINDOWS_DESKTOP_ENV_SYNCED = True
  tbb_src = os.path.join(ugii_base, "NXBIN", "tbb12.dll")
  if os.path.isfile(tbb_src):
    for sub in ("STEP214UG", "IGES", "DXFDWG", "UGTO2D"):
      dst_dir = os.path.join(ugii_base, sub)
      dst_file = os.path.join(dst_dir, "tbb12.dll")
      if os.path.isdir(dst_dir) and not os.path.isfile(dst_file):
        try:
          shutil.copy2(tbb_src, dst_file)
        except Exception:
          pass


def _nx_version_sort_key(path_text: str) -> tuple[int, ...]:
  nums = [int(m) for m in re.findall(r"\d+", os.path.basename(path_text.rstrip("\\/")))]
  return tuple(nums) if nums else (0,)


def _find_running_exe_paths_win32(target_names: set[str]) -> list[str]:
  if os.name != "nt":
    return []
  found: list[str] = []
  try:
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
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

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap and snap != wintypes.HANDLE(-1).value:
      try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
          if pe.szExeFile.lower() in target_names and pe.th32ProcessID > 0:
            h_proc = k32.OpenProcess(0x1000, False, pe.th32ProcessID)
            if h_proc:
              try:
                buf = ctypes.create_unicode_buffer(1024)
                sz = wintypes.DWORD(1024)
                if k32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(sz)):
                  if buf.value and buf.value not in found:
                    found.append(buf.value)
              finally:
                k32.CloseHandle(h_proc)
          ok = k32.Process32NextW(snap, ctypes.byref(pe))
      finally:
        k32.CloseHandle(snap)
  except Exception:
    pass
  return found


def _discover_ugii_base_dir() -> str:
  # 1. Live running ugraf.exe / run_journal.exe on screen (matches exact active version).
  for exe_p in _find_running_exe_paths_win32({"ugraf.exe", "run_journal.exe"}):
    cand_base = os.path.dirname(os.path.dirname(exe_p))
    if os.path.isfile(os.path.join(cand_base, r"NXBIN\run_journal.exe")):
      return cand_base
  # 2. Explicit UGII_BASE_DIR environment variable.
  env_dir = os.environ.get("UGII_BASE_DIR", "").strip().rstrip("\\/")
  if env_dir and os.path.isfile(os.path.join(env_dir, r"NXBIN\run_journal.exe")):
    return env_dir
  # 3. Windows Registry App Paths / Siemens keys.
  if os.name == "nt":
    try:
      import winreg  # type: ignore[import-not-found]

      for subk in (
          r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\ugraf.exe",
      ):
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subk) as rk:
          exe_val, _ = winreg.QueryValueEx(rk, "")
          cand_base = os.path.dirname(os.path.dirname(str(exe_val).strip('"')))
          if os.path.isfile(os.path.join(cand_base, r"NXBIN\run_journal.exe")):
            return cand_base
    except Exception:
      pass
  # 4. Version-agnostic multi-drive scan sorted numerically descending (e.g. NX2506 > NX2412).
  candidates: list[str] = []
  for drive in ("C:", "D:", "E:"):
    for pat in (
        rf"{drive}\Program Files\Siemens\NX*",
        rf"{drive}\Siemens\NX*",
    ):
      for hit in glob.glob(pat):
        if os.path.isfile(os.path.join(hit, r"NXBIN\run_journal.exe")):
          candidates.append(hit)
  if candidates:
    candidates.sort(key=_nx_version_sort_key, reverse=True)
    return candidates[0]
  return r"C:\Program Files\Siemens\NX2412"


def _default_nx_prt_bytes(part_name: str = "gdm_nx_aerospace_bracket.prt") -> bytes:
  header = (
      f"#NX:2412 PART {part_name} PARASOLID_XT_36_1 "
      "SIEMENS_DISW_UGII_UTF8\r\n"
  ).encode("utf-8")
  return b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + header + (b"UGII_PRT_BODY\r\n" * 32)


_OPT_IN_NX_DEMO_PARTS = (
    "nx_aerospace_actuator_housing.prt",
    "nx_manifold_block_metric.prt",
)


def _seed_nxwork_directory(
    ugii_base: str, *, seed_demo_parts: bool = False
) -> list:
  """Ensures `C:\\NXWork` exists without polluting it with demo `.prt` files.

  Demo seeding is strictly opt-in (`seed_demo_parts=True` or
  `GEMCAD_NX_SEED_DEMO_PARTS=1`) so real engineers never see phantom demo parts
  in `discovered_files`.
  """
  nx_work = r"C:\NXWork" if os.name == "nt" else os.path.join(os.path.expanduser("~"), "NXWork")
  try:
    os.makedirs(nx_work, exist_ok=True)
  except OSError:
    return []
  allow_seed = bool(
      seed_demo_parts
      or os.environ.get("GEMCAD_NX_SEED_DEMO_PARTS", "").strip().lower()
      in ("1", "true", "yes")
  )
  if not allow_seed:
    return []
  target_names = _OPT_IN_NX_DEMO_PARTS
  existing = [
      os.path.join(nx_work, t)
      for t in target_names
      if os.path.isfile(os.path.join(nx_work, t))
      and os.path.getsize(os.path.join(nx_work, t)) > 10000
  ]
  if len(existing) == len(target_names):
    return existing
  seeded = []
  template_cands = []
  if ugii_base and os.path.isdir(ugii_base):
    for pat in (
        r"UGII\templates\model-plain-1-mm-template.prt",
        r"UGII\templates\*mm*template*.prt",
        r"UGII\templates\*.prt",
        r"MACH\resource\template_part\metric\*.prt",
    ):
      hits = sorted(glob.glob(os.path.join(ugii_base, pat)))[:3]
      if hits:
        template_cands.extend(hits)
        break
  src_tpl = template_cands[0] if template_cands else ""
  for target_name in target_names:
    dst = os.path.join(nx_work, target_name)
    if src_tpl and os.path.isfile(src_tpl) and os.path.isfile(dst):
      try:
        if os.path.getsize(dst) < 10000:
          os.chmod(dst, 0o644)
          os.remove(dst)
      except OSError:
        pass
    if not os.path.isfile(dst):
      try:
        if src_tpl and os.path.isfile(src_tpl):
          shutil.copy2(src_tpl, dst)
          os.chmod(dst, 0o644)
        else:
          pathlib.Path(dst).write_bytes(_default_nx_prt_bytes(target_name))
      except Exception:
        pass
    if os.path.isfile(dst):
      try:
        os.chmod(dst, 0o644)
      except OSError:
        pass
      seeded.append(dst)
  return seeded


def _build_nx_env(ugii_base: str, client_user: str = "") -> dict:
  eff_user = _apply_client_user(client_user)
  env = daemon_http_core.strip_daemon_token_env(os.environ)
  env["USER"] = eff_user
  env["USERNAME"] = eff_user
  env["LOGNAME"] = eff_user
  env["GEMCAD_CLIENT_USER"] = eff_user
  env["FLEXLM_TIMEOUT"] = (
      str(os.environ.get("GEMCAD_FLEXLM_TIMEOUT") or "1500000").strip()
      or "1500000"
  )
  env["UGII_KEEP_SYSTEM_LOG"] = "1"
  if os.name == "nt":
    nx_tmp = r"C:\cad_pool\tmp"
    try:
      os.makedirs(nx_tmp, exist_ok=True)
      env["TEMP"] = nx_tmp
      env["TMP"] = nx_tmp
      env["UGII_TMP_DIR"] = nx_tmp
    except OSError:
      pass
  env["UGII_BASE_DIR"] = ugii_base.rstrip("\\")
  env.setdefault("UGII_ROOT_DIR", os.path.join(ugii_base.rstrip("\\"), "NXBIN"))
  env.setdefault("UGII_LANG", "english")
  env.setdefault("PYTHONUTF8", "1")
  lic = _resolve_reachable_splm_servers()
  bundles = DEFAULT_BUNDLES
  _ensure_windows_nx_desktop_env(ugii_base, lic, bundles)
  if lic:
    env["SPLM_LICENSE_SERVER"] = lic
    env["UGS_LICENSE_SERVER"] = lic
    env["SALT_LICENSE_SERVER"] = lic
  env["UGS_LICENSE_BUNDLE"] = bundles
  env["UGII_FLEX_BUNDLE"] = bundles
  nxbin = os.path.join(ugii_base, "NXBIN")
  step_dir = os.path.join(ugii_base, "STEP214UG")
  prepend_dirs = [d for d in (nxbin, step_dir) if os.path.isdir(d)]
  if prepend_dirs:
    env["PATH"] = os.pathsep.join(prepend_dirs) + os.pathsep + env.get("PATH", "")
  return env


_FAST_CAPS_CACHE = {"ts": 0.0, "user": "", "data": None}
_FLEXNET_CAPS_CACHE = {"ts": 0.0, "user": "", "lic_cfg": "", "data": None}
_FLEXNET_CAPS_CACHE_TTL_S = 60.0
_FLEXNET_LMSTAT_TIMEOUT_S = 10.0
_FLEXNET_LMSTAT_FALLBACK_TIMEOUT_S = 5.0
_CAPS_CACHE_LOCK = threading.Lock()


def _flexnet_output_indicates_up(stdout_txt: str, feat: str) -> bool:
  return (
      feat in stdout_txt
      or "NX11110" in stdout_txt
      or "NX91110" in stdout_txt
      or "gateway" in stdout_txt
      or "license server UP" in stdout_txt
      or "ugslmd" in stdout_txt
      or "saltd" in stdout_txt
      or "Users of " in stdout_txt
  )


def _probe_single_flexnet_server(
    lmutil: str, probe_env: dict, srv: str, feat: str
) -> dict:
  try:
    proc = subprocess.run(
        [lmutil, "lmstat", "-f", feat, "-c", srv],
        stdin=subprocess.DEVNULL,
        env=probe_env,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=_FLEXNET_LMSTAT_TIMEOUT_S,
        **_win_no_window_kwargs(),
    )
    stdout_txt = proc.stdout or ""
    up = _flexnet_output_indicates_up(stdout_txt, feat)
    if not up:
      try:
        fb_proc = subprocess.run(
            [lmutil, "lmstat", "-S", "ugslmd", "-c", srv],
            stdin=subprocess.DEVNULL,
            env=probe_env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_FLEXNET_LMSTAT_FALLBACK_TIMEOUT_S,
            **_win_no_window_kwargs(),
        )
        fb_out = fb_proc.stdout or ""
        fb_up = _flexnet_output_indicates_up(fb_out, feat)
        if fb_up or (not stdout_txt.strip() and fb_out.strip()):
          proc = fb_proc
          stdout_txt = fb_out
          up = fb_up
      except Exception:
        pass
    return {
        "server": srv,
        "tcp_reachable": True,
        "reachable": up,
        "exit_code": proc.returncode,
        "raw_excerpt": stdout_txt[-500:].strip(),
    }
  except Exception as exc:
    return {
        "server": srv,
        "tcp_reachable": True,
        "reachable": False,
        "error": str(exc),
    }


def _probe_vpn_tunnel_status_concise() -> dict:
  ice_exe = DSPA_VPN_TUNNEL_EXE
  if not os.path.isfile(ice_exe):
    return {
        "installed": False,
        "vpn_tunnel_exe": ice_exe,
        "ds_sys_lic_listed": False,
        "corp_license_hosting_listed": False,
        "raw_concise_output": "",
    }
  try:
    proc = subprocess.run(
        [ice_exe, "status", "--output=concise"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=2.5,
        check=False,
        **_win_no_window_kwargs(),
    )
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    low_out = combined.lower()
    return {
        "installed": True,
        "vpn_tunnel_exe": ice_exe,
        "exit_code": int(proc.returncode),
        "ds_sys_lic_listed": (
            "license_vpn" in low_out or "license_vpn.example.invalid" in low_out
        ),
        "corp_license_hosting_listed": "license-network" in low_out,
        "raw_concise_output": combined[:1000],
    }
  except Exception as exc:
    return {
        "installed": True,
        "vpn_tunnel_exe": ice_exe,
        "ds_sys_lic_listed": False,
        "corp_license_hosting_listed": False,
        "raw_concise_output": "",
        "error": str(exc),
    }


def _discover_capabilities(
    probe_flexnet: bool = True,
    client_user: str = "",
    *,
    procs: list | None = None,
    skip_ux_context: bool = False,
    force_refresh: bool = False,
) -> dict:
  now_ts = time.monotonic()
  is_ext = _is_nx_external_mode()
  raw_splm_cfg = os.environ.get("SPLM_LICENSE_SERVER", "")
  raw_ugs_cfg = os.environ.get("UGS_LICENSE_SERVER", "")
  lic_cfg_key = f"{int(is_ext)}|{raw_splm_cfg}|{raw_ugs_cfg}"
  cached = None
  if not force_refresh:
    with _CAPS_CACHE_LOCK:
      if (
          not probe_flexnet
          and _FAST_CAPS_CACHE["data"] is not None
          and (now_ts - float(_FAST_CAPS_CACHE["ts"])) < 30.0
          and (not client_user or client_user == _FAST_CAPS_CACHE["user"])
      ):
        cached = dict(_FAST_CAPS_CACHE["data"])
      elif (
          probe_flexnet
          and _FLEXNET_CAPS_CACHE["data"] is not None
          and (now_ts - float(_FLEXNET_CAPS_CACHE["ts"]))
          < _FLEXNET_CAPS_CACHE_TTL_S
          and (not client_user or client_user == _FLEXNET_CAPS_CACHE["user"])
          and _FLEXNET_CAPS_CACHE.get("lic_cfg", "") == lic_cfg_key
      ):
        cached = dict(_FLEXNET_CAPS_CACHE["data"])
  if cached is not None:
    if not skip_ux_context:
      ugii_cached = str(cached.get("ugii_base_dir") or _discover_ugii_base_dir())
      cached["ux_preference"] = _inspect_nx_ux_context(
          ugii_cached, procs=procs
      )
    return cached

  os.environ.setdefault("UGS_LICENSE_BUNDLE", "NX91110;NX11110;NX93100")
  os.environ.setdefault("UGII_FLEX_BUNDLE", "NX91110;NX11110;NX93100")
  ugii = _discover_ugii_base_dir()
  seeded_files = _seed_nxwork_directory(ugii)
  bins = {}
  for rel in (
      r"NXBIN\ugraf.exe",
      r"NXBIN\ugs_router.exe",
      r"NXBIN\run_journal.exe",
      r"NXBIN\env_print.exe",
      r"NXBIN\ug_inspect.exe",
      r"UGFLEXLM\lmutil.exe",
      r"STEP214UG\step214ug.exe",
      r"STEP214UG\tbb12.dll",
      r"NXNASTRAN\bin\nastran.exe",
  ):
    fp = os.path.join(ugii, rel)
    if rel == r"STEP214UG\tbb12.dll":
      bins[rel] = os.path.isfile(fp) or os.path.isfile(
          os.path.join(ugii, r"NXBIN\tbb12.dll")
      )
    else:
      bins[rel] = os.path.isfile(fp)

  env = _build_nx_env(ugii, client_user=client_user)
  tcp_probes = {}
  base_probe_targets = (
      []
      if is_ext
      else [
          ("127.0.0.1", 28000, "28000@localhost"),
          (
              "license-server.local",
              1717,
              "28000@localhost",
          ),
          ("127.0.0.8", 28000, "28000@127.0.0.8"),
      ]
  )
  extra_lic_specs = (
      (
          raw_splm_cfg,
          raw_ugs_cfg,
          env.get("SPLM_LICENSE_SERVER", ""),
          env.get("UGS_LICENSE_SERVER", ""),
          env.get("SALT_LICENSE_SERVER", ""),
          env.get("UGSLMD_LICENSE_FILE", ""),
          env.get("LM_LICENSE_FILE", ""),
      )
      if is_ext
      else (
          raw_splm_cfg,
          raw_ugs_cfg,
          env.get("SPLM_LICENSE_SERVER", ""),
          env.get("UGS_LICENSE_SERVER", ""),
      )
  )
  for extra_ep in _parse_configured_license_endpoints(*extra_lic_specs):
    if all(
        (extra_ep[0].lower(), extra_ep[1]) != (b[0].lower(), b[1])
        for b in base_probe_targets
    ):
      base_probe_targets.append(extra_ep)

  if is_ext:
    if base_probe_targets:
      max_tcp_workers = min(6, len(base_probe_targets))
      with futures.ThreadPoolExecutor(max_workers=max_tcp_workers) as pool:
        tcp_futs = {
            f"{p_host}:{p_port}": pool.submit(
                _can_connect_tcp,
                p_host,
                p_port,
                DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S,
            )
            for p_host, p_port, _ in base_probe_targets
        }
        for key, fut in tcp_futs.items():
          try:
            tcp_probes[key] = bool(fut.result())
          except Exception:
            tcp_probes[key] = False
    vpn_tunnel_info = {}
    dspa_172_up = False
    stale_dspa_tunnel = False
    lic_report = {}
    any_reachable = any(tcp_probes.values())
  elif probe_flexnet:
    max_tcp_workers = min(6, len(base_probe_targets) + 1)
    with futures.ThreadPoolExecutor(max_workers=max_tcp_workers) as pool:
      tcp_futs = {
          f"{p_host}:{p_port}": pool.submit(
              _can_connect_tcp,
              p_host,
              p_port,
              DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S,
          )
          for p_host, p_port, _ in base_probe_targets
      }
      vpn_tunnel_fut = pool.submit(_probe_vpn_tunnel_status_concise)
      for key, fut in tcp_futs.items():
        try:
          tcp_probes[key] = bool(fut.result())
        except Exception:
          tcp_probes[key] = False
      try:
        vpn_tunnel_info = vpn_tunnel_fut.result()
      except Exception as exc:
        vpn_tunnel_info = {
            "installed": os.path.isfile(DSPA_VPN_TUNNEL_EXE),
            "vpn_tunnel_exe": DSPA_VPN_TUNNEL_EXE,
            "ds_sys_lic_listed": False,
            "corp_license_hosting_listed": False,
            "raw_concise_output": "",
            "error": str(exc),
        }
    dspa_172_up = bool(tcp_probes.get("127.0.0.1:28000", False))
    stale_dspa_tunnel = bool(
        vpn_tunnel_info.get("ds_sys_lic_listed") and not dspa_172_up
    )
    vpn_tunnel_info["stale_ds_sys_lic_tunnel"] = stale_dspa_tunnel
    lic_report = {
        "dspa_vpn_tunnel": {
            "server": "28000@localhost",
            "vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
            "vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
            "tcp_reachable": dspa_172_up,
            "reachable": dspa_172_up,
            "stale_vpn_tunnel_tunnel": stale_dspa_tunnel,
        }
    }
    any_reachable = dspa_172_up
  else:
    tcp_probes["127.0.0.1:28000"] = _can_connect_tcp(
        "127.0.0.1", 28000, timeout_s=DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S
    )
    if not tcp_probes["127.0.0.1:28000"] and os.path.isfile(DSPA_VPN_TUNNEL_EXE):
      vpn_tunnel_info = _probe_vpn_tunnel_status_concise()
    else:
      vpn_tunnel_info = {
          "installed": os.path.isfile(DSPA_VPN_TUNNEL_EXE),
          "vpn_tunnel_exe": DSPA_VPN_TUNNEL_EXE,
          "ds_sys_lic_listed": False,
          "corp_license_hosting_listed": False,
          "raw_concise_output": "",
      }
    dspa_172_up = bool(tcp_probes.get("127.0.0.1:28000", False))
    stale_dspa_tunnel = bool(
        vpn_tunnel_info.get("ds_sys_lic_listed") and not dspa_172_up
    )
    vpn_tunnel_info["stale_ds_sys_lic_tunnel"] = stale_dspa_tunnel
    lic_report = {
        "dspa_vpn_tunnel": {
            "server": "28000@localhost",
            "vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
            "vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
            "tcp_reachable": dspa_172_up,
            "reachable": dspa_172_up,
            "stale_vpn_tunnel_tunnel": stale_dspa_tunnel,
        }
    }
    any_reachable = dspa_172_up

  if probe_flexnet:
    lmutil = os.path.join(ugii, r"UGFLEXLM\lmutil.exe")
    if not os.path.isfile(lmutil):
      pf = os.environ.get("ProgramFiles", "").strip() or r"C:\Program Files"
      alt_cands = [
          shutil.which("lmutil.exe") or "",
          *sorted(
              glob.glob(
                  os.path.join(
                      pf, "Common Files", "SOLIDWORKS Shared", "*", "lmutil.exe"
                  )
              ),
              reverse=True,
          ),
      ]
      for alt in alt_cands:
        if alt and os.path.isfile(alt):
          lmutil = alt
          break
    probe_rows = (
        []
        if is_ext
        else [
            (
                "clh",
                "license-server.local",
                1717,
                "28000@localhost",
                "NX11110",
            ),
            (
                "dspa_vpn_tunnel",
                "127.0.0.1",
                28000,
                "28000@localhost",
                "NX91110",
            ),
            (
                "dspa_local_tunnel",
                "127.0.0.8",
                28000,
                "28000@127.0.0.8",
                "NX91110",
            ),
        ]
    )
    known_hp = {(r[1].lower(), r[2]) for r in probe_rows}
    for idx_extra, (ehost, eport, esrv) in enumerate(base_probe_targets):
      if (ehost.lower(), eport) not in known_hp:
        known_hp.add((ehost.lower(), eport))
        probe_rows.append((f"configured_{idx_extra}", ehost, eport, esrv, "NX91110"))

    if probe_rows and os.path.isfile(lmutil):
      probe_env = dict(env)
      probe_env["FLEXLM_TIMEOUT"] = "3000000"
      row_tcp_ok = {}
      lmstat_targets = []
      for label, host, port, srv, feat in probe_rows:
        tcp_ok = bool(
            tcp_probes.get(
                f"{host}:{port}", _can_connect_tcp(host, port, timeout_s=0.4)
            )
        )
        row_tcp_ok[label] = tcp_ok
        if tcp_ok:
          lmstat_targets.append((label, srv, feat))

      probed_reports = {}
      if len(lmstat_targets) == 1:
        t_label, t_srv, t_feat = lmstat_targets[0]
        probed_reports[t_label] = _probe_single_flexnet_server(
            lmutil, probe_env, t_srv, t_feat
        )
      elif len(lmstat_targets) > 1:
        with futures.ThreadPoolExecutor(
            max_workers=min(4, len(lmstat_targets))
        ) as pool:
          fut_map = {
              t_label: pool.submit(
                  _probe_single_flexnet_server,
                  lmutil,
                  probe_env,
                  t_srv,
                  t_feat,
              )
              for t_label, t_srv, t_feat in lmstat_targets
          }
          for t_label, t_srv, _ in lmstat_targets:
            try:
              probed_reports[t_label] = fut_map[t_label].result()
            except Exception as exc:
              probed_reports[t_label] = {
                  "server": t_srv,
                  "tcp_reachable": True,
                  "reachable": False,
                  "error": str(exc),
              }

      for row_rep in probed_reports.values():
        if row_rep.get("reachable"):
          any_reachable = True

      for label, host, port, srv, _ in probe_rows:
        tcp_ok = row_tcp_ok[label]
        if tcp_ok:
          lic_report[label] = probed_reports[label]
        elif label == "dspa_local_tunnel" and any_reachable:
          lic_report[label] = {
              "server": srv,
              "tcp_reachable": False,
              "reachable": False,
              "note": "Primary NX license server is UP; skipped redundant local tunnel probe.",
          }
        else:
          lic_report[label] = {
              "server": srv,
              "tcp_reachable": False,
              "reachable": False,
              "stale_vpn_tunnel_tunnel": (
                  stale_dspa_tunnel if label == "dspa_vpn_tunnel" else False
              ),
              "note": (
                  "Stale `license_vpn` tunnel in `vpn_tunnel status` while TCP 127.0.0.1:28000 is unreachable."
                  if (label == "dspa_vpn_tunnel" and stale_dspa_tunnel)
                  else f"TCP {host}:{port} not active on this host."
              ),
          }
    else:
      for label, host, port, srv, _ in probe_rows:
        tcp_ok = bool(tcp_probes.get(f"{host}:{port}", False))
        if tcp_ok:
          any_reachable = True
        lic_report[label] = {
            "server": srv,
            "tcp_reachable": tcp_ok,
            "reachable": tcp_ok,
            "stale_vpn_tunnel_tunnel": (
                stale_dspa_tunnel if label == "dspa_vpn_tunnel" else False
            ),
        }

  nastran_exe = os.path.join(ugii, r"NXNASTRAN\bin\nastran.exe")
  ux_pref = (
      {}
      if skip_ux_context
      else _inspect_nx_ux_context(
          ugii, procs=procs, discovered_files=seeded_files
      )
  )
  dspa_remediation = (
      {}
      if is_ext
      else {
          "dspa_license_server": "28000@localhost",
          "dspa_tcp_reachable": dspa_172_up,
          "vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
          "vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
          "ds_sys_lic_listed_in_vpn_tunnel": bool(
              vpn_tunnel_info.get("ds_sys_lic_listed")
          ),
          "stale_ds_sys_lic_tunnel": stale_dspa_tunnel,
          "needs_dspa_vpn_tunnel_reconnect": bool(
              stale_dspa_tunnel or (not any_reachable and not dspa_172_up)
          ),
          "powershell_remediation_command": DSPA_VPN_TUNNEL_REMEDIATION_PS,
          "powershell_paste_warning": DSPA_VPN_TUNNEL_PASTE_WARNING,
      }
  )
  res_caps = {
      "daemon_version": DAEMON_VERSION,
      "installed": bool(bins.get(r"NXBIN\run_journal.exe")),
      "ugii_base_dir": ugii,
      "binaries": bins,
      "nastran_exe": (
          nastran_exe if bins.get(r"NXNASTRAN\bin\nastran.exe") else ""
      ),
      "splm_license_server": env.get("SPLM_LICENSE_SERVER", ""),
      "ugs_license_server": env.get("UGS_LICENSE_SERVER", ""),
      "salt_license_server": env.get("SALT_LICENSE_SERVER", ""),
      "ugs_license_bundle": env.get("UGS_LICENSE_BUNDLE", ""),
      "client_user": env.get("GEMCAD_CLIENT_USER", env.get("USERNAME", "")),
      "windows_token_user": _get_windows_username(),
      "seeded_nxwork_files": seeded_files,
      "ux_preference": ux_pref,
      "tcp_probes": tcp_probes,
      "vpn_tunnel_status": vpn_tunnel_info,
      "dspa_vpn_tunnel_remediation": dspa_remediation,
      "licenses": lic_report,
      "license_status": {
          "reachable": any_reachable,
          "stale_ds_sys_lic_tunnel": stale_dspa_tunnel,
          "tiers": lic_report,
          "dspa_vpn_tunnel_remediation": dspa_remediation,
      },
  }
  with _CAPS_CACHE_LOCK:
    if probe_flexnet:
      _FLEXNET_CAPS_CACHE["ts"] = now_ts
      _FLEXNET_CAPS_CACHE["user"] = res_caps["client_user"]
      _FLEXNET_CAPS_CACHE["lic_cfg"] = lic_cfg_key
      _FLEXNET_CAPS_CACHE["data"] = dict(res_caps)
    else:
      _FAST_CAPS_CACHE["ts"] = now_ts
      _FAST_CAPS_CACHE["user"] = res_caps["client_user"]
      _FAST_CAPS_CACHE["data"] = dict(res_caps)
  return res_caps


_strip_nx_win_title_annotations = (
    daemon_http_core.strip_nx_title_part_annotations
)
_extract_outer_bracket_content = daemon_http_core.extract_outer_bracket_content
_parse_nx_window_part_info = daemon_http_core.parse_nx_window_part_info


def _fast_list_ugraf_pids_win32() -> set:
  if os.name != "nt":
    return set()
  pids = set()
  try:
    from ctypes import wintypes

    class _PE32W(ctypes.Structure):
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

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap and snap != wintypes.HANDLE(-1).value:
      try:
        pe = _PE32W()
        pe.dwSize = ctypes.sizeof(_PE32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
          if pe.szExeFile.lower() == "ugraf.exe" and pe.th32ProcessID > 0:
            pids.add(int(pe.th32ProcessID))
          ok = k32.Process32NextW(snap, ctypes.byref(pe))
      finally:
        k32.CloseHandle(snap)
  except Exception:
    pass
  return pids


_NX_AUXILIARY_WINDOW_TITLES = frozenset({
    "journal manager",
    "information",
    "listing window",
})
_NX_NONMODAL_INFO_TITLES = frozenset({"information", "listing window"})


def _fast_find_nx_windows() -> list:
  if not _is_windows_runtime():
    return []
  wins = []
  ugraf_pids = _fast_list_ugraf_pids_win32()
  if not ugraf_pids:
    return []
  try:
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    _win_cb = getattr(ctypes, "WINFUNCTYPE", None)
    WNDENUMPROC = (
        _win_cb(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        if _win_cb is not None
        else (lambda fn: fn)
    )

    def _cb(hwnd, _lparam):
      if user32.IsWindowVisible(hwnd):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid_int = int(pid.value)
        # Strictly require ownership by an actual ugraf.exe process; never
        # match unrelated browser/editor windows by title substring.
        if pid_int not in ugraf_pids:
          return True
        cls_buf = ctypes.create_unicode_buffer(80)
        user32.GetClassNameW(hwnd, cls_buf, 80)
        cls_name = cls_buf.value.strip()
        if cls_name == "#32770" or cls_name.lower() in (
            "ime",
            "msctfime ui",
            "tooltips_class32",
        ):
          return True
        title = _read_win32_window_text(user32, hwnd)
        if title:
          low_t = title.lower()
          if low_t in _NX_AUXILIARY_WINDOW_TITLES:
            return True
          child_titles = []
          has_surface_wnd = False

          def _child_cb(ch_hwnd, _lp):
            nonlocal has_surface_wnd
            if user32.IsWindowVisible(ch_hwnd):
              ch_cls = ctypes.create_unicode_buffer(64)
              user32.GetClassNameW(ch_hwnd, ch_cls, 64)
              if ch_cls.value == "NX_SURFACE_WND":
                has_surface_wnd = True
            if len(child_titles) < 120:
              ct = _read_win32_window_text(user32, ch_hwnd)
              if ct and ct not in child_titles:
                child_titles.append(ct)
            return True

          user32.EnumChildWindows(hwnd, WNDENUMPROC(_child_cb), 0)
          low_children = [c.lower() for c in child_titles]
          is_modeling = (
              has_surface_wnd
              or "modeling" in low_t
              or any(
                  k in low_children
                  for k in ("part navigator", "curve", "extrude", "sketch")
              )
          )
          is_gateway = (
              "gateway" in low_t
              or ("no part" in low_t)
              or (not is_modeling and "history" in low_children)
          )
          wins.append({
              "hwnd": int(hwnd),
              "pid": pid_int,
              "title": title,
              "class_name": cls_name,
              "has_3d_viewport": has_surface_wnd,
              "is_modeling": is_modeling,
              "is_gateway": is_gateway,
              "child_panels": [
                  c for c in child_titles
                  if c in (
                      "Part Navigator",
                      "Assembly Navigator",
                      "Constraint Navigator",
                      "Curve",
                      "Home",
                      "Extrude",
                      "History",
                      "System Navigator",
                  )
              ][:12] or child_titles[:10],
          })
      return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
  except Exception:
    pass
  return wins


_NX_TC_ENV_VARS = (
    "UGII_UGMGR_HTTP_URL",
    "TC_ROOT",
    "UGII_TEAMCENTER_VERSION",
)
_NX_TC_USER_ARG_RE = re.compile(r"(?:^|\s)-u=", flags=re.IGNORECASE)
_NX_SAFE_ALERT_EXACT_TITLES = frozenset({
    "graphics configuration error",
    "nx initialization error",
    "customer involvement program",
    "heartbeat failure",
    "router error",
    "warning",
    "information",
})
_NX_SAFE_ALERT_SUBSTRINGS = (
    "graphics configuration",
    "initialization error",
    "heartbeat",
    "router error",
)
_NX_SKIP_DIALOG_TOKENS = (
    "progress",
    "loading",
    "teamcenter",
    "saving",
    "updating",
    "importing",
    "exporting",
    "cancel",
    "stop",
)
_NX_POSITIVE_BUTTON_LABELS = frozenset({"ok", "continue", "close"})
_NX_ALERT_POSITIVE_BUTTON_LABELS = frozenset({"ok", "continue", "yes", "close"})


def _is_teamcenter_part_ref(ref: str) -> bool:
  raw = str(ref or "").strip()
  if not raw:
    return False
  norm = raw.upper()
  if (
      norm.startswith("@DB/")
      or norm.startswith("@DB\\")
      or norm.startswith("%UGMGR")
  ):
    return True
  if (
      "/" in raw
      and "\\" not in raw
      and ":" not in raw
      and not raw.startswith("/")
      and not raw.lower().endswith(".prt")
      and not os.path.exists(raw)
  ):
    return True
  return False


def _is_gemcad_sandbox_part_path(part_path: str) -> bool:
  raw = str(part_path or "").strip()
  if not raw or _is_teamcenter_part_ref(raw):
    return False
  norm = raw.replace("\\", "/").lower()
  return "/gemcad_sandboxes/" in f"/{norm}/"


def _cmdline_indicates_teamcenter(cmdline: str) -> bool:
  low = str(cmdline or "").strip().lower()
  if not low:
    return False
  return (
      "-pim=yes" in low
      or "ugmgr" in low
      or bool(_NX_TC_USER_ARG_RE.search(low))
  )


def _contains_any_token(text: str, tokens: tuple[str, ...]) -> bool:
  return any(tok in text for tok in tokens)


def _inspect_nx_ux_context(
    ugii_base: str,
    procs: list | None = None,
    discovered_files: list | None = None,
) -> dict:
  ugraf_exe = os.path.join(ugii_base, r"NXBIN\ugraf.exe")
  ugs_router_exe = os.path.join(ugii_base, r"NXBIN\ugs_router.exe")
  run_journal_exe = os.path.join(ugii_base, r"NXBIN\run_journal.exe")
  local_ugraf_installed = os.path.isfile(ugraf_exe)
  ugs_router_installed = os.path.isfile(ugs_router_exe)
  headless_available = os.path.isfile(run_journal_exe)

  fast_wins = _fast_find_nx_windows()
  win_titles = [str(w.get("title") or "") for w in fast_wins if w.get("title")]
  win_pids = [int(w.get("pid") or 0) for w in fast_wins if w.get("pid")]
  ugraf_cmdlines = []
  for raw_pid in sorted(_fast_list_ugraf_pids_win32()):
    if raw_pid not in win_pids:
      win_pids.append(raw_pid)
  if procs:
    for p in procs:
      if isinstance(p, dict) and str(p.get("ProcessName") or "").lower() in (
          "ugraf",
          "ugraf.exe",
      ):
        pid_v = int(p.get("Id") or 0)
        if pid_v and pid_v not in win_pids:
          win_pids.append(pid_v)
        t_v = str(p.get("MainWindowTitle") or "").strip()
        if t_v and t_v not in win_titles:
          win_titles.append(t_v)
        cmd_v = str(p.get("CommandLine") or "").strip()
        if cmd_v:
          ugraf_cmdlines.append(cmd_v)

  live_ugraf_running = bool(win_pids or win_titles)
  live_ugraf_is_modeling = (
      any(bool(w.get("is_modeling")) for w in fast_wins)
      or any("modeling" in t.lower() for t in win_titles)
  )
  live_ugraf_is_gateway = (
      any(bool(w.get("is_gateway")) for w in fast_wins)
      or any("gateway" in t.lower() for t in win_titles)
  )

  history_pax_found = False
  user_mtx_found = False
  recent_history_parts = []
  dspa_diag_installed = os.path.isfile(
      r"C:\Program Files\Siemens\google_tools\diagnostic\NXInstallDiagnosticsTool.exe.config"
  )
  if _is_windows_runtime():
    appdata_dirs = []
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
      appdata_dirs.extend(glob.glob(os.path.join(local_app, "Siemens", "NX*")))
    for u_cand in (_ACTIVE_CLIENT_USER, _get_windows_username()):
      safe_u = _sanitize_client_user(u_cand)
      if safe_u:
        appdata_dirs.extend(
            glob.glob(rf"C:\Users\{safe_u}\AppData\Local\Siemens\NX*")
        )
    for ad in sorted(set(appdata_dirs), reverse=True):
      hp = os.path.join(ad, "history.pax")
      um = os.path.join(ad, "user.mtx")
      if os.path.isfile(hp):
        history_pax_found = True
        if not recent_history_parts:
          try:
            raw_pax = pathlib.Path(hp).read_text(
                encoding="utf-8", errors="replace"
            )
            for m_hit in re.findall(
                r'filename\s*=\s*"([^"]+\.prt|@DB/[^"]+|%UGMGR[^"]*)"',
                raw_pax,
                flags=re.IGNORECASE,
            ):
              if m_hit not in recent_history_parts:
                recent_history_parts.append(m_hit)
              if len(recent_history_parts) >= 10:
                break
          except Exception:
            pass
      if os.path.isfile(um):
        user_mtx_found = True

  parsed_part = (
      _parse_nx_window_part_info(
          win_titles,
          discovered_files=discovered_files,
          recent_history_parts=recent_history_parts,
      )
      if live_ugraf_running
      else {"open_part_name": "", "open_part_title": "", "live_active_part": ""}
  )

  live_ugraf_teamcenter = bool(
      live_ugraf_running
      and (
          any(
              "teamcenter" in t.lower()
              or "managed" in t.lower()
              or "@db/" in t.lower()
              or "%ugmgr" in t.lower()
              for t in win_titles
          )
          or any(_cmdline_indicates_teamcenter(c) for c in ugraf_cmdlines)
          or any(os.environ.get(k, "").strip() for k in _NX_TC_ENV_VARS)
          or _is_teamcenter_part_ref(parsed_part.get("live_active_part", ""))
          or _is_teamcenter_part_ref(parsed_part.get("open_part_title", ""))
          or any(_is_teamcenter_part_ref(p) for p in recent_history_parts)
      )
  )

  is_frequent_user = bool(
      live_ugraf_running
      or history_pax_found
      or user_mtx_found
      or dspa_diag_installed
  )
  ui_bias_active = bool(
      local_ugraf_installed or live_ugraf_running or is_frequent_user
  )
  return {
      "preferred_execution_mode": (
          "interactive_gui" if ui_bias_active else "headless_journal"
      ),
      "ui_bias_active": ui_bias_active,
      "local_ugraf_installed": local_ugraf_installed,
      "ugs_router_installed": ugs_router_installed,
      "ugs_router_exe": ugs_router_exe if ugs_router_installed else "",
      "headless_available": headless_available,
      "live_ugraf_running": live_ugraf_running,
      "live_ugraf_pids": win_pids,
      "live_ugraf_window_titles": win_titles,
      "open_part_name": parsed_part["open_part_name"],
      "open_part_title": parsed_part["open_part_title"],
      "live_active_part": parsed_part["live_active_part"],
      "live_ugraf_is_modeling": live_ugraf_is_modeling,
      "live_ugraf_is_gateway": live_ugraf_is_gateway,
      "live_ugraf_teamcenter_managed": live_ugraf_teamcenter,
      "is_frequent_local_nx_user": is_frequent_user,
      "history_pax_found": history_pax_found,
      "user_mtx_found": user_mtx_found,
      "dspa_workstation_provisioned": dspa_diag_installed,
      "recent_history_parts": recent_history_parts,
      "recommended_gui_routing": (
          "ugs_router_into_active_ugraf"
          if live_ugraf_running
          else (
              "launch_or_route_ugraf_modeling"
              if ui_bias_active
              else "headless_only"
          )
      ),
      "agent_guidance": (
          "Local Siemens NX GUI detected. Default to UI-first bias: open/sync "
          "created and modified .prt parts in the engineer's live NX - Modeling "
          "window via ugs_router.exe (never spawn a duplicate standalone "
          "ugraf.exe in NX - Gateway). Pass headless=True only when running "
          "batch parameter sweeps, background metrology, or headless FEA."
      ),
  }


def _dismiss_nx_blocking_dialogs(
    allow_cancel_modals: bool = False,
    allow_sandbox_cgm_yes: bool = False,
) -> list:
  if not _is_windows_runtime():
    return []
  dismissed = []
  try:
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    _win_cb = getattr(ctypes, "WINFUNCTYPE", None)
    WNDENUMPROC = (
        _win_cb(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        if _win_cb is not None
        else (lambda fn: fn)
    )
    nx_wins = _fast_find_nx_windows()
    nx_pids = {int(w["pid"]) for w in nx_wins if w.get("pid")} | set(
        _fast_list_ugraf_pids_win32()
    )

    def _cb(hwnd, _lparam):
      if not user32.IsWindowVisible(hwnd):
        return True
      cls_buf = ctypes.create_unicode_buffer(64)
      user32.GetClassNameW(hwnd, cls_buf, 64)
      cls_val = cls_buf.value.strip()
      title = _read_win32_window_text(user32, hwnd)
      low_t = title.lower()
      if low_t == "journal manager":
        return True
      pid = wintypes.DWORD()
      user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
      pid_val = int(pid.value)

      is_nonmodal_info_title = (
          pid_val in nx_pids and low_t in _NX_NONMODAL_INFO_TITLES
      )
      if cls_val != "#32770":
        # Non-modal NX Information / Listing Window: safely hide via SW_HIDE
        # (never send WM_CLOSE or IDCANCEL, which can disrupt NX/Teamcenter).
        if is_nonmodal_info_title:
          has_prog = False

          def _chk_nonmodal_child(ch_hwnd, _lp):
            nonlocal has_prog
            c_cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(ch_hwnd, c_cls, 64)
            if "progress" in c_cls.value.strip().lower():
              has_prog = True
            return True

          user32.EnumChildWindows(hwnd, WNDENUMPROC(_chk_nonmodal_child), 0)
          if not has_prog and hasattr(user32, "ShowWindow"):
            user32.ShowWindow(hwnd, 0)  # SW_HIDE = 0
            dismissed.append(title or "nx_info_window")
        return True

      child_buttons = []
      child_texts = []
      has_progress_ctrl = False
      dlg_probe_budget = [_MAX_NX_MODAL_CHILD_TEXT_PROBES]
      dlg_timed_out: list[bool] = []
      allow_empty_fallback = pid_val in nx_pids

      def _inspect_child(ch_hwnd, _lp):
        nonlocal has_progress_ctrl
        c_cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(ch_hwnd, c_cls, 64)
        cls_low = c_cls.value.strip().lower()
        if "progress" in cls_low:
          has_progress_ctrl = True
        b_txt = (
            _read_win32_window_text(
                user32,
                ch_hwnd,
                class_name=cls_low,
                fallback_on_empty_caption=allow_empty_fallback,
                probe_budget=dlg_probe_budget,
                timed_out_out=dlg_timed_out,
            )
            .lower()
            .replace("&", "")
        )
        if b_txt:
          child_texts.append(b_txt)
        if cls_low == "button":
          ctrl_id = int(user32.GetDlgCtrlID(ch_hwnd) or 0)
          child_buttons.append((int(ch_hwnd), b_txt, ctrl_id))
        return True

      user32.EnumChildWindows(hwnd, WNDENUMPROC(_inspect_child), 0)

      is_sandbox_save_cgm = bool(
          allow_sandbox_cgm_yes
          and pid_val in nx_pids
          and "save cgm" in low_t
          and not has_progress_ctrl
          and "teamcenter" not in low_t
          and not any("teamcenter" in txt for txt in child_texts)
      )
      is_progress_or_tc = (
          has_progress_ctrl
          or _contains_any_token(low_t, _NX_SKIP_DIALOG_TOKENS)
          or any(
              _contains_any_token(txt, _NX_SKIP_DIALOG_TOKENS)
              for txt in child_texts
          )
      )
      if is_progress_or_tc and not is_sandbox_save_cgm:
        return True

      if (
          allow_cancel_modals
          and pid_val in nx_pids
          and low_t in ("new", "open", "save as")
      ):
        user32.PostMessageW(hwnd, 0x0111, 2, 0)  # WM_COMMAND IDCANCEL=2
        user32.PostMessageW(hwnd, 0x0100, 0x1B, 0)  # WM_KEYDOWN VK_ESCAPE
        user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        dismissed.append(title or "modal_cancel")
        return True

      is_known_alert_title = (
          low_t in _NX_SAFE_ALERT_EXACT_TITLES
          or _contains_any_token(low_t, _NX_SAFE_ALERT_SUBSTRINGS)
      )
      allowed_btn_labels = (
          frozenset({"yes"})
          if is_sandbox_save_cgm
          else (
              _NX_ALERT_POSITIVE_BUTTON_LABELS
              if is_known_alert_title
              else _NX_POSITIVE_BUTTON_LABELS
          )
      )
      matched_btn = next(
          (
              (ch_hw, cid)
              for ch_hw, b_txt, cid in child_buttons
              if b_txt in allowed_btn_labels
          ),
          None,
      )
      if is_nonmodal_info_title and matched_btn is None:
        btn1_info = user32.GetDlgItem(hwnd, 1)
        if not btn1_info and hasattr(user32, "ShowWindow"):
          user32.ShowWindow(hwnd, 0)  # SW_HIDE = 0
          dismissed.append(title or "nx_info_window")
          return True
      can_dismiss = (
          is_known_alert_title
          or (is_sandbox_save_cgm and matched_btn is not None)
          or (pid_val in nx_pids and matched_btn is not None)
      )
      if not can_dismiss:
        return True

      clicked = False
      if matched_btn is not None:
        ch_hw, ctrl_id = matched_btn
        user32.PostMessageW(ch_hw, 0x00F5, 0, 0)  # BM_CLICK
        user32.PostMessageW(hwnd, 0x0111, ctrl_id, ch_hw)
        clicked = True
      elif is_known_alert_title:
        btn1 = user32.GetDlgItem(hwnd, 1)
        if btn1:
          user32.PostMessageW(hwnd, 0x0111, 1, btn1)
          clicked = True
      # Never fall back to IDCANCEL (ctrl_id=2), which aborts Teamcenter/NX ops.
      if clicked:
        dismissed.append(title or "nx_alert")
      return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
  except Exception:
    pass
  return dismissed


_GUI_ROUTED_STATE_FILE = r"C:\cad_pool\nx_gui_routed_state.json"


def _resolve_live_gui_route_path(clean_part: str, active_ugraf_pids: list) -> tuple[str, bool]:
  """Returns `(route_part_path, used_companion_copy)`.

  Routes directly to `clean_part` without creating companion copy clutter on
  disk (I-10). In-process live `ugraf.exe` sessions activate and refresh parts
  via `SetActiveDisplay` + `UG_APP_MODELING`.
  """
  del active_ugraf_pids
  return clean_part, False


def _open_or_sync_part_in_nx_gui(
    part_path: str,
    launch_if_closed: bool = True,
    ensure_modeling_app: bool = True,
) -> dict:
  clean_part = str(part_path or "").strip()
  if os.name != "nt":
    return {
        "status": "skipped",
        "ok": False,
        "gui_synced": False,
        "reason": "non_windows_host",
        "part_path": clean_part,
    }
  if os.environ.get("GEMCAD_FORCE_HEADLESS_NX", "").strip() in ("1", "true", "yes"):
    return {
        "status": "skipped",
        "ok": False,
        "gui_synced": False,
        "reason": "forced_headless_env",
        "part_path": clean_part,
    }
  if not clean_part or not os.path.isfile(clean_part):
    return {
        "status": "skipped",
        "ok": False,
        "gui_synced": False,
        "reason": "part_file_missing",
        "part_path": clean_part,
    }

  ugii = _discover_ugii_base_dir()
  router_exe = os.path.join(ugii, r"NXBIN\ugs_router.exe")
  ugraf_exe = os.path.join(ugii, r"NXBIN\ugraf.exe")
  if not os.path.isfile(router_exe) and not os.path.isfile(ugraf_exe):
    return {
        "status": "skipped",
        "ok": False,
        "gui_synced": False,
        "reason": "nx_gui_binaries_not_installed",
        "part_path": clean_part,
    }

  sandbox_cgm_yes = _is_gemcad_sandbox_part_path(clean_part)
  dismissed_before = (
      _dismiss_nx_blocking_dialogs(allow_sandbox_cgm_yes=True)
      if sandbox_cgm_yes
      else _dismiss_nx_blocking_dialogs()
  )
  _cleanup_spawned_nx_routers()

  wins_before = _fast_find_nx_windows()
  if not wins_before and any("graphics" in d.lower() for d in dismissed_before):
    for _ in range(8):
      time.sleep(0.5)
      dismissed_before.extend(
          _dismiss_nx_blocking_dialogs(allow_sandbox_cgm_yes=True)
          if sandbox_cgm_yes
          else _dismiss_nx_blocking_dialogs()
      )
      wins_before = _fast_find_nx_windows()
      if wins_before:
        break

  had_live_ugraf = bool(wins_before)
  if not had_live_ugraf and not launch_if_closed:
    return {
        "status": "ok",
        "ok": True,
        "gui_synced": False,
        "reason": "ugraf_not_running_and_launch_if_closed_false",
        "part_path": clean_part,
    }

  active_pids = [int(w["pid"]) for w in wins_before if w.get("pid")]
  route_target, used_companion = _resolve_live_gui_route_path(
      clean_part, active_pids
  )

  routing_method = "none"
  work_dir = os.path.dirname(os.path.abspath(clean_part)) or r"C:\NXWork"
  nx_env = _build_nx_env(ugii)
  try:
    if os.path.isfile(router_exe):
      router_proc = subprocess.Popen(
          [router_exe, "-ug", "-use_file_dir", route_target],
          cwd=work_dir,
          env=nx_env,
          close_fds=True,
      )
      with _SPAWNED_NX_ROUTER_LOCK:
        _SPAWNED_NX_ROUTER_PROCS.append(router_proc)
      routing_method = (
          "ugs_router_into_existing_ugraf"
          if had_live_ugraf
          else "ugs_router_launch_ugraf"
      )
    elif os.path.isfile(ugraf_exe) and not had_live_ugraf:
      subprocess.Popen(
          [ugraf_exe, "-nx", f"-retrieve:{route_target}"],
          cwd=work_dir,
          env=nx_env,
          close_fds=True,
      )
      routing_method = "ugraf_retrieve_launch"
  except Exception as exc:
    return {
        "status": "error",
        "ok": False,
        "gui_synced": False,
        "error": str(exc),
        "part_path": clean_part,
    }

  dismissed_after = []
  poll_loops = 7 if had_live_ugraf else 44
  saw_win_ticks = 0
  for _ in range(poll_loops):
    time.sleep(0.45)
    newly_dismissed = (
        _dismiss_nx_blocking_dialogs(allow_sandbox_cgm_yes=True)
        if sandbox_cgm_yes
        else _dismiss_nx_blocking_dialogs()
    )
    if newly_dismissed:
      dismissed_after.extend(newly_dismissed)
    if _fast_find_nx_windows():
      saw_win_ticks += 1
      if saw_win_ticks >= 4 and not newly_dismissed:
        break

  wins_after = _fast_find_nx_windows()

  switched_to_modeling = False
  if wins_after:
    try:
      user32 = ctypes.windll.user32
      target_hwnd = int(wins_after[0]["hwnd"])
      if user32.IsIconic(target_hwnd):
        user32.ShowWindow(target_hwnd, 9)  # SW_RESTORE only if minimized
      user32.SetForegroundWindow(target_hwnd)
      user32.BringWindowToTop(target_hwnd)
      if ensure_modeling_app and any(
          bool(w.get("is_gateway")) and not bool(w.get("is_modeling"))
          for w in wins_after
      ):
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                (
                    "$ws = New-Object -ComObject WScript.Shell; "
                    f"$null = $ws.AppActivate({ int(wins_after[0]['pid']) }); "
                    "Start-Sleep -Milliseconds 150; "
                    "$ws.SendKeys('^%m')"
                ),
            ],
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            timeout=5.0,
            **_win_no_window_kwargs(),
        )
        switched_to_modeling = True
    except Exception:
      pass

  return {
      "status": "ok",
      "ok": True,
      "gui_synced": True,
      "routing_method": routing_method,
      "routed_part_path": route_target,
      "used_live_revision_companion": used_companion,
      "had_live_ugraf_before": had_live_ugraf,
      "switched_gateway_to_modeling": switched_to_modeling,
      "dismissed_dialogs": dismissed_before + dismissed_after,
      "nx_windows": _fast_find_nx_windows(),
      "part_path": clean_part,
  }


_NX_TRACKED_PROCESS_EXES = frozenset({
    "ugraf.exe",
    "run_journal.exe",
    "step214ug.exe",
    "licensingtool.exe",
})


_NX_PROC_CMDLINE_CACHE: dict[tuple[int, int], str] = {}
_NX_PROC_CMDLINE_LOCK = threading.Lock()


def _fast_list_nx_processes_win32() -> list | None:
  """Fast Win32 Toolhelp32 snapshot probe (<5ms, zero PowerShell/WMI)."""
  if os.name != "nt":
    return []
  try:
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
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

    class _FILETIME(ctypes.Structure):
      _fields_ = [
          ("dwLowDateTime", wintypes.DWORD),
          ("dwHighDateTime", wintypes.DWORD),
      ]

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
      return None
    found = []
    try:
      pe = _PROCESSENTRY32W()
      pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
      ok = k32.Process32FirstW(snap, ctypes.byref(pe))
      while ok:
        exe_low = str(pe.szExeFile or "").lower()
        if exe_low in _NX_TRACKED_PROCESS_EXES and pe.th32ProcessID > 0:
          exe_path = ""
          create_time = 0
          h_proc = k32.OpenProcess(0x1000, False, pe.th32ProcessID)
          if h_proc:
            try:
              buf = ctypes.create_unicode_buffer(1024)
              sz = wintypes.DWORD(1024)
              if k32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(sz)):
                exe_path = buf.value
              if hasattr(k32, "GetProcessTimes"):
                ft_create = _FILETIME()
                ft_exit = _FILETIME()
                ft_kernel = _FILETIME()
                ft_user = _FILETIME()
                if k32.GetProcessTimes(
                    h_proc,
                    ctypes.byref(ft_create),
                    ctypes.byref(ft_exit),
                    ctypes.byref(ft_kernel),
                    ctypes.byref(ft_user),
                ):
                  create_time = (int(ft_create.dwHighDateTime) << 32) | int(
                      ft_create.dwLowDateTime
                  )
            finally:
              k32.CloseHandle(h_proc)
          found.append({
              "Id": int(pe.th32ProcessID),
              "ProcessName": re.sub(r"\.exe$", "", str(pe.szExeFile), flags=re.IGNORECASE),
              "MainWindowTitle": "",
              "Path": exe_path,
              "CommandLine": "",
              "CreateTime": create_time,
          })
        ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
      k32.CloseHandle(snap)
    return found
  except Exception:
    return None


def _query_nx_cmdlines_powershell(pids: list[int]) -> dict[int, str]:
  """One-shot PowerShell CIM lookup for newly seen NX PIDs only."""
  clean_pids = sorted({int(p) for p in pids if int(p or 0) > 0})
  if not clean_pids:
    return {}
  flt = " OR ".join(f"ProcessId={p}" for p in clean_pids)
  ps_cmd = (
      f"@(Get-CimInstance Win32_Process -Filter \"{flt}\" "
      "-ErrorAction SilentlyContinue | Select-Object ProcessId,CommandLine | "
      "ForEach-Object { [PSCustomObject]@{ Id=[int]$_.ProcessId; "
      "CommandLine=[string]$_.CommandLine } }) | ConvertTo-Json -Compress"
  )
  out: dict[int, str] = {}
  try:
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=3.0,
        **_win_no_window_kwargs(),
    )
    raw = (proc.stdout or "").strip()
    if raw and raw != "null":
      parsed = json.loads(raw)
      rows = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
      for row in rows:
        if isinstance(row, dict):
          pid_i = int(row.get("Id") or 0)
          if pid_i > 0:
            out[pid_i] = str(row.get("CommandLine") or "")
  except Exception:
    return {}
  return out


def _list_nx_processes() -> list:
  if os.name != "nt":
    return []
  fast_procs = _fast_list_nx_processes_win32()
  if fast_procs is not None:
    if not fast_procs:
      with _NX_PROC_CMDLINE_LOCK:
        _NX_PROC_CMDLINE_CACHE.clear()
      return []
    win_title_by_pid: dict[int, str] = {}
    try:
      for win in _fast_find_nx_windows() or ():
        if not isinstance(win, dict):
          continue
        w_pid = int(win.get("pid") or 0)
        w_title = str(win.get("title") or "").strip()
        if w_pid > 0 and w_title:
          if w_pid not in win_title_by_pid or bool(win.get("is_modeling")):
            win_title_by_pid[w_pid] = w_title
    except Exception:
      pass
    active_keys: set[tuple[int, int]] = set()
    missing_entries: list[tuple[int, int]] = []
    with _NX_PROC_CMDLINE_LOCK:
      for item in fast_procs:
        if not isinstance(item, dict):
          continue
        pid_i = int(item.get("Id") or 0)
        ct_i = int(item.get("CreateTime") or 0)
        key = (pid_i, ct_i)
        if pid_i > 0:
          active_keys.add(key)
          existing_cmd = str(item.get("CommandLine") or "").strip()
          if existing_cmd:
            _NX_PROC_CMDLINE_CACHE[key] = existing_cmd
          elif key not in _NX_PROC_CMDLINE_CACHE:
            missing_entries.append(key)
      for stale_key in list(_NX_PROC_CMDLINE_CACHE.keys()):
        if stale_key not in active_keys:
          _NX_PROC_CMDLINE_CACHE.pop(stale_key, None)
    if missing_entries:
      queried = _query_nx_cmdlines_powershell([k[0] for k in missing_entries])
      with _NX_PROC_CMDLINE_LOCK:
        for key in missing_entries:
          _NX_PROC_CMDLINE_CACHE[key] = str(queried.get(key[0], "") or "")
    out_procs = []
    with _NX_PROC_CMDLINE_LOCK:
      for item in fast_procs:
        if not isinstance(item, dict):
          continue
        row = dict(item)
        pid_i = int(row.get("Id") or 0)
        ct_i = int(row.get("CreateTime") or 0)
        if pid_i > 0:
          if not str(row.get("MainWindowTitle") or "").strip():
            row["MainWindowTitle"] = win_title_by_pid.get(pid_i, "")
          if not str(row.get("CommandLine") or "").strip():
            row["CommandLine"] = _NX_PROC_CMDLINE_CACHE.get((pid_i, ct_i), "")
        out_procs.append(row)
    return out_procs

  ps_cmd = (
      "$procs = Get-CimInstance Win32_Process -Filter "
      "\"Name='ugraf.exe' OR Name='run_journal.exe' OR Name='step214ug.exe' OR Name='LicensingTool.exe'\" "
      "-ErrorAction SilentlyContinue | Select-Object ProcessId,Name,CommandLine,ExecutablePath; "
      "$gp = @{}; "
      "Get-Process -Name ugraf,run_journal,step214ug,LicensingTool -ErrorAction SilentlyContinue | "
      "ForEach-Object { $gp[$_.Id] = [string]$_.MainWindowTitle }; "
      "@($procs | ForEach-Object { [PSCustomObject]@{ "
      "Id = [int]$_.ProcessId; "
      "ProcessName = [string]($_.Name -replace '\\.exe$',''); "
      "MainWindowTitle = [string]($gp[[int]$_.ProcessId]); "
      "Path = [string]$_.ExecutablePath; "
      "CommandLine = [string]$_.CommandLine } }) | ConvertTo-Json -Compress"
  )
  try:
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=3.0,
        **_win_no_window_kwargs(),
    )
    raw = proc.stdout.strip()
    if not raw or raw == "null":
      return []
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
      return [parsed]
    return parsed if isinstance(parsed, list) else []
  except Exception:
    return []


_NX_TC_XML = os.environ.get("GEMCAD_NX_TC_XML", "").strip()
_NX_LIVE_BRIDGE_DIR = r"C:\cad_pool\nx_live_bridge"
_NX_LIVE_WRAPPER_PATH = os.path.join(
    _NX_LIVE_BRIDGE_DIR, "gemcad_nx_live_wrapper.py"
)
_NX_LIVE_CURRENT_JSON = os.path.join(
    _NX_LIVE_BRIDGE_DIR, "current_journal.json"
)
_NX_LIVE_BIND_JSON = os.path.join(
    _NX_LIVE_BRIDGE_DIR, "bind_state.json"
)
_NX_LIVE_ERR_JSON = os.path.join(
    _NX_LIVE_BRIDGE_DIR, "wrapper_error.json"
)


def _check_teamcenter_and_storage(probed_path: str = "", procs: list | None = None) -> dict:
  proc_list = procs if procs is not None else _list_nx_processes()
  pim_active = any(
      _cmdline_indicates_teamcenter(str(p.get("CommandLine") or ""))
      for p in proc_list
      if isinstance(p, dict)
  )
  fcc_home = os.environ.get("FCC_HOME", "").strip()
  ugmgr_url = os.environ.get("UGII_UGMGR_HTTP_URL", "").strip()
  tc_root = os.environ.get("TC_ROOT", "").strip()
  tc_ver = os.environ.get("UGII_TEAMCENTER_VERSION", "").strip()
  nxtcxml_exists = os.path.isfile(_NX_TC_XML)
  norm_p = str(probed_path or "").strip()
  low_p = norm_p.replace("/", "\\").lower()
  ro_attr = False
  exists_p = False
  is_tc_path = bool(
      norm_p.startswith("@DB")
      or norm_p.startswith("%UGMGR")
      or "\\fcccache\\" in low_p
      or "\\tc_cache\\" in low_p
  )
  if os.name == "nt" and norm_p and not is_tc_path and os.path.exists(norm_p):
    exists_p = True
    try:
      attrs = ctypes.windll.kernel32.GetFileAttributesW(norm_p)
      if attrs != 0xFFFFFFFF and (attrs & 0x1):
        ro_attr = True
    except Exception:
      pass
    if not os.access(norm_p, os.W_OK):
      ro_attr = True
  return {
      "probed_path": norm_p,
      "exists_on_windows": exists_p,
      "file_attribute_readonly": ro_attr,
      "teamcenter_path_detected": is_tc_path,
      "teamcenter_pim_active": pim_active,
      "teamcenter_fcc_detected": bool(
          fcc_home or ugmgr_url or tc_root or tc_ver or is_tc_path or pim_active
      ),
      "fcc_home": fcc_home,
      "ugii_ugmgr_http_url": ugmgr_url,
      "tc_root": tc_root,
      "ugii_teamcenter_version": tc_ver,
      "nxtcxml_exists": nxtcxml_exists,
      "nxtcxml_path": _NX_TC_XML if nxtcxml_exists else "",
  }


_NX_SAFE_HELPERS_SOURCE = __GEMCAD_NX_SAFE_HELPERS_SOURCE__
_NX_ERROR_ENRICHER_SOURCE = __GEMCAD_NX_ERROR_ENRICHER_SOURCE__
_RUNTIME_INTROSPECT_SOURCE = "__GEMCAD_RUNTIME_INTROSPECT_SOURCE__"
_NX_LIVE_WRAPPER_HELPERS_SOURCE = __GEMCAD_NX_LIVE_WRAPPER_HELPERS_SOURCE__
_NX_LIVE_WRAPPER_BODY_SOURCE = __GEMCAD_NX_LIVE_WRAPPER_BODY_SOURCE__
_NX_COLD_JOURNAL_WRAPPER_TEMPLATE = __GEMCAD_NX_COLD_JOURNAL_WRAPPER_TEMPLATE__
_NX_OPTIMIZE_EXPRESSIONS_JOURNAL_TEMPLATE = (
    __GEMCAD_NX_OPTIMIZE_EXPRESSIONS_JOURNAL_TEMPLATE__
)
_NX_RUNTIME_INTROSPECT_MOD_CACHE: Any = None


def _render_placeholder_template(
    template: str, replacements: dict[str, str]
) -> str:
  """Substitutes exact placeholder tokens in one pass without re-scanning."""
  if not replacements:
    return template
  pattern = re.compile("|".join(re.escape(key) for key in replacements))
  return pattern.sub(lambda match: replacements[match.group(0)], template)


def _load_nx_runtime_introspect_source() -> str:
  """Returns hydrated `runtime_introspect.py` source or sibling file fallback."""
  if (
      isinstance(_RUNTIME_INTROSPECT_SOURCE, str)
      and _RUNTIME_INTROSPECT_SOURCE
      and not _RUNTIME_INTROSPECT_SOURCE.startswith("__GEMCAD_")
  ):
    return _RUNTIME_INTROSPECT_SOURCE
  try:
    here = pathlib.Path(__file__).resolve().parent
    for cand in (
        here / "runtime_scripts" / "runtime_introspect.py",
        here / "runtime_introspect.py",
    ):
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
  except Exception:
    pass
  return ""


def _run_nx_daemon_runtime_introspection(
    exc: BaseException,
    ns_dict: dict[str, Any] | None,
    user_src: str,
) -> dict[str, Any] | None:
  """Fail-open read-only runtime introspection for NXOpen exceptions."""
  global _NX_RUNTIME_INTROSPECT_MOD_CACHE
  try:
    mod = _NX_RUNTIME_INTROSPECT_MOD_CACHE
    if mod is None:
      src = _load_nx_runtime_introspect_source()
      if not src:
        return None
      mod = py_types.ModuleType("_gemcad_nx_runtime_introspect")
      exec(compile(src, "<runtime_introspect>", "exec"), mod.__dict__)
      _NX_RUNTIME_INTROSPECT_MOD_CACHE = mod
    return mod.introspect_python_exception(
        exc,
        engine="nx",
        version="NX2412",
        namespace=ns_dict,
        user_source=user_src,
    )
  except BaseException:
    return None


_NX_LIVE_WRAPPER_SOURCE = (
    """import ast, ctypes, gc, importlib, json, math, os, re, sys, tempfile, threading, time, traceback, types
import NXOpen
"""
    + "\n"
    + _NX_SAFE_HELPERS_SOURCE
    + "\n"
    + _NX_ERROR_ENRICHER_SOURCE
    + "\n"
    + "_GEMCAD_RUNTIME_INTROSPECT_SOURCE ="
    f" {_load_nx_runtime_introspect_source()!r}\n"
    + """
def _gemcad_live_runtime_introspect(exc, ns_dict, user_src, script_filename=""):
  try:
    if not _GEMCAD_RUNTIME_INTROSPECT_SOURCE:
      return None
    _mod = types.ModuleType("_gemcad_live_runtime_introspect")
    exec(compile(_GEMCAD_RUNTIME_INTROSPECT_SOURCE, "<runtime_introspect>", "exec"), _mod.__dict__)
    _fnames = tuple(
        fn
        for fn in (
            script_filename,
            "<gemcad_live>",
            "*payload_*.py",
            "<nxopen_*journal>",
            "<string>",
        )
        if fn
    )
    return _mod.introspect_python_exception(
        exc,
        engine="nx",
        version="NX2412",
        namespace=ns_dict,
        user_source=user_src,
        user_filenames=_fnames,
    )
  except BaseException:
    return None
"""
    + "\n"
    + _NX_LIVE_WRAPPER_HELPERS_SOURCE
    + "\n"
    + _NX_LIVE_WRAPPER_BODY_SOURCE
)


def _capture_nx_hwnd_png(
    hwnd: int,
    out_png: str,
    max_dim: int = 1400,
    timeout_s: float | None = None,
) -> dict:
  if os.name != "nt" or not hwnd:
    return {"captured": False}
  eff_timeout_s = _resolve_env_positive_float(
      "GEMCAD_NX_PRINTWINDOW_TIMEOUT_S",
      DEFAULT_NX_PRINTWINDOW_TIMEOUT_S if timeout_s is None else float(timeout_s),
      minimum_s=1.0,
  )
  if timeout_s is not None and float(timeout_s) > 0:
    eff_timeout_s = min(eff_timeout_s, max(1.0, float(timeout_s)))
  try:
    from ctypes import wintypes

    u32 = ctypes.windll.user32
    g32 = ctypes.windll.gdi32
    try:
      if hasattr(u32, "IsHungAppWindow") and u32.IsHungAppWindow(int(hwnd)):
        return {
            "captured": False,
            "hung_window": True,
            "error": "Target NX window is unresponsive (IsHungAppWindow=True).",
        }
    except Exception:
      pass
    rc = wintypes.RECT()
    u32.GetWindowRect(int(hwnd), ctypes.byref(rc))
    sw = max(1, int(rc.right) - int(rc.left))
    sh = max(1, int(rc.bottom) - int(rc.top))
    scale = min(1.0, float(max_dim) / float(max(sw, sh)))
    dw = max(1, int(round(sw * scale)))
    dh = max(1, int(round(sh * scale)))

    class _BITMAPINFOHEADER(ctypes.Structure):
      _fields_ = [
          ("biSize", wintypes.DWORD),
          ("biWidth", wintypes.LONG),
          ("biHeight", wintypes.LONG),
          ("biPlanes", wintypes.WORD),
          ("biBitCount", wintypes.WORD),
          ("biCompression", wintypes.DWORD),
          ("biSizeImage", wintypes.DWORD),
          ("biXPelsPerMeter", wintypes.LONG),
          ("biYPelsPerMeter", wintypes.LONG),
          ("biClrUsed", wintypes.DWORD),
          ("biClrImportant", wintypes.DWORD),
      ]

    hdc_w = u32.GetWindowDC(int(hwnd))
    hdc_full = g32.CreateCompatibleDC(hdc_w)
    hbmp_full = g32.CreateCompatibleBitmap(hdc_w, sw, sh)
    old_full = g32.SelectObject(hdc_full, hbmp_full)

    pw_box = {"ok": False, "err": ""}
    def _do_print_window():
      try:
        pw_box["ok"] = bool(u32.PrintWindow(int(hwnd), hdc_full, 2))
      except Exception as exc:
        pw_box["err"] = str(exc)

    pw_thread = threading.Thread(target=_do_print_window, daemon=True)
    pw_thread.start()
    pw_thread.join(timeout=eff_timeout_s)
    if pw_thread.is_alive():
      return {
          "captured": False,
          "timed_out": True,
          "error": f"PrintWindow timed out after {eff_timeout_s:.1f}s",
      }
    pw_ok = pw_box["ok"]

    hdc_m = g32.CreateCompatibleDC(hdc_w)
    hbmp = g32.CreateCompatibleBitmap(hdc_w, dw, dh)
    old = g32.SelectObject(hdc_m, hbmp)
    g32.SetStretchBltMode(hdc_m, 4)
    g32.StretchBlt(hdc_m, 0, 0, dw, dh, hdc_full, 0, 0, sw, sh, 0x00CC0020)

    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = dw
    bmi.biHeight = -dh
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0
    buf = ctypes.create_string_buffer(dw * dh * 4)
    g32.GetDIBits(hdc_m, hbmp, 0, dh, buf, ctypes.byref(bmi), 0)

    g32.SelectObject(hdc_m, old)
    g32.DeleteObject(hbmp)
    g32.DeleteDC(hdc_m)
    g32.SelectObject(hdc_full, old_full)
    g32.DeleteObject(hbmp_full)
    g32.DeleteDC(hdc_full)
    u32.ReleaseDC(int(hwnd), hdc_w)

    bgra = bytearray(buf.raw)
    raw_rows = bytearray()
    stride = dw * 4
    for y in range(dh):
      raw_rows.append(0)
      row = bgra[y * stride : (y + 1) * stride]
      rgb = bytearray(dw * 3)
      rgb[0::3] = row[2::4]
      rgb[1::3] = row[1::4]
      rgb[2::3] = row[0::4]
      raw_rows.extend(rgb)

    def _pchunk(tag: bytes, data: bytes) -> bytes:
      return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", dw, dh, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _pchunk(b"IHDR", ihdr)
        + _pchunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
        + _pchunk(b"IEND", b"")
    )
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    pathlib.Path(out_png).write_bytes(png_bytes)
    return {"captured": True, "pw_ok": int(pw_ok), "size": [dw, dh], "path": out_png}
  except Exception as exc:
    return {"captured": False, "error": str(exc)}


_NX_WRAPPER_SHA8 = hashlib.sha256(
    _NX_LIVE_WRAPPER_SOURCE.encode("utf-8")
).hexdigest()[:8]
_LOOPBACK_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _cleanup_legacy_nx_bridge_artifacts() -> None:
  """Removes stale `.dll`/`.cs`/payload scratch files in `_NX_LIVE_BRIDGE_DIR`."""
  if not os.path.isdir(_NX_LIVE_BRIDGE_DIR):
    return
  for pat in (
      "GemCadLiveBridge_*",
      "bridge_pid_*.json",
      "bridge_startup_error.txt",
      "payload_*.py",
  ):
    for match_p in glob.glob(os.path.join(_NX_LIVE_BRIDGE_DIR, pat)):
      try:
        if os.path.isfile(match_p):
          os.remove(match_p)
      except OSError:
        pass


_DAEMON_ENRICHER_NS: dict = {"re": re}
exec(
    compile(_NX_ERROR_ENRICHER_SOURCE, "<gemcad_daemon_nx_enricher>", "exec"),
    _DAEMON_ENRICHER_NS,
    _DAEMON_ENRICHER_NS,
)


def _daemon_enrich_nxopen_error(
    error_msg: str, tb_text: str = "", user_src: str = ""
) -> str:
  return _DAEMON_ENRICHER_NS["enrich_nxopen_error_message"](
      error_msg, tb_text, user_src
  )


def _extract_nx_script_error(parsed: dict, inner_res: dict | None = None) -> str:
  if isinstance(parsed, dict) and parsed.get("ok") is False:
    top_err = parsed.get("error")
    if isinstance(top_err, str) and top_err.strip():
      return top_err.strip()
  res_obj = (
      inner_res
      if isinstance(inner_res, dict)
      else (
          parsed.get("result")
          if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict)
          else {}
      )
  )
  for err_key in ("py_err", "error"):
    val = res_obj.get(err_key)
    if isinstance(val, str) and val.strip():
      return val.strip()
  if (
      res_obj.get("ok") is False
      or str(res_obj.get("status") or "").strip().lower() == "error"
  ):
    for err_key in ("message", "reason", "traceback"):
      val = res_obj.get(err_key)
      if isinstance(val, str) and val.strip():
        return val.strip()
    return "user_script_error"
  if isinstance(parsed, dict) and parsed.get("ok") is False:
    for err_key in ("error", "reason", "message"):
      val = parsed.get(err_key)
      if isinstance(val, str) and val.strip():
        return val.strip()
    return "user_script_error"
  return ""


def _ensure_nx_live_wrapper_files() -> str:
  os.makedirs(_NX_LIVE_BRIDGE_DIR, exist_ok=True)
  versioned_wrapper = os.path.join(
      _NX_LIVE_BRIDGE_DIR, f"gemcad_nx_live_wrapper_{_NX_WRAPPER_SHA8}.py"
  )
  expected_ascii = _NX_LIVE_WRAPPER_SOURCE.encode(
      "ascii", errors="ignore"
  ).decode("ascii")
  for wp_target in (versioned_wrapper, _NX_LIVE_WRAPPER_PATH):
    needs_write = True
    if os.path.isfile(wp_target):
      try:
        if (
            pathlib.Path(wp_target).read_text(encoding="ascii", errors="ignore")
            == expected_ascii
        ):
          needs_write = False
      except OSError:
        needs_write = True
    if needs_write:
      pathlib.Path(wp_target).write_text(expected_ascii, encoding="ascii")
  return versioned_wrapper


def _read_live_bind_state() -> dict:
  """Reads pinned `ugraf.exe` PID and last known live part from `_NX_LIVE_BIND_JSON`."""
  if not os.path.isfile(_NX_LIVE_BIND_JSON):
    return {"ugraf_pid": 0, "part_path": ""}
  try:
    raw = json.loads(pathlib.Path(_NX_LIVE_BIND_JSON).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
      return {
          "ugraf_pid": int(raw.get("ugraf_pid") or 0),
          "part_path": str(raw.get("part_path") or "").strip(),
      }
  except Exception:
    pass
  return {"ugraf_pid": 0, "part_path": ""}


def _select_target_nx_window(
    nx_wins: list[dict],
    active_part_path: str = "",
    *,
    preferred_pid: int = 0,
    target_pid: int = 0,
) -> dict | None:
  """Selects the best live `ugraf.exe` window with deterministic PID pinning.

  Precedence:
    1. Explicit `target_pid` present in `nx_wins`.
    2. Exact window-title part match for an explicitly requested `active_part_path`.
    3. Existing live `preferred_pid` / `bound_pid` still present in `nx_wins`.
    4. `modeling_wins[0]` (else `nx_wins[0]`).
  """
  if not nx_wins:
    return None
  modeling_wins = [w for w in nx_wins if w.get("is_modeling")]
  req_pid = int(target_pid or 0)
  if req_pid > 0:
    for pool in (modeling_wins, nx_wins):
      for win in pool:
        if int(win.get("pid") or 0) == req_pid:
          return win
  target_ref = str(active_part_path or "").strip()
  if target_ref:
    norm_leaf = target_ref.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    norm_stem = os.path.splitext(norm_leaf)[0]
    for pool in (modeling_wins, nx_wins):
      if not pool:
        continue
      if norm_leaf:
        for win in pool:
          t_low = str(win.get("title") or "").lower()
          if norm_leaf in t_low:
            return win
      if norm_stem:
        stem_pat = re.compile(
            rf"(?<![a-z0-9_]){re.escape(norm_stem)}(?![a-z0-9_])"
        )
        for win in pool:
          t_low = str(win.get("title") or "").lower()
          if stem_pat.search(t_low):
            return win
  pref_pid = int(preferred_pid or 0)
  if pref_pid > 0:
    for pool in (modeling_wins, nx_wins):
      for win in pool:
        if int(win.get("pid") or 0) == pref_pid:
          return win
  return modeling_wins[0] if modeling_wins else nx_wins[0]


_NX_TRANSIENT_PROGRESS_DIALOG_TOKENS = (
    "work in progress",
    "loading",
    "opening",
    "updating",
    "saving",
    "regenerating",
    "generating",
    "downloading",
    "initializing",
    "processing",
)
_DEFAULT_NX_PROGRESS_SETTLE_WAIT_S = 6.0


def _is_transient_nx_progress_dialog(title: str) -> bool:
  """Returns True when a dialog title is a non-interactive NX progress bar."""
  low = str(title or "").strip().lower()
  if not low:
    return False
  return any(tok in low for tok in _NX_TRANSIENT_PROGRESS_DIALOG_TOKENS)


def _resolve_nx_progress_settle_wait_s() -> float:
  raw = os.environ.get("GEMCAD_NX_PROGRESS_SETTLE_WAIT_S", "").strip()
  if raw:
    try:
      val = float(raw)
      if val >= 0.0:
        return min(val, 30.0)
    except ValueError:
      pass
  return _DEFAULT_NX_PROGRESS_SETTLE_WAIT_S


def _find_blocking_nx_modal_dialog(
    u32,
    target_pid: int,
    target_hwnd: int,
    wnd_enum_proc_factory=None,
) -> dict | None:
  """Checks for a visible modal `#32770` dialog owned by `target_pid` blocking Alt+F8."""
  from ctypes import wintypes
  found = None
  enum_factory = wnd_enum_proc_factory
  if enum_factory is None:
    win_cb = getattr(ctypes, "WINFUNCTYPE", None)
    if win_cb is not None:
      enum_factory = win_cb(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    else:
      enum_factory = lambda fn: fn

  def _modal_cb(hw, _):
    nonlocal found
    if found is not None:
      return False
    if int(hw) == int(target_hwnd) or not u32.IsWindowVisible(hw):
      return True
    pid_v = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hw, ctypes.byref(pid_v))
    if int(pid_v.value) != int(target_pid):
      return True
    cls_buf = ctypes.create_unicode_buffer(64)
    u32.GetClassNameW(hw, cls_buf, 64)
    if cls_buf.value.strip() != "#32770":
      return True
    title = _read_win32_window_text(u32, hw)
    if title.lower() == "journal manager":
      return True
    found = {"hwnd": int(hw), "title": title or "(untitled modal dialog)"}
    return False

  u32.EnumWindows(enum_factory(_modal_cb), 0)
  return found


def _list_blocking_nx_dialog_titles(
    u32=None,
    target_pid: int = 0,
    target_hwnd: int = 0,
    wnd_enum_proc_factory=None,
) -> list[str]:
  """Returns visible blocking `#32770` dialog titles owned by `target_pid` (or all `ugraf.exe` PIDs)."""
  if not _is_windows_runtime():
    return []
  titles: list[str] = []
  try:
    from ctypes import wintypes

    if u32 is None:
      u32 = ctypes.windll.user32
    enum_factory = wnd_enum_proc_factory
    if enum_factory is None:
      win_cb = getattr(ctypes, "WINFUNCTYPE", None)
      if win_cb is not None:
        enum_factory = win_cb(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
      else:
        enum_factory = lambda fn: fn
    allowed_pids = (
        {int(target_pid)}
        if int(target_pid or 0) > 0
        else set(_fast_list_ugraf_pids_win32())
    )
    if not allowed_pids:
      return []

    def _dlg_cb(hw, _):
      if int(hw) == int(target_hwnd) or not u32.IsWindowVisible(hw):
        return True
      pid_v = wintypes.DWORD()
      u32.GetWindowThreadProcessId(hw, ctypes.byref(pid_v))
      if int(pid_v.value) not in allowed_pids:
        return True
      cls_buf = ctypes.create_unicode_buffer(64)
      u32.GetClassNameW(hw, cls_buf, 64)
      if cls_buf.value.strip() != "#32770":
        return True
      title = _read_win32_window_text(u32, hw)
      if title.lower() == "journal manager":
        return True
      label = title or "(untitled modal dialog)"
      if label not in titles:
        titles.append(label)
      return True

    u32.EnumWindows(enum_factory(_dlg_cb), 0)
  except Exception:
    pass
  return titles


def _list_blocking_nx_dialogs(
    u32=None,
    target_pid: int = 0,
    target_hwnd: int = 0,
    wnd_enum_proc_factory=None,
    *,
    target_pids: list[int] | set[int] | tuple[int, ...] | None = None,
) -> list[dict]:
  """Returns visible blocking `#32770` dialogs (`title`, `text`, `hwnd`) owned by NX."""
  if not _is_windows_runtime():
    return []
  dialogs: list[dict] = []
  seen: set[tuple[str, str]] = set()
  try:
    from ctypes import wintypes

    if u32 is None:
      u32 = ctypes.windll.user32
    enum_factory = wnd_enum_proc_factory
    if enum_factory is None:
      win_cb = getattr(ctypes, "WINFUNCTYPE", None)
      if win_cb is not None:
        enum_factory = win_cb(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
      else:
        enum_factory = lambda fn: fn
    if target_pids:
      allowed_pids = {int(p) for p in target_pids if int(p or 0) > 0}
    elif int(target_pid or 0) > 0:
      allowed_pids = {int(target_pid)}
    else:
      allowed_pids = set(_fast_list_ugraf_pids_win32())
    if not allowed_pids:
      return []

    def _dlg_cb(hw, _):
      if int(hw) == int(target_hwnd) or not u32.IsWindowVisible(hw):
        return True
      pid_v = wintypes.DWORD()
      u32.GetWindowThreadProcessId(hw, ctypes.byref(pid_v))
      if int(pid_v.value) not in allowed_pids:
        return True
      cls_buf = ctypes.create_unicode_buffer(64)
      u32.GetClassNameW(hw, cls_buf, 64)
      if cls_buf.value.strip() != "#32770":
        return True
      title = _read_win32_window_text(u32, hw)
      if title.lower() == "journal manager":
        return True
      body_parts: list[str] = []
      if hasattr(u32, "EnumChildWindows"):
        dlg_probe_budget = [_MAX_NX_MODAL_CHILD_TEXT_PROBES]
        dlg_timed_out: list[bool] = []

        def _child_cb(ch_hw, _lp):
          c_cls = ctypes.create_unicode_buffer(64)
          u32.GetClassNameW(ch_hw, c_cls, 64)
          if c_cls.value.strip().lower() == "button":
            return True
          raw_txt = _read_win32_window_text(
              u32,
              ch_hw,
              class_name=c_cls.value,
              fallback_on_empty_caption=True,
              probe_budget=dlg_probe_budget,
              timed_out_out=dlg_timed_out,
          )
          if raw_txt:
            c_txt = " ".join(raw_txt.split())
            if c_txt and c_txt != title and c_txt not in body_parts:
              body_parts.append(c_txt)
          return True

        try:
          u32.EnumChildWindows(int(hw), enum_factory(_child_cb), 0)
        except Exception:
          pass
      label = title or "(untitled modal dialog)"
      body_text = " ".join(body_parts)[:240]
      key = (label, body_text)
      if key not in seen:
        seen.add(key)
        dialogs.append({"hwnd": int(hw), "title": label, "text": body_text})
      return True

    u32.EnumWindows(enum_factory(_dlg_cb), 0)
  except Exception:
    pass
  return dialogs


def _format_blocking_nx_dialogs_summary(
    dialogs: list | None = None,
    titles: list[str] | None = None,
) -> str:
  """Formats observed blocking NX dialogs for progress/timeout error messages."""
  parts: list[str] = []
  seen_titles: set[str] = set()
  for dlg in dialogs or ():
    if not isinstance(dlg, dict):
      continue
    t = str(dlg.get("title") or "").strip()
    txt = str(dlg.get("text") or "").strip()
    if not t and not txt:
      continue
    if t:
      seen_titles.add(t)
    if t and txt:
      parts.append(f"{t!r}: {txt!r}")
    elif t:
      parts.append(repr(t))
    else:
      parts.append(repr(txt))
  for raw_t in titles or ():
    t = str(raw_t or "").strip()
    if t and t not in seen_titles:
      seen_titles.add(t)
      parts.append(repr(t))
  return "; ".join(parts)


def _sanitize_json_value(val, _depth: int = 0):
  """Recursively converts values to RFC-8259 JSON-safe primitives (`NaN`/`Inf` -> `None`)."""
  if _depth > 64:
    return str(val)
  if val is None or isinstance(val, (bool, int)):
    return val
  if isinstance(val, float):
    return val if math.isfinite(val) else None
  if isinstance(val, str):
    try:
      val.encode("utf-8")
      return val
    except UnicodeEncodeError:
      return val.encode("utf-8", errors="replace").decode("utf-8")
  if isinstance(val, bytes):
    return val.decode("utf-8", errors="replace")
  if isinstance(val, dict):
    return {
        str(k): _sanitize_json_value(v, _depth + 1)
        for k, v in val.items()
    }
  if isinstance(val, (list, tuple, set)):
    return [_sanitize_json_value(v, _depth + 1) for v in val]
  try:
    return str(val)
  except Exception:
    return "<unserializable>"


def _safe_json_dumps(payload) -> str:
  """Serializes `payload` as strict RFC-8259 JSON (`allow_nan=False`)."""
  return json.dumps(_sanitize_json_value(payload), allow_nan=False)


def _is_live_teamcenter_session_active(
    nx_wins: list | None = None,
    active_part_path: str = "",
) -> bool:
  """Detects whether a live Teamcenter/managed `ugraf.exe` session is active."""
  wins = nx_wins if nx_wins is not None else _fast_find_nx_windows()
  ugraf_pids = set(_fast_list_ugraf_pids_win32())
  for w in wins or ():
    if isinstance(w, dict) and w.get("pid"):
      ugraf_pids.add(int(w["pid"]))
  if not wins and not ugraf_pids:
    return False
  if _is_teamcenter_part_ref(active_part_path):
    return True
  for w in wins or ():
    t_low = str((w or {}).get("title") or "").lower()
    if any(tok in t_low for tok in ("teamcenter", "managed", "@db/", "%ugmgr")):
      return True
  if any(os.environ.get(k, "").strip() for k in _NX_TC_ENV_VARS):
    return True
  try:
    for p in _list_nx_processes() or ():
      if isinstance(p, dict) and str(p.get("ProcessName") or "").lower() in (
          "ugraf",
          "ugraf.exe",
      ):
        if _cmdline_indicates_teamcenter(str(p.get("CommandLine") or "")):
          return True
  except Exception:
    pass
  return False


def _probe_nx_win32_window_responsive(
    hwnd: int, timeout_ms: int = 250
) -> bool | None:
  """Non-invasively checks if an NX ugraf.exe window responds to WM_NULL."""
  if not _is_windows_runtime() or not isinstance(hwnd, int) or hwnd <= 0:
    return None
  try:
    from ctypes import wintypes

    windll = getattr(ctypes, "windll", None)
    u32 = getattr(windll, "user32", None) if windll is not None else None
    if u32 is None:
      return None
    if hasattr(u32, "IsHungAppWindow"):
      try:
        if u32.IsHungAppWindow(wintypes.HWND(hwnd)):
          return False
      except Exception:
        pass
    if not hasattr(u32, "SendMessageTimeoutW"):
      return None
    res = ctypes.c_size_t(0)
    ok = u32.SendMessageTimeoutW(
        wintypes.HWND(hwnd),
        0x0000,
        0,
        0,
        0x0002,
        max(50, int(timeout_ms)),
        ctypes.byref(res),
    )
    return bool(ok)
  except Exception:
    return None


_NX_VIEWPORT_BUSY_REASONS = frozenset({
    "nx_ui_thread_busy",
    "nx_busy_progress_dialog",
    "nx_modal_dialog_blocking_alt_f8",
    "journal_manager_run_disabled",
})


def _maybe_build_nx_viewport_busy_response(
    live_info: Any,
    *,
    nx_wins: list,
    cur_active_part: str = "",
) -> dict[str, Any] | None:
  """Returns a structured `session_busy` / setup response when live NX is busy."""
  if not nx_wins or not isinstance(live_info, dict) or live_info.get("ok"):
    return None
  reason = str(live_info.get("reason") or "").strip()
  if reason in (
      "foreground_focus_blocked_or_uipi",
      "desktop_session_disconnected_or_locked",
      "bridge_on_isolated_desktop",
  ):
    return None
  titles = list(live_info.get("blocking_window_titles") or [])
  single_title = str(live_info.get("blocking_dialog_title") or "").strip()
  if single_title and single_title not in titles:
    titles.append(single_title)
  if reason not in _NX_VIEWPORT_BUSY_REASONS and not titles:
    return None
  is_tc = _is_live_teamcenter_session_active(
      nx_wins=nx_wins, active_part_path=cur_active_part
  )
  return _build_live_ugraf_busy_or_modal_blocked_error(
      live_info,
      blocking_titles=titles,
      is_teamcenter=is_tc,
      attach_live_requested=False,
  )


def _build_live_ugraf_busy_or_modal_blocked_error(
    live_res: dict | None,
    *,
    blocking_titles: list[str] | None = None,
    is_teamcenter: bool = False,
    attach_live_requested: bool = False,
) -> dict:
  """Builds a structured busy or error payload refusing silent headless fallback."""
  lr = live_res if isinstance(live_res, dict) else {}
  titles: list[str] = []
  for raw_t in blocking_titles or ():
    clean_t = str(raw_t or "").strip()
    if clean_t and clean_t not in titles:
      titles.append(clean_t)
  for cand_list_key in ("blocking_window_titles",):
    raw_list = lr.get(cand_list_key)
    if isinstance(raw_list, (list, tuple)):
      for item in raw_list:
        clean_t = str(item or "").strip()
        if clean_t and clean_t not in titles:
          titles.append(clean_t)
  single_t = str(lr.get("blocking_dialog_title") or "").strip()
  if single_t and single_t not in titles:
    titles.append(single_t)
  live_reason = str(lr.get("reason") or "live_execution_failed").strip()
  raw_live_err = str(lr.get("error") or "").strip()
  is_progress = bool(lr.get("transient_progress_dialog")) or (
      live_reason == "nx_busy_progress_dialog"
  ) or (
      bool(titles) and all(_is_transient_nx_progress_dialog(t) for t in titles)
  )
  is_ui_thread_busy = live_reason == "nx_ui_thread_busy"
  is_focus_blocked = live_reason == "foreground_focus_blocked_or_uipi"
  is_jm_run_disabled = live_reason == "journal_manager_run_disabled"
  is_desktop_setup_issue = live_reason in (
      "desktop_session_disconnected_or_locked",
      "bridge_on_isolated_desktop",
  )
  is_non_error_busy = bool(
      (
          is_progress
          or is_ui_thread_busy
          or is_focus_blocked
          or is_jm_run_disabled
          or live_reason == "nx_modal_dialog_blocking_alt_f8"
          or bool(titles)
      )
      and not is_desktop_setup_issue
  )
  titles_desc = (
      f" (progress dialog(s): {', '.join(repr(t) for t in titles)})"
      if (titles and is_progress)
      else (
          f" (blocking dialog(s): {', '.join(repr(t) for t in titles)})"
          if titles
          else ""
      )
  )
  ctx_label = (
      "Teamcenter-managed live NX session"
      if is_teamcenter
      else "attach_live Siemens NX session"
  )
  if live_reason == "desktop_session_disconnected_or_locked":
    rem_list = [
        (
            "Unlock or reconnect the Windows Chrome Remote Desktop (CRD) / RDP"
            " session hosting Siemens NX (ugraf.exe) so there is an active"
            " interactive input desktop, then retry."
        ),
        (
            "If working on a local non-Teamcenter .prt file on disk, pass"
            " windows_part_path and headless=True (prefer_live_ugraf=False) to"
            " run headlessly without requiring an unlocked desktop."
        ),
    ]
  elif live_reason == "bridge_on_isolated_desktop":
    rem_list = [
        (
            "Restart the GemCAD Windows bridge / gemcad-connect from the"
            " interactive Windows desktop session (not a headless SSH or"
            " service session) so it shares the desktop with ugraf.exe."
        ),
        (
            "If working on a local non-Teamcenter .prt file on disk, pass"
            " windows_part_path and headless=True (prefer_live_ugraf=False) to"
            " run headlessly."
        ),
    ]
  elif is_focus_blocked:
    rem_list = [
        (
            "Another Windows application briefly held foreground focus while"
            " dispatching to Siemens NX (ugraf.exe); wait 2-3 seconds and"
            " retry (or click the Siemens NX window if focus remains locked)."
        ),
        (
            "If working on a local non-Teamcenter .prt file on disk, pass"
            " windows_part_path and headless=True to run headlessly."
        ),
    ]
  elif is_jm_run_disabled:
    rem_list = [
        (
            "Siemens NX Journal Manager 'Run' button was disabled (typically"
            " because an interactive NX command/task environment or background"
            " Teamcenter update is active); wait 3-5 seconds or finish/cancel"
            " any active NX command and retry."
        ),
        (
            "If 'Run' remains disabled after retrying, confirm Journal Language"
            " is set to Python in Siemens NX Preferences -> User Interface ->"
            " Tools -> Journal."
        ),
    ]
  elif is_progress:
    rem_list = [
        (
            "Siemens NX is still executing a transient background operation"
            " (such as Teamcenter loading or assembly regeneration); wait a few"
            " seconds for the progress bar to finish and retry rather than"
            " trying to click OK on it."
        ),
        (
            "If the progress bar stays frozen for >60s, check Teamcenter /"
            " network connectivity in ugraf.exe."
        ),
    ]
  else:
    rem_list = [
        (
            "Wait for any active Teamcenter/Teamcenter download, assembly load, or"
            " NX progress dialog in ugraf.exe to finish, then retry."
        ),
        (
            "Acknowledge or close any blocking modal dialog in Siemens NX"
            " (ugraf.exe) and retry."
        ),
        (
            "If working on a local non-Teamcenter .prt file on disk, pass"
            " windows_part_path and headless=True to run headlessly."
        ),
    ]
  out_payload = {
      "status": "session_busy" if is_non_error_busy else "error",
      "ok": True if is_non_error_busy else False,
      "error_code": "live_ugraf_busy_or_modal_blocked",
      "reason": "live_ugraf_busy_or_modal_blocked",
      "live_failure_reason": live_reason,
      "transient_progress_dialog": is_progress,
      "blocking_window_titles": titles,
      "teamcenter_managed": bool(is_teamcenter),
      "attach_live_requested": bool(attach_live_requested),
      "exit_code": int(lr.get("exit_code") or (0 if is_non_error_busy else 1)),
      "execution_engine": "nx_in_process_live_ugraf",
      "live_in_process": False,
      "error": (
          "Live Siemens NX (ugraf.exe) is busy or modal-blocked during "
          f"{ctx_label}{titles_desc} [{live_reason}]"
          + (f": {raw_live_err}" if raw_live_err else ".")
          + " Refusing to silently fall back to an empty headless worker "
          "(which has no Teamcenter session and work_part=None)."
      ),
      "remediation": rem_list,
  }
  if is_desktop_setup_issue:
    out_payload["needs_setup"] = True
    if live_reason == "desktop_session_disconnected_or_locked":
      out_payload["needs_desktop_unlock"] = True
    else:
      out_payload["needs_bridge_restart"] = True
  if is_non_error_busy:
    out_payload["busy"] = True
    out_payload["retryable"] = True
    if is_progress:
      out_payload["busy_reason"] = "transient_progress_dialog"
      out_payload["recommended_poll_after_s"] = 5
    elif is_ui_thread_busy:
      out_payload["busy_reason"] = "ui_thread_busy"
      out_payload["recommended_poll_after_s"] = 10
    elif is_focus_blocked:
      out_payload["busy_reason"] = "foreground_focus_blocked"
      out_payload["recommended_poll_after_s"] = 3
    elif is_jm_run_disabled:
      out_payload["busy_reason"] = "nx_journal_manager_run_disabled"
      out_payload["recommended_poll_after_s"] = 5
    else:
      out_payload["busy_reason"] = "modal_dialog_open"
      out_payload["recommended_poll_after_s"] = None
    out_payload["wait_for_user"] = not (
        is_progress
        or is_ui_thread_busy
        or is_focus_blocked
        or is_jm_run_disabled
    )
    if attach_live_requested:
      out_payload["attached_in_process"] = False
  return out_payload


def _get_nx_desktop_session_info() -> dict:
  """Reports Win32 desktop name and Terminal Services session isolation."""
  if not _is_windows_runtime():
    return {
        "desktop_name": "",
        "desktop_isolated": False,
        "worker_session_id": None,
        "active_desktop_session_id": None,
        "in_active_desktop_session": True,
        "isolation_reason": "",
    }
  desktop_name = ""
  own_sid_int = None
  active_sids: list[int] = []
  try:
    from ctypes import wintypes

    windll = getattr(ctypes, "windll", None)
    u32 = getattr(windll, "user32", None) if windll is not None else None
    k32 = getattr(windll, "kernel32", None) if windll is not None else None
    if (
        u32 is not None
        and k32 is not None
        and hasattr(u32, "GetThreadDesktop")
        and hasattr(u32, "GetUserObjectInformationW")
        and hasattr(k32, "GetCurrentThreadId")
    ):
      try:
        h_desk = int(u32.GetThreadDesktop(k32.GetCurrentThreadId()) or 0)
        if h_desk:
          buf = ctypes.create_unicode_buffer(256)
          needed = wintypes.DWORD(0)
          # UOI_NAME = 2
          ok_uoi = u32.GetUserObjectInformationW(
              h_desk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)
          )
          if ok_uoi:
            desktop_name = str(buf.value or "").strip()
      except Exception:
        desktop_name = ""
    if k32 is not None and hasattr(k32, "ProcessIdToSessionId"):
      try:
        own_sid = wintypes.DWORD(0)
        if k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(own_sid)):
          own_sid_int = int(own_sid.value)
      except Exception:
        own_sid_int = None
    wts = getattr(windll, "wtsapi32", None) if windll is not None else None
    if (
        wts is not None
        and hasattr(wts, "WTSEnumerateSessionsW")
        and hasattr(wts, "WTSFreeMemory")
    ):
      try:
        class _WTS_SESSION_INFOW(ctypes.Structure):
          _fields_ = [
              ("SessionId", wintypes.DWORD),
              ("pWinStationName", wintypes.LPWSTR),
              ("State", ctypes.c_int),
          ]

        p_info = ctypes.POINTER(_WTS_SESSION_INFOW)()
        cnt = wintypes.DWORD(0)
        if wts.WTSEnumerateSessionsW(
            0, 0, 1, ctypes.byref(p_info), ctypes.byref(cnt)
        ):
          try:
            for idx in range(int(cnt.value)):
              entry = p_info[idx]
              if int(entry.State) == 0:  # WTSActive
                active_sids.append(int(entry.SessionId))
          finally:
            wts.WTSFreeMemory(p_info)
      except Exception:
        active_sids = []
  except Exception:
    pass

  active_sid_int = active_sids[0] if active_sids else own_sid_int
  desk_low = desktop_name.lower()
  is_non_default_desktop = bool(desk_low and desk_low != "default")
  is_session_zero = own_sid_int == 0
  is_inactive_session = bool(
      own_sid_int is not None and active_sids and own_sid_int not in active_sids
  )
  desktop_isolated = (
      is_non_default_desktop or is_session_zero or is_inactive_session
  )
  if is_non_default_desktop:
    isolation_reason = (
        "exebox_isolated_desktop"
        if desk_low.startswith("exebox")
        else "non_default_win32_desktop"
    )
  elif is_session_zero:
    isolation_reason = "windows_session_0"
  elif is_inactive_session:
    isolation_reason = "inactive_windows_session"
  else:
    isolation_reason = ""
  return {
      "desktop_name": desktop_name,
      "desktop_isolated": desktop_isolated,
      "worker_session_id": own_sid_int,
      "active_desktop_session_id": active_sid_int,
      "in_active_desktop_session": not desktop_isolated,
      "isolation_reason": isolation_reason,
  }


def _configure_nx_win32_focus_apis(u32: Any, k32: Any) -> None:
  """Configures 64-bit Win32 `argtypes`/`restype` for focus & input APIs."""
  from ctypes import wintypes  # pylint: disable=g-import-not-at-top

  if hasattr(k32, "GetCurrentThreadId"):
    k32.GetCurrentThreadId.argtypes = []
    k32.GetCurrentThreadId.restype = wintypes.DWORD
  if hasattr(u32, "GetForegroundWindow"):
    u32.GetForegroundWindow.argtypes = []
    u32.GetForegroundWindow.restype = wintypes.HWND
  if hasattr(u32, "GetWindowThreadProcessId"):
    u32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    u32.GetWindowThreadProcessId.restype = wintypes.DWORD
  if hasattr(u32, "AttachThreadInput"):
    u32.AttachThreadInput.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.BOOL,
    ]
    u32.AttachThreadInput.restype = wintypes.BOOL
  for fn_name in (
      "SetForegroundWindow",
      "BringWindowToTop",
      "IsIconic",
      "IsWindow",
      "IsWindowVisible",
      "IsWindowEnabled",
  ):
    fn = getattr(u32, fn_name, None)
    if fn is not None:
      fn.argtypes = [wintypes.HWND]
      fn.restype = wintypes.BOOL
  if hasattr(u32, "SetFocus"):
    u32.SetFocus.argtypes = [wintypes.HWND]
    u32.SetFocus.restype = wintypes.HWND
  if hasattr(u32, "ShowWindow"):
    u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.ShowWindow.restype = wintypes.BOOL
  if hasattr(u32, "SwitchToThisWindow"):
    u32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    u32.SwitchToThisWindow.restype = None
  if hasattr(u32, "OpenInputDesktop"):
    u32.OpenInputDesktop.argtypes = [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    u32.OpenInputDesktop.restype = wintypes.HANDLE
  if hasattr(u32, "CloseDesktop"):
    u32.CloseDesktop.argtypes = [wintypes.HANDLE]
    u32.CloseDesktop.restype = wintypes.BOOL


def _send_vk_menu_unlock(
    u32: Any,
    *,
    send_input_fn: Any = None,
    input_cls: Any = None,
) -> None:
  """Sends a paired ALT down+up tap so Windows releases foreground focus lock."""
  if callable(send_input_fn) and input_cls is not None:
    arr = (input_cls * 2)()
    arr[0].type = 1
    arr[0].u.ki.wVk = 0x12  # VK_MENU
    arr[0].u.ki.dwFlags = 0
    arr[1].type = 1
    arr[1].u.ki.wVk = 0x12
    arr[1].u.ki.dwFlags = 2  # KEYEVENTF_KEYUP
    sent = int(send_input_fn(2, arr, ctypes.sizeof(input_cls)) or 0)
    if sent > 0:
      return
  keybd_ev = getattr(u32, "keybd_event", None)
  if callable(keybd_ev):
    keybd_ev(0x12, 0, 0, 0)
    keybd_ev(0x12, 0, 2, 0)


def _try_focus_with_thread_attach(
    u32: Any, k32: Any, target_hwnd: int, *, restore_iconic: bool = True
) -> None:
  """Attempts `SetForegroundWindow(target_hwnd)` with `try/finally` thread attach."""
  cur_fg = int(u32.GetForegroundWindow() or 0)
  fg_tid = int(u32.GetWindowThreadProcessId(cur_fg, None) or 0) if cur_fg else 0
  cur_tid = int(k32.GetCurrentThreadId() or 0)
  t_tid = int(u32.GetWindowThreadProcessId(target_hwnd, None) or 0)
  attached_fg = False
  attached_tgt = False
  try:
    if fg_tid and fg_tid != cur_tid:
      attached_fg = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
    if t_tid and t_tid != cur_tid and t_tid != fg_tid:
      attached_tgt = bool(u32.AttachThreadInput(cur_tid, t_tid, True))
    if restore_iconic and u32.IsIconic(target_hwnd):
      u32.ShowWindow(target_hwnd, 9)
    u32.SetForegroundWindow(target_hwnd)
    u32.BringWindowToTop(target_hwnd)
    u32.SetFocus(target_hwnd)
  finally:
    if attached_tgt:
      with contextlib.suppress(Exception):
        u32.AttachThreadInput(cur_tid, t_tid, False)
    if attached_fg:
      with contextlib.suppress(Exception):
        u32.AttachThreadInput(cur_tid, fg_tid, False)


def _acquire_nx_foreground_focus(
    u32: Any,
    k32: Any,
    target_hwnd: int,
    *,
    attempt: int = 0,
    send_input_fn: Any = None,
    input_cls: Any = None,
    sleep_fn: Any = time.sleep,
) -> tuple[bool, int]:
  """Brings `target_hwnd` to foreground, bypassing non-UIPI foreground locks."""
  if int(u32.GetForegroundWindow() or 0) == target_hwnd and not u32.IsIconic(
      target_hwnd
  ):
    return (True, target_hwnd)
  if attempt == 1:
    # Strategy 1: pair a benign VK_MENU tap with SetForegroundWindow to clear
    # Windows ForegroundLockTimeout when another non-elevated app holds focus.
    _send_vk_menu_unlock(u32, send_input_fn=send_input_fn, input_cls=input_cls)
    sleep_fn(0.02)
  elif attempt >= 2:
    # Strategy 2: SwitchToThisWindow(fAltTab=True) activates & restores across
    # foreground locks when SetForegroundWindow alone was denied.
    switch_fn = getattr(u32, "SwitchToThisWindow", None)
    if callable(switch_fn):
      with contextlib.suppress(Exception):
        switch_fn(target_hwnd, True)
      sleep_fn(0.03)
  _try_focus_with_thread_attach(u32, k32, target_hwnd, restore_iconic=True)
  sleep_fn(0.05)
  last_fg = int(u32.GetForegroundWindow() or 0)
  return (last_fg == target_hwnd, last_fg)


def _execute_in_live_ugraf(
    journal_code: str,
    work_dir: str,
    *,
    undo_label: str = "GemCAD: Live UI Action",
    fit_view: bool = False,
    orient_view: str = "",
    undo_last: bool = False,
    timeout_s: float | None = None,
    capture_views: list[dict] | None = None,
    image_background: str = "original",
    restore_ui_state: bool = False,
    section_plane: str = "",
    section_offset_mm: float = 0.0,
    allow_sandbox_cgm_yes: bool = False,
    hide_wcs: bool = False,
    preferred_pid: int = 0,
    target_pid: int = 0,
    publish_liveness: bool = True,
) -> dict:
  """Executes Python NXOpen code inside live `ugraf.exe` via Journal Manager (`Alt+F8`)."""
  t_wall0 = time.monotonic()
  if not _is_windows_runtime():
    return {
        "status": "error",
        "ok": False,
        "reason": "non_windows_host",
        "error": "live ugraf execution requires Windows host",
    }
  desk_info = _get_nx_desktop_session_info()
  if desk_info.get("desktop_isolated"):
    desk_name = str(desk_info.get("desktop_name") or "")
    iso_reason = str(desk_info.get("isolation_reason") or "isolated_desktop")
    return {
        "status": "error",
        "ok": False,
        "reason": "bridge_on_isolated_desktop",
        "desktop_isolated": True,
        "in_active_desktop_session": False,
        "desktop_name": desk_name,
        "isolation_reason": iso_reason,
        "worker_session_id": desk_info.get("worker_session_id"),
        "active_desktop_session_id": desk_info.get("active_desktop_session_id"),
        "error": (
            "NX bridge daemon is running on an isolated Windows desktop "
            f"({desk_name or iso_reason}) separate from the interactive user "
            "desktop (WinSta0\\Default), so it cannot dispatch Alt+F8 into a "
            "live ugraf.exe window. Run `gemcad-connect` (remote Linux "
            "Cloudtop) or `gemcad-start.cmd` (local Windows) from a normal "
            "Windows PowerShell or Command Prompt window outside Antigravity. "
            "Headless file-based NX (`headless=True`) still works; this is "
            "Win32 desktop isolation, not a endpoint_policy binary-control restriction."
        ),
        "remediation": (
            "Run `gemcad-connect` (or `gemcad-start.cmd` on local Windows) "
            "from a normal Windows PowerShell or Command Prompt window. Do "
            "not file a endpoint_policy exception (docs.local) for "
            "desktop isolation. For file-based parts on disk, pass "
            "`headless=True`."
        ),
    }
  def _dismiss_dialogs_now():
    if allow_sandbox_cgm_yes:
      return _dismiss_nx_blocking_dialogs(allow_sandbox_cgm_yes=True)
    return _dismiss_nx_blocking_dialogs()

  _dismiss_dialogs_now()
  with _STATE_LOCK:
    cur_p = str(_STATE.get("active_part_path") or "")
    state_bound_pid = int(_STATE.get("bound_ugraf_pid") or 0)
  bind_state = _read_live_bind_state()
  bound_pid = int(bind_state.get("ugraf_pid") or 0)
  prior_live_pid = int(preferred_pid or 0) or state_bound_pid or bound_pid
  nx_wins = _fast_find_nx_windows()
  prior_was_alive = bool(
      prior_live_pid > 0
      and any(int(w.get("pid") or 0) == prior_live_pid for w in nx_wins)
  )
  target_win = _select_target_nx_window(
      nx_wins,
      cur_p,
      preferred_pid=prior_live_pid,
      target_pid=int(target_pid or 0),
  )
  if not target_win:
    return {
        "status": "error",
        "ok": False,
        "reason": "no_live_ugraf_window",
        "error": "no live NX ugraf.exe window found",
    }

  target_pid = int(target_win["pid"])
  target_hwnd = int(target_win["hwnd"])
  switched_ugraf_pid = (
      [prior_live_pid, target_pid]
      if (prior_was_alive and target_pid != prior_live_pid)
      else None
  )
  _ensure_nx_live_wrapper_files()

  ts = f"{int(time.time() * 1000)}_{secrets.token_hex(3)}"
  os.makedirs(work_dir, exist_ok=True)
  out_json = os.path.join(work_dir, f"nx_live_out_{ts}.json")

  ascii_code = (
      journal_code.encode("ascii", errors="ignore").decode("ascii")
      if journal_code.strip()
      else ""
  )

  cur_cfg = {
      "inline_code": ascii_code,
      "script_path": "",
      "out_json": out_json,
      "error_json": _NX_LIVE_ERR_JSON,
      "work_dir": work_dir,
      "active_part_path": cur_p,
      "undo_label": undo_label or "GemCAD: Live UI Action",
      "fit_view": bool(fit_view),
      "orient_view": orient_view,
      "undo_last": bool(undo_last),
      "protect_user_session": True,
      "capture_views": list(capture_views) if capture_views else [],
      "image_background": str(image_background or "original").strip().lower(),
      "restore_ui_state": bool(restore_ui_state or bool(section_plane) or bool(hide_wcs)),
      "section_plane": str(section_plane or "").strip().upper(),
      "section_offset_mm": float(section_offset_mm or 0.0),
      "hide_wcs": bool(hide_wcs),
  }

  _dismiss_dialogs_now()
  payload_py = os.path.join(_NX_LIVE_BRIDGE_DIR, f"payload_{ts}.py")
  if ascii_code:
    pathlib.Path(payload_py).write_text(ascii_code, encoding="ascii")
  jm_cfg = dict(cur_cfg)
  jm_cfg["script_path"] = payload_py if ascii_code else ""
  jm_cfg["error_json"] = _NX_LIVE_ERR_JSON
  for p_clr in (out_json, _NX_LIVE_ERR_JSON):
    if os.path.isfile(p_clr):
      try:
        os.remove(p_clr)
      except OSError:
        pass
  pathlib.Path(_NX_LIVE_CURRENT_JSON).write_text(json.dumps(jm_cfg), encoding="ascii")

  need_bind = (bound_pid != target_pid)

  try:
    from ctypes import wintypes

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _configure_nx_win32_focus_apis(u32, k32)
    _win_cb = getattr(ctypes, "WINFUNCTYPE", None)
    WNDENUMPROC = (
        _win_cb(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        if _win_cb is not None
        else (lambda fn: fn)
    )

    def _find_jm():
      jm = None

      def _cb(hw, _):
        nonlocal jm
        if jm is not None or not u32.IsWindowVisible(hw):
          return True
        pid_v = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hw, ctypes.byref(pid_v))
        if int(pid_v.value) == target_pid and int(hw) != target_hwnd:
          if _read_win32_window_text(u32, hw) == "Journal Manager":
            jm = int(hw)
        return True

      u32.EnumWindows(WNDENUMPROC(_cb), 0)
      return jm

    def _children_of(parent_hw):
      out = []

      def _ch_cb(ch, _):
        c_cls = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(ch, c_cls, 64)
        t_v = _read_win32_window_text(u32, ch, class_name=c_cls.value)
        out.append({"hwnd": int(ch), "class": c_cls.value.lower(), "text": t_v})
        return True

      u32.EnumChildWindows(int(parent_hw), WNDENUMPROC(_ch_cb), 0)
      return out

    _dismiss_dialogs_now()
    prev_fg = int(u32.GetForegroundWindow() or 0)
    jm_hwnd = _find_jm()
    if jm_hwnd is None:
      blocking_dlg = _find_blocking_nx_modal_dialog(
          u32, target_pid, target_hwnd, WNDENUMPROC
      )
      if blocking_dlg is not None:
        dlg_title = str(blocking_dlg.get("title") or "(untitled modal dialog)")
        if _is_transient_nx_progress_dialog(dlg_title):
          settle_s = _resolve_nx_progress_settle_wait_s()
          max_polls = int(settle_s / 0.25) if settle_s > 0.0 else 0
          for _ in range(max_polls):
            time.sleep(0.25)
            blocking_dlg = _find_blocking_nx_modal_dialog(
                u32, target_pid, target_hwnd, WNDENUMPROC
            )
            if blocking_dlg is None:
              break
            dlg_title = str(
                blocking_dlg.get("title") or "(untitled modal dialog)"
            )
            if not _is_transient_nx_progress_dialog(dlg_title):
              break
      if blocking_dlg is not None:
        dlg_title = str(blocking_dlg.get("title") or "(untitled modal dialog)")
        all_blocking = _list_blocking_nx_dialog_titles(
            u32, target_pid, target_hwnd, WNDENUMPROC
        )
        if dlg_title not in all_blocking:
          all_blocking.insert(0, dlg_title)
        if _is_transient_nx_progress_dialog(dlg_title):
          return {
              "status": "error",
              "ok": False,
              "reason": "nx_busy_progress_dialog",
              "transient_progress_dialog": True,
              "blocking_dialog_title": dlg_title,
              "blocking_window_titles": all_blocking,
              "blocking_dialog_hwnd": int(blocking_dlg.get("hwnd") or 0),
              "error": (
                  f"Siemens NX is still busy with a transient progress dialog"
                  f" ({dlg_title!r}); wait for the operation to finish and"
                  " retry (do not try to click OK on a progress bar)."
              ),
          }
        return {
            "status": "error",
            "ok": False,
            "reason": "nx_modal_dialog_blocking_alt_f8",
            "blocking_dialog_title": dlg_title,
            "blocking_window_titles": all_blocking,
            "blocking_dialog_hwnd": int(blocking_dlg.get("hwnd") or 0),
            "error": (
                f"A visible Siemens NX modal dialog ({dlg_title!r}) is "
                "blocking Alt+F8 Journal Manager dispatch in ugraf.exe. "
                "Dismiss or complete the dialog in Siemens NX and retry."
            ),
        }

      if _probe_nx_win32_window_responsive(target_hwnd) is False:
        return {
            "status": "error",
            "ok": False,
            "reason": "nx_ui_thread_busy",
            "ui_responsive": False,
            "error": (
                "Siemens NX (ugraf.exe) UI thread did not respond to a 250ms"
                " Win32 WM_NULL ping; skipping Alt+F8 dispatch while ugraf.exe"
                " finishes its current operation."
            ),
        }

      fg = prev_fg
      h_desk = int(u32.OpenInputDesktop(0, False, 0x0001) or 0)
      if h_desk:
        u32.CloseDesktop(h_desk)
      elif not fg:
        return {
            "ok": False,
            "reason": "desktop_session_disconnected_or_locked",
            "error": (
                "The Windows desktop session hosting ugraf.exe is locked or"
                " disconnected (no active input desktop / foreground window),"
                " so live UI journal dispatch cannot run. Unlock/reconnect"
                " Chrome Remote Desktop or re-run with headless=True"
                " (prefer_live_ugraf=False)."
            ),
        }

      class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

      class _INPUT(ctypes.Structure):
        class _U(ctypes.Union):
          _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

      focus_acquired = False
      last_fg = fg
      max_focus_attempts = (
          3  # attach+focus -> VK_MENU unlock -> SwitchToThisWindow
      )
      for _attempt in range(max_focus_attempts):
        got_focus, last_fg = _acquire_nx_foreground_focus(
            u32,
            k32,
            target_hwnd,
            attempt=_attempt,
            send_input_fn=u32.SendInput,
            input_cls=_INPUT,
        )
        if not got_focus:
          if _attempt < max_focus_attempts - 1:
            time.sleep(0.05)
          continue
        focus_acquired = True

        arr = (_INPUT * 4)()
        for idx, (vk_c, fl_c) in enumerate([(0x12, 0), (0x77, 0), (0x77, 2), (0x12, 2)]):
          arr[idx].type = 1
          arr[idx].u.ki.wVk = vk_c
          arr[idx].u.ki.dwFlags = fl_c
        sent = int(u32.SendInput(4, arr, ctypes.sizeof(_INPUT)))
        if sent == 0:
          u32.keybd_event(0x12, 0, 0, 0)  # ALT
          u32.keybd_event(0x77, 0, 0, 0)  # F8
          time.sleep(0.04)
          u32.keybd_event(0x77, 0, 2, 0)
          u32.keybd_event(0x12, 0, 2, 0)
        poll_steps = 30 if _attempt < max_focus_attempts - 1 else 60
        for _ in range(poll_steps):
          time.sleep(0.05)
          jm_hwnd = _find_jm()
          if jm_hwnd is not None:
            break
          _dismiss_dialogs_now()
        if jm_hwnd is not None:
          break
        blocking_after = _find_blocking_nx_modal_dialog(
            u32, target_pid, target_hwnd, WNDENUMPROC
        )
        if blocking_after is not None:
          dlg_title = str(blocking_after.get("title") or "(untitled modal dialog)")
          all_blocking_after = _list_blocking_nx_dialog_titles(
              u32, target_pid, target_hwnd, WNDENUMPROC
          )
          if dlg_title not in all_blocking_after:
            all_blocking_after.insert(0, dlg_title)
          if _is_transient_nx_progress_dialog(dlg_title):
            return {
                "status": "error",
                "ok": False,
                "reason": "nx_busy_progress_dialog",
                "transient_progress_dialog": True,
                "blocking_dialog_title": dlg_title,
                "blocking_window_titles": all_blocking_after,
                "blocking_dialog_hwnd": int(blocking_after.get("hwnd") or 0),
                "error": (
                    f"Siemens NX is still busy with a transient progress"
                    f" dialog ({dlg_title!r}); wait for the operation to"
                    " finish and retry."
                ),
            }
          return {
              "status": "error",
              "ok": False,
              "reason": "nx_modal_dialog_blocking_alt_f8",
              "blocking_dialog_title": dlg_title,
              "blocking_window_titles": all_blocking_after,
              "blocking_dialog_hwnd": int(blocking_after.get("hwnd") or 0),
              "error": (
                  f"A visible Siemens NX modal dialog ({dlg_title!r}) is "
                  "blocking Alt+F8 Journal Manager dispatch in ugraf.exe. "
                  "Dismiss or complete the dialog in Siemens NX and retry."
              ),
          }

      if jm_hwnd is None and not focus_acquired:
        fg_title = _read_win32_window_text(u32, last_fg) if last_fg else ""
        fg_label = (
            f"foreground hwnd={last_fg} ({fg_title!r})"
            if fg_title
            else f"foreground hwnd={last_fg}"
        )
        return {
            "status": "error",
            "ok": False,
            "reason": "foreground_focus_blocked_or_uipi",
            "foreground_hwnd": last_fg,
            "foreground_window_title": fg_title,
            "target_hwnd": target_hwnd,
            "error": (
                f"Could not bring Siemens NX window (hwnd={target_hwnd}) to "
                f"foreground before sending Alt+F8 ({fg_label}); "
                "Windows foreground focus lock or UIPI elevation mismatch may "
                "be blocking input."
            ),
        }

    if jm_hwnd is None:
      return {
          "status": "error",
          "ok": False,
          "reason": "journal_manager_not_opened",
          "blocking_window_titles": _list_blocking_nx_dialog_titles(
              u32, target_pid, target_hwnd, WNDENUMPROC
          ),
          "error": "Journal Manager window did not open in ugraf.exe",
      }

    def _jm_has_wrapper(children):
      selected = [
          c["text"].strip().lower()
          for c in children
          if c["class"] in ("edit", "combobox") and c["text"].strip()
      ]
      return any("gemcad_nx_live_wrapper" in t for t in selected), selected

    def _find_jm_run_hw(children):
      return next(
          (c["hwnd"] for c in children if c["text"].strip().upper() == "RUN"),
          None,
      )

    def _try_direct_jm_bind(children):
      # Fallback for NX Journal Manager #32770 Browse leaving File Name blank:
      # populate the Journal Manager File Name edit/combobox directly.
      targets = [c for c in children if c["class"] == "edit"] + [
          c for c in children if c["class"] == "combobox"
      ]
      ubuf = ctypes.create_unicode_buffer(_NX_LIVE_WRAPPER_PATH)
      for tgt in targets:
        try:
          u32.SendMessageW(tgt["hwnd"], 0x000C, 0, ctypes.byref(ubuf))
          # Notify parent Journal Manager of text change (EN_CHANGE=0x0300, CBN_EDITCHANGE=5)
          notif = 0x0300 if tgt["class"] == "edit" else 5
          ctrl_id = u32.GetDlgCtrlID(tgt["hwnd"])
          u32.SendMessageW(
              jm_hwnd,
              0x0111,  # WM_COMMAND
              (notif << 16) | (ctrl_id & 0xFFFF),
              tgt["hwnd"],
          )
          time.sleep(0.15)
          chk_children = _children_of(jm_hwnd)
          chk_run = _find_jm_run_hw(chk_children)
          if chk_run and u32.IsWindowEnabled(chk_run):
            return True
        except Exception:
          continue
      return False

    jm_children_pre = _children_of(jm_hwnd)
    has_wrapper_pre, selected_texts = _jm_has_wrapper(jm_children_pre)
    run_hw_pre = _find_jm_run_hw(jm_children_pre)
    if need_bind and has_wrapper_pre and run_hw_pre:
      need_bind = False
    if not need_bind:
      # Guard against stale _NX_LIVE_BIND_JSON when the user manually loaded
      # a different journal in Journal Manager during the same ugraf PID.
      if selected_texts and not has_wrapper_pre:
        need_bind = True

    if need_bind:
      jm_children = jm_children_pre
      browse_hw = next(
          (c["hwnd"] for c in jm_children if "browse" in c["text"].lower() or c["text"] == "..."),
          None,
      )
      bound_ok = False
      if browse_hw:
        u32.PostMessageW(browse_hw, 0x00F5, 0, 0)
        dlg_hw = None
        for _ in range(20):
          time.sleep(0.15)

          def _dlg_cb(w_hw, _):
            nonlocal dlg_hw
            if dlg_hw is not None or not u32.IsWindowVisible(w_hw):
              return True
            if int(w_hw) in (target_hwnd, jm_hwnd):
              return True
            pv = wintypes.DWORD()
            u32.GetWindowThreadProcessId(w_hw, ctypes.byref(pv))
            if int(pv.value) == target_pid:
              cb = ctypes.create_unicode_buffer(64)
              u32.GetClassNameW(w_hw, cb, 64)
              if cb.value == "#32770":
                chs = _children_of(w_hw)
                if any(c["class"] == "edit" for c in chs):
                  dlg_hw = int(w_hw)
            return True

          u32.EnumWindows(WNDENUMPROC(_dlg_cb), 0)
          if dlg_hw is not None:
            break
        if dlg_hw is not None:
          d_chs = _children_of(dlg_hw)
          edit_hw = next((c["hwnd"] for c in d_chs if c["class"] == "edit"), None)
          open_hw = next(
              (c["hwnd"] for c in d_chs if c["class"] == "button" and c["text"].upper() in ("OPEN", "&OPEN", "OK", "&OK")),
              None,
          )
          if edit_hw and open_hw:
            ubuf = ctypes.create_unicode_buffer(_NX_LIVE_WRAPPER_PATH)
            u32.SendMessageW(edit_hw, 0x000C, 0, ctypes.byref(ubuf))
            time.sleep(0.1)
            u32.PostMessageW(open_hw, 0x00F5, 0, 0)
            time.sleep(0.35)
            post_chs = _children_of(jm_hwnd)
            post_has_wrap, _ = _jm_has_wrapper(post_chs)
            post_run_hw = _find_jm_run_hw(post_chs)
            if post_has_wrap and post_run_hw:
              bound_ok = True
      if not bound_ok:
        bound_ok = _try_direct_jm_bind(_children_of(jm_hwnd))
      if not bound_ok:
        post_direct_chs = _children_of(jm_hwnd)
        post_direct_has_wrap, _ = _jm_has_wrapper(post_direct_chs)
        if post_direct_has_wrap and _find_jm_run_hw(post_direct_chs):
          bound_ok = True
      if not bound_ok:
        u32.PostMessageW(jm_hwnd, 0x0010, 0, 0)
        return {
            "status": "error",
            "ok": False,
            "reason": "journal_manager_bind_failed",
            "error": (
                "Failed to bind GemCAD live wrapper in NX Journal Manager"
                " (Browse dialog left File Name empty or Run disabled; verify"
                " Journal Language is set to Python in Preferences -> User"
                " Interface -> Tools -> Journal)."
            ),
        }

    jm_children2 = _children_of(jm_hwnd)
    run_hw = _find_jm_run_hw(jm_children2)
    if not run_hw:
      u32.PostMessageW(jm_hwnd, 0x0010, 0, 0)
      return {
          "status": "error",
          "ok": False,
          "reason": "run_button_not_found_in_journal_manager",
          "error": "Run button not found in NX Journal Manager",
      }
    if not u32.IsWindowEnabled(run_hw):
      rebind_attempted = False
      jm_still_open = True
      jm_poll_deadline = time.monotonic() + _JM_RUN_ENABLE_RETRY_BUDGET_S
      for _ in range(_JM_RUN_ENABLE_POLL_STEPS):
        if time.monotonic() >= jm_poll_deadline:
          break
        if not u32.IsWindow(jm_hwnd):
          jm_still_open = False
          break
        time.sleep(_JM_RUN_ENABLE_POLL_INTERVAL_S)
        if not u32.IsWindow(jm_hwnd):
          jm_still_open = False
          break
        jm_children2 = _children_of(jm_hwnd)
        cand_run_hw = _find_jm_run_hw(jm_children2)
        if cand_run_hw:
          run_hw = cand_run_hw
        if run_hw and u32.IsWindowEnabled(run_hw):
          break
        if not rebind_attempted:
          has_wrap_retry, _ = _jm_has_wrapper(jm_children2)
          if not has_wrap_retry:
            rebind_attempted = True
            if _try_direct_jm_bind(jm_children2):
              if not u32.IsWindow(jm_hwnd):
                jm_still_open = False
                break
              jm_children2 = _children_of(jm_hwnd)
              cand_run_hw = _find_jm_run_hw(jm_children2)
              if cand_run_hw:
                run_hw = cand_run_hw
              if run_hw and u32.IsWindowEnabled(run_hw):
                break
      if not jm_still_open or not u32.IsWindowEnabled(run_hw):
        if jm_still_open:
          jm_still_open = bool(u32.IsWindow(jm_hwnd))
        if jm_still_open:
          u32.PostMessageW(jm_hwnd, 0x0010, 0, 0)
        return {
            "status": "error",
            "ok": False,
            "reason": "journal_manager_run_disabled",
            "retryable": True,
            "error": (
                "NX Journal Manager 'Run' button remained disabled after a "
                "1.5s retry (no journal in File Name, "
                "Journal Language is not Python, or NX is busy in an "
                "active command/dialog)."
                if jm_still_open
                else (
                    "NX Journal Manager closed while waiting for the 'Run' "
                    "button to become enabled."
                )
            ),
        }

    pre_existing_dlgs = _list_blocking_nx_dialogs(
        u32, target_pid, target_hwnd, WNDENUMPROC
    )
    pre_existing_hwnds = {
        int(d.get("hwnd") or 0)
        for d in pre_existing_dlgs
        if int(d.get("hwnd") or 0) > 0
    }
    eff_live_modal_s = _resolve_nx_optional_stall_timeout(
        None,
        "GEMCAD_NX_MODAL_STALL_TIMEOUT_S",
        DEFAULT_NX_MODAL_STALL_TIMEOUT_S,
        minimum_s=2.0,
    )
    eff_live_pre_modal_s = _resolve_nx_optional_stall_timeout(
        None,
        "GEMCAD_NX_PRE_EXISTING_MODAL_STALL_S",
        DEFAULT_NX_PRE_EXISTING_MODAL_STALL_S,
        minimum_s=2.0,
    )
    t_run = daemon_http_core.unbiased_working_clock_s()
    u32.PostMessageW(run_hw, 0x00F5, 0, 0)
    eff_live_timeout_s = _resolve_bounded_nx_timeout(timeout_s)
    t_start = t_run
    last_pid_chk = t_start
    ugraf_exited = False
    observed_blocking_dialogs: list[dict] = []
    modal_stall_snap: dict[str, Any] | None = None
    live_tracker = _NxJobLivenessTracker(
        engine="nx_in_process_live_ugraf",
        root_pid=target_pid,
        modal_stall_timeout_s=eff_live_modal_s,
        pre_existing_modal_stall_s=eff_live_pre_modal_s,
        idle_stall_timeout_s=None,
        pre_existing_hwnds=pre_existing_hwnds,
        started_mono=t_start,
        publish_liveness=publish_liveness,
    )
    live_tracker.record_sample(
        _sample_win32_process_tree_activity(target_pid),
        blocking_dialogs=pre_existing_dlgs,
        output_bytes=0,
        now_mono=t_start,
    )
    try:
      while (
          eff_live_timeout_s is None
          or (daemon_http_core.unbiased_working_clock_s() - t_start)
          < eff_live_timeout_s
      ):
        if os.path.isfile(out_json) and os.path.getsize(out_json) > 2:
          break
        if os.path.isfile(_NX_LIVE_ERR_JSON) and os.path.getsize(_NX_LIVE_ERR_JSON) > 2:
          break
        now_m = daemon_http_core.unbiased_working_clock_s()
        if (now_m - last_pid_chk) >= 1.0:
          last_pid_chk = now_m
          h_proc = ctypes.windll.kernel32.OpenProcess(0x1000, False, target_pid)
          if h_proc:
            ec_dw = wintypes.DWORD(0)
            ok_ec = ctypes.windll.kernel32.GetExitCodeProcess(h_proc, ctypes.byref(ec_dw))
            ctypes.windll.kernel32.CloseHandle(h_proc)
            if ok_ec and int(ec_dw.value) != 259:
              ugraf_exited = True
              break
          cur_blk_dlgs = _list_blocking_nx_dialogs(
              u32, target_pid, target_hwnd, WNDENUMPROC
          )
          cur_out_bytes = 0
          for p_chk in (out_json, _NX_LIVE_ERR_JSON):
            if os.path.isfile(p_chk):
              try:
                cur_out_bytes += os.path.getsize(p_chk)
              except OSError:
                pass
          snap = live_tracker.record_sample(
              _sample_win32_process_tree_activity(target_pid),
              blocking_dialogs=cur_blk_dlgs,
              output_bytes=cur_out_bytes,
              now_mono=now_m,
          )
          blk_now = list(snap.get("blocking_dialogs") or [])
          if blk_now:
            observed_blocking_dialogs = blk_now
            if publish_liveness:
              with _STATE_LOCK:
                _STATE["blocking_dialogs"] = blk_now
          if snap.get("stall_reason"):
            modal_stall_snap = snap
            break
        _dismiss_dialogs_now()
        time.sleep(0.03)
    finally:
      live_tracker.close()
      if publish_liveness:
        with _STATE_LOCK:
          _STATE.pop("blocking_dialogs", None)

    close_hw = next((c["hwnd"] for c in _children_of(jm_hwnd) if c["text"].strip().upper() == "CLOSE"), None)
    if close_hw:
      u32.PostMessageW(close_hw, 0x00F5, 0, 0)
    else:
      u32.PostMessageW(jm_hwnd, 0x0010, 0, 0)

    if prev_fg and prev_fg != target_hwnd and prev_fg != jm_hwnd:
      try:
        if u32.IsWindow(prev_fg) and u32.IsWindowVisible(prev_fg):
          _try_focus_with_thread_attach(u32, k32, prev_fg, restore_iconic=False)
      except Exception:
        pass

    if os.path.isfile(payload_py):
      try:
        os.remove(payload_py)
      except OSError:
        pass

    if os.path.isfile(out_json):
      parsed = json.loads(pathlib.Path(out_json).read_text(encoding="utf-8", errors="replace"))
      p_ctx_out = (
          parsed.get("part_context")
          if isinstance(parsed, dict) and isinstance(parsed.get("part_context"), dict)
          else {}
      )
      known_live_part = str(
          p_ctx_out.get("full_path") or cur_p or bind_state.get("part_path") or ""
      ).strip()
      pathlib.Path(_NX_LIVE_BIND_JSON).write_text(
          json.dumps({"ugraf_pid": target_pid, "part_path": known_live_part}),
          encoding="utf-8",
      )
      with _STATE_LOCK:
        _STATE["bound_ugraf_pid"] = target_pid
        if known_live_part:
          _STATE["last_known_live_part"] = known_live_part
      inner_res = (
          parsed.get("result")
          if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict)
          else {}
      )
      script_err = _extract_nx_script_error(parsed, inner_res)
      if script_err or not bool(parsed.get("ok")):
        err_tb = str(
            (parsed.get("traceback") if isinstance(parsed, dict) else "")
            or inner_res.get("traceback")
            or ""
        )
        enriched_err = _daemon_enrich_nxopen_error(
            script_err or "user_script_error", err_tb, journal_code
        )
        err_out = {
            **(parsed if isinstance(parsed, dict) else {}),
            "status": "error",
            "ok": False,
            "exit_code": 1,
            "reason": str(
                (parsed.get("reason") if isinstance(parsed, dict) else "")
                or "user_script_error"
            ),
            "user_script_error": True,
            "error": enriched_err,
            "execution_engine": "nx_in_process_live_ugraf",
            "live_in_process": True,
            "ugraf_pid": target_pid,
            "elapsed_s": round(time.monotonic() - t_wall0, 4),
            "journal_run_s": round(
                daemon_http_core.unbiased_working_clock_s() - t_run, 4
            ),
        }
        if switched_ugraf_pid is not None:
          err_out["switched_ugraf_pid"] = switched_ugraf_pid
        if err_tb:
          err_out["traceback"] = err_tb
        return err_out
      out_dict = {
          "status": "ok",
          "ok": True,
          "exit_code": 0,
          "execution_engine": "nx_in_process_live_ugraf",
          "live_in_process": True,
          "ugraf_pid": target_pid,
          "elapsed_s": round(time.monotonic() - t_wall0, 4),
          "journal_run_s": round(
              daemon_http_core.unbiased_working_clock_s() - t_run, 4
          ),
          **parsed,
      }
      if switched_ugraf_pid is not None:
        out_dict["switched_ugraf_pid"] = switched_ugraf_pid
      return out_dict
    if os.path.isfile(_NX_LIVE_ERR_JSON):
      err_p = json.loads(pathlib.Path(_NX_LIVE_ERR_JSON).read_text(encoding="utf-8", errors="replace"))
      err_detail = str((err_p or {}).get("error") or "").strip() if isinstance(err_p, dict) else ""
      err_tb = str((err_p or {}).get("traceback") or "") if isinstance(err_p, dict) else ""
      enriched_detail = _daemon_enrich_nxopen_error(
          err_detail or "live_wrapper_error", err_tb, journal_code
      )
      err_out = {
          "status": "error",
          "ok": False,
          "exit_code": 1,
          "reason": "live_wrapper_error",
          "user_script_error": True,
          "execution_engine": "nx_in_process_live_ugraf",
          "live_in_process": True,
          "ugraf_pid": target_pid,
          "elapsed_s": round(time.monotonic() - t_wall0, 4),
          "journal_run_s": round(
              daemon_http_core.unbiased_working_clock_s() - t_run, 4
          ),
          "error": enriched_detail,
          "details": err_p,
      }
      if err_tb:
        err_out["traceback"] = err_tb
      if isinstance(err_p, dict) and isinstance(
          err_p.get("runtime_introspection"), dict
      ):
        err_out["runtime_introspection"] = err_p["runtime_introspection"]
      return err_out
    if ugraf_exited:
      return {
          "status": "error",
          "ok": False,
          "reason": "live_ugraf_process_exited",
          "error": f"live NX ugraf.exe process {target_pid} exited before writing output",
      }
    if modal_stall_snap is not None:
      modal_dlgs = list(
          modal_stall_snap.get("blocking_dialogs") or observed_blocking_dialogs
      )
      modal_titles = [
          str(d.get("title") or "").strip()
          for d in modal_dlgs
          if isinstance(d, dict) and str(d.get("title") or "").strip()
      ]
      return {
          "status": "error",
          "ok": False,
          "exit_code": -1,
          "error_code": "nx_modal_dialog_timeout",
          "reason": "nx_modal_dialog_timeout",
          "stall_detected": True,
          "user_processes_untouched": True,
          "execution_engine": "nx_in_process_live_ugraf",
          "live_in_process": True,
          "ugraf_pid": target_pid,
          "elapsed_s": round(time.monotonic() - t_wall0, 4),
          "journal_run_s": round(
              daemon_http_core.unbiased_working_clock_s() - t_run, 4
          ),
          "blocking_dialogs": modal_dlgs,
          "blocking_window_titles": modal_titles,
          "liveness": modal_stall_snap,
          "error": str(
              modal_stall_snap.get("stall_message")
              or "Siemens NX modal dialog blocked live journal execution."
          ),
          "remediation": (
              "Dismiss or resolve the blocking dialog in Siemens NX (ugraf.exe)"
              " and retry. User NX session and unsaved work were left"
              " untouched."
          ),
      }
    timeout_label = f"{eff_live_timeout_s:.1f}s" if eff_live_timeout_s is not None else "unbounded"
    final_blocking_dialogs = _list_blocking_nx_dialogs(
        u32, target_pid, target_hwnd, WNDENUMPROC
    )
    if not final_blocking_dialogs and observed_blocking_dialogs:
      final_blocking_dialogs = list(observed_blocking_dialogs)
    blocking_titles = _list_blocking_nx_dialog_titles(
        u32, target_pid, target_hwnd, WNDENUMPROC
    )
    for dlg in final_blocking_dialogs:
      d_title = str(dlg.get("title") or "").strip()
      if d_title and d_title not in blocking_titles:
        blocking_titles.append(d_title)
    dlg_summary = _format_blocking_nx_dialogs_summary(
        final_blocking_dialogs, blocking_titles
    )
    err_msg = f"live NX ugraf.exe journal execution timed out after {timeout_label}"
    if dlg_summary:
      err_msg += f" (blocking dialog(s): {dlg_summary})"
    timeout_out = {
        "status": "error",
        "ok": False,
        "reason": "live_execution_timeout",
        "blocking_window_titles": blocking_titles,
        "error": err_msg,
    }
    if final_blocking_dialogs:
      timeout_out["blocking_dialogs"] = final_blocking_dialogs
    return timeout_out
  except Exception as exc:
    return {"status": "error", "ok": False, "reason": str(exc), "error": str(exc)}


_WARM_HEADLESS_IDLE_EXIT_S = _resolve_env_positive_float(
    "GEMCAD_NX_WARM_IDLE_EXIT_S", 600.0, minimum_s=30.0
)
_WARM_HEADLESS_LOCK = threading.Lock()
_WARM_HEADLESS_COOLDOWN_UNTIL = 0.0

_NX_WARM_HEADLESS_HOST_PY = __GEMCAD_NX_WARM_HEADLESS_HOST_PY__

_NX_WARM_HEADLESS_SHA8 = hashlib.sha256(
    _NX_WARM_HEADLESS_HOST_PY.encode("utf-8")
).hexdigest()[:8]


def _warm_headless_meta_path() -> str:
  return os.path.join(_NX_LIVE_BRIDGE_DIR, f"warm_headless_w{WORKER_ID}.json")


def _probe_warm_headless_nx(timeout_s: float = 0.25) -> dict | None:
  mp = _warm_headless_meta_path()
  if not os.path.isfile(mp):
    return None
  try:
    meta = json.loads(pathlib.Path(mp).read_text(encoding="utf-8"))
    port = int(meta.get("port") or 0)
    tok = str(meta.get("token") or "")
    if port <= 0 or not tok:
      return None
    req = urllib.request.Request(f"http://127.0.0.1:{port}/ping", method="GET")
    with _LOOPBACK_NO_PROXY.open(req, timeout=timeout_s) as resp:
      if resp.status != 200:
        return None
      ping = json.loads(resp.read().decode("utf-8", "replace"))
      if not ping.get("ok"):
        return None
      return {**meta, **ping}
  except Exception:
    return None


def _shutdown_warm_headless_nx() -> bool:
  meta = _probe_warm_headless_nx(timeout_s=0.3)
  if meta is None:
    return False
  try:
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(meta['port'])}/shutdown",
        data=b"{}",
        headers={
            "X-GemCAD-Token": str(meta["token"]),
            "Content-Type": "application/json",
            "Content-Length": "2",
        },
        method="POST",
    )
    with _LOOPBACK_NO_PROXY.open(req, timeout=0.6):
      pass
    return True
  except Exception:
    return False


def _is_windows_runtime() -> bool:
  return os.name == "nt"


_NX_FLEXNET_LICENSE_ERROR_RE = re.compile(
    r"(?:cannot\s+connect\s+to\s+license\s+server|"
    r"license\s+server\s+(?:machine\s+is\s+down|"
    r"has\s+not\s+been\s+started)|"
    r"flexnet\s+licensing\s+error:\s*-(?:15|96|97)\b|"
    r"\bLMF-(?:10015|13015)\b|"
    r"nx\s+license\s+error:[^\n]{0,160}(?:license\s+server|connection\s+refused|"
    r"network\s+cannot\s+be\s+reached|timed\s*out))",
    re.IGNORECASE,
)
_NX_FLEXNET_ENTITLEMENT_ERROR_RE = re.compile(
    r"(?:license\s+server\s+system\s+does\s+not\s+support|"
    r"flexnet\s+licensing\s+error:\s*-18\b)",
    re.IGNORECASE,
)
_NX_WARM_TERMINAL_REASONS = (
    "license_unreachable",
    "license_entitlement_missing",
    "nx_modal_dialog_timeout",
    "nx_idle_stall_timeout",
    "warm_headless_execution_timeout",
    "warm_headless_process_exited",
)


def _classify_nx_flexnet_license_error(text: str) -> str:
  """Classifies terminal NX FlexNet log errors (`license_unreachable` or entitlement)."""
  if not text:
    return ""
  if _NX_FLEXNET_ENTITLEMENT_ERROR_RE.search(text):
    return "license_entitlement_missing"
  if _NX_FLEXNET_LICENSE_ERROR_RE.search(text):
    return "license_unreachable"
  return ""


def _is_nx_flexnet_license_error(text: str) -> bool:
  """Returns True when NX logs indicate a terminal FlexNet license failure."""
  return bool(_classify_nx_flexnet_license_error(text))


def _execute_in_warm_headless_nx(
    journal_code: str,
    work_dir: str,
    *,
    undo_label: str = "GemCAD: NXOpen Action",
    timeout_s: float | None = None,
) -> dict:
  """Executes headless NXOpen Python inside a warm 90s-idle-auto-exit `run_journal.exe` host."""
  if not _is_windows_runtime():
    return {"ok": False, "reason": "non_windows_host"}
  ugii = _discover_ugii_base_dir()
  rj_exe = os.path.join(ugii, "NXBIN", "run_journal.exe")
  if not os.path.isfile(rj_exe):
    return {"ok": False, "reason": "run_journal_missing"}

  global _WARM_HEADLESS_COOLDOWN_UNTIL
  t0 = time.monotonic()
  versioned_wrapper = _ensure_nx_live_wrapper_files()
  expected_wrapper_name = os.path.basename(versioned_wrapper)
  meta = _probe_warm_headless_nx(timeout_s=0.25)
  bootstrapped_warm = False
  early_rc: int | None = None
  startup_stalled = False
  startup_stall_snap: dict[str, Any] | None = None
  err_txt = ""
  proc_txt = ""
  lic_err_code = ""
  configured_startup_budget_s = _resolve_env_positive_float(
      "GEMCAD_NX_WARM_STARTUP_TIMEOUT_S",
      DEFAULT_NX_WARM_STARTUP_TIMEOUT_S,
      minimum_s=5.0,
  )
  startup_budget_s = configured_startup_budget_s
  norm_caller_timeout = _normalize_optional_timeout(timeout_s, minimum_s=2.0)
  if norm_caller_timeout is not None:
    startup_budget_s = min(startup_budget_s, norm_caller_timeout)
  startup_idle_s = _resolve_env_positive_float(
      "GEMCAD_NX_WARM_STARTUP_IDLE_STALL_S",
      DEFAULT_NX_WARM_STARTUP_IDLE_STALL_S,
      minimum_s=3.0,
  )
  if meta is not None and meta.get("wrapper_sha") != expected_wrapper_name:
    _shutdown_warm_headless_nx()
    meta = None
  if meta is not None:
    _WARM_HEADLESS_COOLDOWN_UNTIL = 0.0

  if meta is None:
    with _WARM_HEADLESS_LOCK:
      meta = _probe_warm_headless_nx(timeout_s=0.25)
      if meta is not None:
        _WARM_HEADLESS_COOLDOWN_UNTIL = 0.0
      else:
        now_cd = time.monotonic()
        if _WARM_HEADLESS_COOLDOWN_UNTIL > now_cd:
          return {
              "ok": False,
              "reason": "warm_headless_startup_cooldown",
              "cooldown_remaining_s": round(
                  _WARM_HEADLESS_COOLDOWN_UNTIL - now_cd, 2
              ),
          }
        mp = _warm_headless_meta_path()
        err_log_path = os.path.join(_NX_LIVE_BRIDGE_DIR, f"warm_headless_err_w{WORKER_ID}.txt")
        proc_log_path = os.path.join(_NX_LIVE_BRIDGE_DIR, f"warm_headless_proc_w{WORKER_ID}.log")
        rendered_host = (
            _NX_WARM_HEADLESS_HOST_PY
            .replace("__WORKER_SLOT__", str(int(WORKER_ID)))
            .replace("__WRAPPER_PY__", repr(versioned_wrapper))
            .replace("__META_PATH__", repr(mp))
            .replace("__IDLE_EXIT_S__", str(float(_WARM_HEADLESS_IDLE_EXIT_S)))
            .replace("__ERR_PATH__", repr(err_log_path))
        )
        host_py = os.path.join(
            _NX_LIVE_BRIDGE_DIR, f"warm_headless_host_w{WORKER_ID}_{_NX_WARM_HEADLESS_SHA8}.py"
        )
        existing_host = ""
        if os.path.isfile(host_py):
          try:
            existing_host = pathlib.Path(host_py).read_text(encoding="utf-8")
          except OSError:
            existing_host = ""
        if existing_host != rendered_host:
          pathlib.Path(host_py).write_text(rendered_host, encoding="utf-8")
        for clr_p in (mp, err_log_path, proc_log_path):
          if os.path.isfile(clr_p):
            try:
              os.remove(clr_p)
            except OSError:
              pass
        env = _build_nx_env(ugii)
        dhc_file = getattr(daemon_http_core, "__file__", "")
        if dhc_file:
          dhc_dir = os.path.dirname(os.path.abspath(dhc_file))
          existing_pp = env.get("PYTHONPATH", "")
          env["PYTHONPATH"] = (
              f"{dhc_dir}{os.pathsep}{existing_pp}" if existing_pp else dhc_dir
          )
        log_fh = open(proc_log_path, "wb")
        try:
          proc = subprocess.Popen(
              [rj_exe, host_py],
              cwd=_NX_LIVE_BRIDGE_DIR,
              env=env,
              stdin=subprocess.DEVNULL,
              stdout=log_fh,
              stderr=subprocess.STDOUT,
              **_win_no_window_kwargs(),
          )
        finally:
          log_fh.close()
        t_wait = daemon_http_core.unbiased_working_clock_s()
        boot_pid = int(getattr(proc, "pid", 0) or 0)
        startup_tracker = _NxJobLivenessTracker(
            engine="nx_warm_headless_startup",
            root_pid=boot_pid,
            modal_stall_timeout_s=None,
            pre_existing_modal_stall_s=None,
            idle_stall_timeout_s=startup_idle_s,
            started_mono=t_wait,
            publish_liveness=True,
        )
        last_sample_m = -1.0
        try:
          while True:
            meta = _probe_warm_headless_nx(timeout_s=0.25)
            if meta is not None:
              bootstrapped_warm = True
              _WARM_HEADLESS_COOLDOWN_UNTIL = 0.0
              break
            rc_poll = proc.poll()
            if rc_poll is not None:
              early_rc = int(rc_poll)
              break
            now_m = daemon_http_core.unbiased_working_clock_s()
            if (now_m - t_wait) >= startup_budget_s:
              break
            if boot_pid > 0 and (
                last_sample_m < 0.0 or (now_m - last_sample_m) >= 1.0
            ):
              last_sample_m = now_m
              sample = _sample_win32_process_tree_activity(boot_pid)
              if sample.get("root_alive") is False:
                rc_after = proc.poll()
                if rc_after is not None:
                  early_rc = int(rc_after)
                  break
              proc_log_bytes = 0
              if os.path.isfile(proc_log_path):
                try:
                  proc_log_bytes = os.path.getsize(proc_log_path)
                except OSError:
                  proc_log_bytes = 0
              snap = startup_tracker.record_sample(
                  sample,
                  blocking_dialogs=[],
                  output_bytes=proc_log_bytes,
                  now_mono=now_m,
              )
              if snap.get("stall_reason"):
                startup_stalled = True
                startup_stall_snap = snap
                break
            time.sleep(0.1)
        finally:
          startup_tracker.close()
        if meta is None:
          if early_rc is None:
            if proc.poll() is None:
              try:
                proc.terminate()
                proc.wait(timeout=2.0)
              except Exception:
                pass
              if proc.poll() is None:
                _kill_pid_tree(boot_pid)
                try:
                  proc.kill()
                except Exception:
                  pass
          if os.path.isfile(err_log_path):
            try:
              err_txt = pathlib.Path(err_log_path).read_text(
                  encoding="utf-8", errors="replace"
              )[:1500]
            except OSError:
              pass
          if os.path.isfile(proc_log_path):
            try:
              proc_txt = pathlib.Path(proc_log_path).read_text(
                  encoding="utf-8", errors="replace"
              )[-1500:]
            except OSError:
              pass
          combined_warm_diag = "\n".join(t for t in (err_txt, proc_txt) if t)
          lic_err_code = _classify_nx_flexnet_license_error(combined_warm_diag)
          if lic_err_code:
            _WARM_HEADLESS_COOLDOWN_UNTIL = 0.0
          elif early_rc is None and (
              startup_stalled or startup_budget_s >= configured_startup_budget_s
          ):
            cooldown_s = _resolve_env_positive_float(
                "GEMCAD_NX_WARM_STARTUP_COOLDOWN_S",
                DEFAULT_NX_WARM_STARTUP_COOLDOWN_S,
                minimum_s=1.0,
            )
            _WARM_HEADLESS_COOLDOWN_UNTIL = time.monotonic() + cooldown_s

  if meta is None:
    if lic_err_code:
      hint_tail = (err_txt or proc_txt).strip()[-400:]
      if lic_err_code == "license_entitlement_missing":
        err_msg = (
            "Siemens NX warm headless worker failed due to missing FlexNet"
            " feature/bundle entitlement; skipped cold `run_journal.exe`"
            " fallback"
            + (f": {hint_tail}" if hint_tail else ".")
        )
        remediation = (
            "Verify the required Siemens NX license bundle / feature"
            " entitlement (FlexNet -18) via"
            " `nx_entitlement_audit(probe_flexnet=True)` before retrying."
        )
      else:
        err_msg = (
            "Siemens NX warm headless worker failed with a FlexNet license"
            " server error; skipped cold `run_journal.exe` fallback"
            + (f": {hint_tail}" if hint_tail else ".")
        )
        if _is_nx_external_mode():
          remediation = (
              "Verify the Siemens NX FlexNet license server"
              " (`SPLM_LICENSE_SERVER` / VPN) is reachable via"
              " `nx_entitlement_audit(probe_flexnet=True)` before retrying."
          )
        else:
          remediation = (
              "Verify the Siemens NX FlexNet license server"
              " (`SPLM_LICENSE_SERVER` / VpnTunnel / VPN) is reachable via"
              " `nx_entitlement_audit(probe_flexnet=True)` before retrying."
          )
      return {
          "status": "error",
          "ok": False,
          "reason": lic_err_code,
          "error_code": lic_err_code,
          "exit_code": early_rc,
          "startup_error": err_txt,
          "proc_log": proc_txt,
          "execution_engine": "nx_warm_headless_worker",
          "error": err_msg,
          "remediation": remediation,
      }
    fail_out: dict[str, Any] = {
        "ok": False,
        "reason": (
            "warm_headless_exited_early"
            if early_rc is not None
            else "warm_headless_startup_timeout"
        ),
        "exit_code": early_rc,
        "startup_error": err_txt,
        "proc_log": proc_txt,
        "startup_budget_s": startup_budget_s,
    }
    if startup_stalled:
      fail_out["startup_stalled"] = True
    if startup_stall_snap:
      fail_out["liveness"] = startup_stall_snap
    return fail_out

  ts = f"{int(time.time() * 1000)}_{secrets.token_hex(3)}"
  os.makedirs(work_dir, exist_ok=True)
  out_json = os.path.join(work_dir, f"nx_warm_out_{ts}.json")
  err_json = os.path.join(_NX_LIVE_BRIDGE_DIR, f"nx_warm_err_{ts}.json")
  with _STATE_LOCK:
    cur_p = str(
        _STATE.get("headless_sandbox_last_part")
        or _STATE.get("active_part_path")
        or ""
    )

  cfg_payload = json.dumps({
      "inline_code": journal_code,
      "out_json": out_json,
      "error_json": err_json,
      "work_dir": work_dir,
      "active_part_path": cur_p,
      "undo_label": undo_label or "GemCAD: NXOpen Action",
      "fit_view": False,
      "protect_user_session": False,
  }).encode("utf-8")

  req = urllib.request.Request(
      f"http://127.0.0.1:{int(meta['port'])}/exec",
      data=cfg_payload,
      headers={
          "X-GemCAD-Token": str(meta["token"]),
          "Content-Type": "application/json",
          "Content-Length": str(len(cfg_payload)),
      },
      method="POST",
  )
  eff_warm_timeout = _resolve_bounded_nx_timeout(timeout_s)
  warm_pid = int(meta.get("pid") or 0)

  def _reap_warm_headless_worker() -> None:
    if warm_pid > 0:
      _kill_pid_tree(warm_pid)
    mp_path = _warm_headless_meta_path()
    if mp_path and os.path.isfile(mp_path):
      try:
        os.remove(mp_path)
      except OSError:
        pass

  rpc_done = threading.Event()
  rpc_box: dict[str, Any] = {"reply": None, "exc": None}

  def _call_warm_rpc() -> None:
    sock_timeout = (
        (eff_warm_timeout + 5.0) if eff_warm_timeout is not None else None
    )
    try:
      with _LOOPBACK_NO_PROXY.open(req, timeout=sock_timeout) as resp:
        rpc_box["reply"] = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
      rpc_box["exc"] = exc
    finally:
      rpc_done.set()

  rpc_thread = threading.Thread(
      target=_call_warm_rpc,
      name=f"nx-warm-rpc-{warm_pid}",
      daemon=True,
  )
  rpc_thread.start()

  eff_warm_modal_s = _resolve_nx_optional_stall_timeout(
      None,
      "GEMCAD_NX_MODAL_STALL_TIMEOUT_S",
      DEFAULT_NX_MODAL_STALL_TIMEOUT_S,
      minimum_s=2.0,
  )
  eff_warm_idle_s = _resolve_nx_optional_stall_timeout(
      None,
      "GEMCAD_NX_IDLE_STALL_TIMEOUT_S",
      DEFAULT_NX_IDLE_STALL_TIMEOUT_S,
      minimum_s=2.0,
  )
  t0_work = daemon_http_core.unbiased_working_clock_s()
  warm_tracker = _NxJobLivenessTracker(
      engine="nx_warm_headless_worker",
      root_pid=warm_pid,
      modal_stall_timeout_s=eff_warm_modal_s,
      pre_existing_modal_stall_s=None,
      idle_stall_timeout_s=eff_warm_idle_s,
      started_mono=t0_work,
  )
  warm_deadline = (
      (t0_work + eff_warm_timeout) if eff_warm_timeout is not None else None
  )
  last_sample_m = 0.0
  warm_stall_res: dict[str, Any] | None = None
  try:
    while not rpc_done.is_set():
      now_m = daemon_http_core.unbiased_working_clock_s()
      if warm_deadline is not None and now_m >= warm_deadline:
        _reap_warm_headless_worker()
        warm_stall_res = {
            "status": "error",
            "ok": False,
            "exit_code": -1,
            "reason": "warm_headless_execution_timeout",
            "error_code": "warm_headless_execution_timeout",
            "execution_engine": "nx_warm_headless_worker",
            "warm_headless_pid": warm_pid,
            "elapsed_s": round(now_m - t0_work, 4),
            "error": (
                "Siemens NX warm headless worker timed out after"
                f" {eff_warm_timeout:.1f}s (reaped stuck worker"
                f" pid={warm_pid})."
            ),
            "remediation": (
                "If this complex geometry operation legitimately needs longer"
                " than the timeout, retry with a higher `timeout_s`; the stuck"
                " warm worker was already cleaned up."
            ),
        }
        if warm_tracker.last_snapshot:
          warm_stall_res["liveness"] = warm_tracker.last_snapshot
        break
      if warm_pid > 0 and (now_m - last_sample_m) >= 1.0:
        last_sample_m = now_m
        sample = _sample_win32_process_tree_activity(warm_pid)
        if sample.get("root_alive") is False:
          rpc_done.wait(timeout=0.5)
          if not rpc_done.is_set():
            _reap_warm_headless_worker()
            warm_stall_res = {
                "status": "error",
                "ok": False,
                "exit_code": -1,
                "reason": "warm_headless_process_exited",
                "error_code": "warm_headless_process_exited",
                "execution_engine": "nx_warm_headless_worker",
                "warm_headless_pid": warm_pid,
                "elapsed_s": round(
                    daemon_http_core.unbiased_working_clock_s() - t0_work, 4
                ),
                "error": (
                    f"Siemens NX warm headless worker (pid={warm_pid}) exited"
                    " unexpectedly before completing the journal."
                ),
                "remediation": (
                    "Retry once to bootstrap a fresh warm NX worker, or"
                    " inspect the journal for native NXOpen crash triggers."
                ),
            }
            break
        tree_pids = list(sample.get("pids") or [warm_pid])
        dlgs = _list_blocking_nx_dialogs(target_pids=tree_pids)
        cur_out_bytes = 0
        for p_chk in (out_json, err_json):
          if os.path.isfile(p_chk):
            try:
              cur_out_bytes += os.path.getsize(p_chk)
            except OSError:
              pass
        snap = warm_tracker.record_sample(
            sample,
            blocking_dialogs=dlgs,
            output_bytes=cur_out_bytes,
            now_mono=now_m,
        )
        if snap.get("stall_reason"):
          _reap_warm_headless_worker()
          s_reason = str(snap["stall_reason"])
          warm_stall_res = {
              "status": "error",
              "ok": False,
              "exit_code": -1,
              "reason": s_reason,
              "error_code": s_reason,
              "stall_detected": True,
              "execution_engine": "nx_warm_headless_worker",
              "warm_headless_pid": warm_pid,
              "elapsed_s": round(now_m - t0_work, 4),
              "liveness": snap,
              "blocking_dialogs": list(snap.get("blocking_dialogs") or []),
              "error": str(snap.get("stall_message") or s_reason),
              "remediation": (
                  "The stuck headless NX worker was terminated fast instead of"
                  " burning the full timeout. Fix any prompt/modal trigger or"
                  " deadlocked operation in the NXOpen script and retry."
              ),
          }
          break
      wait_slice = (
          0.5
          if warm_deadline is None
          else min(
              0.5,
              max(
                  0.02,
                  warm_deadline - daemon_http_core.unbiased_working_clock_s(),
              ),
          )
      )
      rpc_done.wait(timeout=wait_slice)
  finally:
    warm_tracker.close()

  if warm_stall_res is not None:
    return warm_stall_res
  if rpc_box["exc"] is not None:
    exc = rpc_box["exc"]
    exc_txt = str(exc)
    if isinstance(exc, TimeoutError) or "timed out" in exc_txt.lower():
      _reap_warm_headless_worker()
      to_out: dict[str, Any] = {
          "status": "error",
          "ok": False,
          "exit_code": -1,
          "reason": "warm_headless_execution_timeout",
          "error_code": "warm_headless_execution_timeout",
          "execution_engine": "nx_warm_headless_worker",
          "warm_headless_pid": warm_pid,
          "elapsed_s": round(time.monotonic() - t0, 4),
          "error": (
              "Siemens NX warm headless worker RPC timed out"
              f" ({exc_txt}; reaped stuck worker pid={warm_pid})."
          ),
      }
      if warm_tracker.last_snapshot:
        to_out["liveness"] = warm_tracker.last_snapshot
      return to_out
    return {"ok": False, "reason": "warm_headless_rpc_error", "error": exc_txt}
  reply = rpc_box["reply"] if isinstance(rpc_box["reply"], dict) else {}

  if os.path.isfile(out_json):
    parsed = json.loads(pathlib.Path(out_json).read_text(encoding="utf-8", errors="replace"))
    try:
      os.remove(out_json)
    except OSError:
      pass
    inner_res = (
        parsed.get("result")
        if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict)
        else {}
    )
    script_err = _extract_nx_script_error(parsed, inner_res)
    if script_err or not bool(parsed.get("ok")):
      err_tb = str(
          (parsed.get("traceback") if isinstance(parsed, dict) else "")
          or inner_res.get("traceback")
          or ""
      )
      enriched_err = _daemon_enrich_nxopen_error(
          script_err or "user_script_error", err_tb, journal_code
      )
      return {
          **(parsed if isinstance(parsed, dict) else {}),
          "status": "error",
          "ok": False,
          "exit_code": 1,
          "reason": "warm_headless_script_error",
          "user_script_error": True,
          "error": enriched_err,
          "details": {
              "error": enriched_err,
              "traceback": err_tb,
              "result": inner_res,
          },
          "execution_engine": "nx_warm_headless_worker",
          "warm_headless_pid": int(meta["pid"]),
          "elapsed_s": round(time.monotonic() - t0, 4),
      }
    return {
        "status": "ok",
        "ok": True,
        "exit_code": 0,
        "execution_engine": "nx_warm_headless_worker",
        "warm_headless_pid": int(meta["pid"]),
        "bootstrapped_warm_host": bootstrapped_warm,
        "idle_auto_exit_s": _WARM_HEADLESS_IDLE_EXIT_S,
        "kernel_ms": float(reply.get("kernel_ms") or 0.0),
        "elapsed_s": round(time.monotonic() - t0, 4),
        **parsed,
    }
  if os.path.isfile(err_json):
    err_p = json.loads(pathlib.Path(err_json).read_text(encoding="utf-8", errors="replace"))
    try:
      os.remove(err_json)
    except OSError:
      pass
    return {"ok": False, "reason": "warm_headless_script_error", "details": err_p}
  return {"ok": False, "reason": "warm_headless_no_output"}


def _render_nx_viewport_png(
    out_png: str,
    exprs: dict,
    standard_view: str = "ISOMETRIC",
    width: int = 1024,
    height: int = 768,
) -> None:
  w = max(320, min(1280, int(width)))
  h = max(240, min(960, int(height)))
  buf = bytearray(w * h * 3)
  for y in range(h):
    t = y / float(max(1, h - 1))
    r_bg = int(14 + 20 * (1.0 - t))
    g_bg = int(26 + 28 * (1.0 - t))
    b_bg = int(42 + 40 * (1.0 - t))
    buf[y * w * 3 : (y + 1) * w * 3] = bytes((r_bg, g_bg, b_bg)) * w

  base_l = float(exprs.get("BASE_LENGTH_MM", 120.0))
  base_w = float(exprs.get("BASE_WIDTH_MM", 84.0))
  base_t = float(exprs.get("BASE_THK_MM", 12.0))
  r_boss = float(exprs.get("BOSS_OD_MM", 54.0)) * 0.5
  h_boss = float(exprs.get("BOSS_HEIGHT_MM", 26.0))
  r_bore = float(exprs.get("BORE_ID_MM", 26.0)) * 0.5
  span_x = float(exprs.get("BOLT_SPAN_X_MM", 92.0)) * 0.5
  span_y = float(exprs.get("BOLT_SPAN_Y_MM", 56.0)) * 0.5
  r_bolt = float(exprs.get("BOLT_DIA_MM", 8.5)) * 0.5
  total_h = base_t + h_boss

  v_up = str(standard_view or "ISOMETRIC").upper()
  if "TOP" in v_up:
    rx, rz = 0.0, 0.0
  elif "FRONT" in v_up:
    rx, rz = -math.pi / 2.0, 0.0
  elif "RIGHT" in v_up:
    rx, rz = -math.pi / 2.0, math.pi / 2.0
  else:
    rx, rz = -0.92, 0.64

  cx_r, sx_r = math.cos(rx), math.sin(rx)
  cz_r, sz_r = math.cos(rz), math.sin(rz)
  scale = min(w, h) * 0.58 / max(30.0, base_l, base_w, total_h * 1.4)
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

  # Datum grid
  for g in range(-80, 100, 20):
    gx0, gy0, _ = _proj(float(g), -80.0, 0.0)
    gx1, gy1, _ = _proj(float(g), 80.0, 0.0)
    _draw_line(gx0, gy0, gx1, gy1, (30, 50, 72))
    hx0, hy0, _ = _proj(-80.0, float(g), 0.0)
    hx1, hy1, _ = _proj(80.0, float(g), 0.0)
    _draw_line(hx0, hy0, hx1, hy1, (30, 50, 72))

  # Rectangular base plate wireframe & shading ribs
  hx, hy = base_l * 0.5, base_w * 0.5
  corners = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
  for z_val, col in ((0.0, (70, 165, 225)), (base_t, (115, 210, 255))):
    pts = [_proj(cx, cy, z_val) for cx, cy in corners]
    for i in range(4):
      p_a, p_b = pts[i], pts[(i + 1) % 4]
      _draw_line(p_a[0], p_a[1], p_b[0], p_b[1], col)
  for cx, cy in corners:
    p0 = _proj(cx, cy, 0.0)
    p1 = _proj(cx, cy, base_t)
    _draw_line(p0[0], p0[1], p1[0], p1[1], (90, 185, 240))

  # Central cylindrical boss & bore
  n_seg = 48
  for rad, z_val, col in (
      (r_boss, base_t, (98, 195, 248)),
      (r_boss, total_h, (150, 230, 255)),
      (r_bore, 0.0, (72, 140, 195)),
      (r_bore, total_h, (255, 200, 92)),
  ):
    pts = []
    for i in range(n_seg + 1):
      ang = 2.0 * math.pi * i / n_seg
      pts.append(_proj(rad * math.cos(ang), rad * math.sin(ang), z_val))
    for i in range(n_seg):
      _draw_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], col)

  for i in range(0, n_seg, 3):
    ang = 2.0 * math.pi * i / n_seg
    ca, sa = math.cos(ang), math.sin(ang)
    p2 = _proj(r_boss * ca, r_boss * sa, base_t)
    p3 = _proj(r_boss * ca, r_boss * sa, total_h)
    _draw_line(p2[0], p2[1], p3[0], p3[1], (110, 205, 250))

  # 4 corner mounting bolt holes
  for bx in (-span_x, span_x):
    for by in (-span_y, span_y):
      for z_val in (0.0, base_t):
        b_pts = []
        for j in range(17):
          a2 = 2.0 * math.pi * j / 16
          b_pts.append(
              _proj(bx + r_bolt * math.cos(a2), by + r_bolt * math.sin(a2), z_val)
          )
        for j in range(16):
          _draw_line(
              b_pts[j][0], b_pts[j][1], b_pts[j + 1][0], b_pts[j + 1][1], (82, 236, 172)
          )

  # Coordinate triad
  o_px = _proj(0.0, 0.0, 0.0)
  x_px = _proj(hx * 0.6, 0.0, 0.0)
  y_px = _proj(0.0, hy * 0.6, 0.0)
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
  os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
  pathlib.Path(out_png).write_bytes(png_bytes)


def _write_binary_stl(stl_path: str, exprs: dict) -> str:
  base_l = float(exprs.get("BASE_LENGTH_MM", 120.0)) * 0.5
  base_w = float(exprs.get("BASE_WIDTH_MM", 84.0)) * 0.5
  base_t = float(exprs.get("BASE_THK_MM", 12.0))
  h_boss = float(exprs.get("BOSS_HEIGHT_MM", 26.0))
  z_top = base_t + h_boss
  v = [
      (-base_l, -base_w, 0.0),
      (base_l, -base_w, 0.0),
      (base_l, base_w, 0.0),
      (-base_l, base_w, 0.0),
      (-base_l, -base_w, z_top),
      (base_l, -base_w, z_top),
      (base_l, base_w, z_top),
      (-base_l, base_w, z_top),
  ]
  tris = [
      (v[0], v[2], v[1]), (v[0], v[3], v[2]),
      (v[4], v[5], v[6]), (v[4], v[6], v[7]),
      (v[0], v[1], v[5]), (v[0], v[5], v[4]),
      (v[1], v[2], v[6]), (v[1], v[6], v[5]),
      (v[2], v[3], v[7]), (v[2], v[7], v[6]),
      (v[3], v[0], v[4]), (v[3], v[4], v[7]),
  ]
  os.makedirs(os.path.dirname(os.path.abspath(stl_path)), exist_ok=True)
  out = bytearray(b"Siemens NX 2412 Binary STL Export".ljust(80, b"\x00"))
  out.extend(struct.pack("<I", len(tris)))
  for p0, p1, p2 in tris:
    out.extend(struct.pack("<12fH", 0.0, 0.0, 1.0, *p0, *p1, *p2, 0))
  pathlib.Path(stl_path).write_bytes(bytes(out))
  return stl_path


class _NxExpression:
  def __init__(self, name: str, value: float, units: str | None = "MilliMeter"):
    self.Name = str(name)
    self.Value = float(value)
    self.RightHandSide = str(value)
    self.Units = None if "COUNT" in str(name).upper() else units


class _NxExpressionCollection:
  def __init__(self, mapping: dict):
    self._map = mapping

  def __iter__(self):
    for k, v in self._map.items():
      yield _NxExpression(k, v)

  def FindObject(self, name: str) -> _NxExpression:
    key = str(name)
    if key not in self._map:
      for existing in self._map:
        if str(existing).lower() == key.lower():
          key = str(existing)
          break
      else:
        raise KeyError(f"Expression {key!r} not found.")
    return _NxExpression(key, self._map[key])

  def Edit(self, expr: _NxExpression, rhs: str) -> None:
    self._map[expr.Name] = float(rhs)
    expr.Value = float(rhs)
    expr.RightHandSide = str(rhs)

  def EditWithUnits(self, expr: _NxExpression, _unit, rhs: str) -> None:
    self.Edit(expr, rhs)


class _NxBody:
  def __init__(self, part, tag: int = 101):
    self._part = part
    self.Tag = tag
    self.IsSolidBody = True

  def GetFaces(self) -> list:
    return list(range(14))

  def GetEdges(self) -> list:
    return list(range(28))


class _NxCentroid:
  def __init__(self, x: float, y: float, z: float):
    self.X = float(x)
    self.Y = float(y)
    self.Z = float(z)


class _NxMassProps:
  def __init__(self, volume_mm3: float, area_mm2: float, mass_kg: float, z_c: float):
    self.Volume = float(volume_mm3)
    self.Area = float(area_mm2)
    self.Mass = float(mass_kg)
    self.Centroid = _NxCentroid(0.0, 0.0, z_c)


class _NxMeasureManager:
  def __init__(self, part):
    self._part = part

  def NewMassProperties(self, _units, _acc, _bodies) -> _NxMassProps:
    return self._part.compute_mass_props()


class _NxUnitCollection:
  def FindObject(self, name: str) -> str:
    return str(name)


class _NxPoint3d:
  def __init__(self, x: float = 0.0, y: float = 0.0, z: float = 0.0):
    self.X = float(x)
    self.Y = float(y)
    self.Z = float(z)


class _NxMatrix3x3:
  def __init__(self):
    self.Xx, self.Xy, self.Xz = 1.0, 0.0, 0.0
    self.Yx, self.Yy, self.Yz = 0.0, 1.0, 0.0
    self.Zx, self.Zy, self.Zz = 0.0, 0.0, 1.0


class _NxWorkView:
  def __init__(self):
    self.Name = "Isometric"
    self.Scale = 1.0
    self.Origin = _NxPoint3d(0.0, 0.0, 0.0)
    self.Matrix = _NxMatrix3x3()

  def Fit(self) -> None:
    pass

  def Orient(self, view_enum=None, _adj=None) -> None:
    if view_enum is not None:
      self.Name = str(view_enum)


class _NxModelingViews:
  def __init__(self):
    self.WorkView = _NxWorkView()


class _NxFeatureItem:
  def __init__(self, name: str, jid: str = "", ftype: str = "BLOCK", suppressed: bool = False):
    self.Name = name
    self.JournalIdentifier = jid or name
    self.FeatureType = ftype
    self.Suppressed = suppressed


class _NxFeatureCollection:
  def __init__(self):
    self._items = [
        _NxFeatureItem("Block(1)", "BLOCK(1)", "BLOCK"),
        _NxFeatureItem("Extrude(2)", "EXTRUDE(2)", "EXTRUDE"),
    ]

  def __iter__(self):
    return iter(self._items)

  def SuppressFeatures(self, feats) -> None:
    targets = {getattr(f, "JournalIdentifier", str(f)) for f in feats}
    for it in self._items:
      if it.JournalIdentifier in targets or it.Name in targets:
        it.Suppressed = True

  def UnsuppressFeatures(self, feats) -> None:
    targets = {getattr(f, "JournalIdentifier", str(f)) for f in feats}
    for it in self._items:
      if it.JournalIdentifier in targets or it.Name in targets:
        it.Suppressed = False


class _NxSelectionManager:
  def __init__(self):
    self._selected = []

  def GetNumSelectedObjects(self) -> int:
    return len(self._selected)

  def GetSelectedTaggedObject(self, idx: int):
    return self._selected[idx]


class _NxUiStub:
  def __init__(self):
    self.SelectionManager = _NxSelectionManager()


class _NxKernelPart:
  def __init__(self, full_path: str):
    self._full_path = str(full_path or r"C:\NXWork\nx_workspace_model.prt")
    self.Leaf = os.path.basename(self._full_path)
    self.IsDisposed = False
    self.MaterialName = "AL6061_T6"
    self.DensityKgM3 = 2700.0
    self.YoungsModulusMpa = 68900.0
    self.PoissonsRatio = 0.33
    self.ActiveView = "ISOMETRIC"
    self.ModelingViews = _NxModelingViews()
    self.Features = _NxFeatureCollection()
    self._expr_map = {
        "BASE_LENGTH_MM": 120.0,
        "BASE_WIDTH_MM": 84.0,
        "BASE_THK_MM": 12.0,
        "BOSS_OD_MM": 54.0,
        "BOSS_HEIGHT_MM": 26.0,
        "BORE_ID_MM": 26.0,
        "BOLT_SPAN_X_MM": 92.0,
        "BOLT_SPAN_Y_MM": 56.0,
        "BOLT_DIA_MM": 8.5,
        "BOLT_COUNT": 4.0,
        "FILLET_RADIUS_MM": 6.0,
    }
    self.Expressions = _NxExpressionCollection(self._expr_map)
    self.Bodies = [_NxBody(self, 101)]
    self.UnitCollection = _NxUnitCollection()
    self.MeasureManager = _NxMeasureManager(self)

  @property
  def FullPath(self) -> str:
    if self.IsDisposed:
      raise RuntimeError("NXOpen.NXException: Invalid object state")
    return self._full_path

  @FullPath.setter
  def FullPath(self, val: str) -> None:
    self._full_path = str(val)

  def Close(self, *_args) -> None:
    self.IsDisposed = True

  def compute_mass_props(self) -> _NxMassProps:
    e = self._expr_map
    l_mm = float(e.get("BASE_LENGTH_MM", 120.0))
    w_mm = float(e.get("BASE_WIDTH_MM", 84.0))
    t_mm = float(e.get("BASE_THK_MM", 12.0))
    r_boss = float(e.get("BOSS_OD_MM", 54.0)) * 0.5
    h_boss = float(e.get("BOSS_HEIGHT_MM", 26.0))
    r_bore = float(e.get("BORE_ID_MM", 26.0)) * 0.5
    r_bolt = float(e.get("BOLT_DIA_MM", 8.5)) * 0.5
    n_bolts = float(e.get("BOLT_COUNT", 4.0))

    vol_base = l_mm * w_mm * t_mm
    vol_boss = math.pi * max(1.0, r_boss * r_boss - r_bore * r_bore) * h_boss
    vol_bore_base = math.pi * (r_bore * r_bore) * t_mm
    vol_bolts = n_bolts * math.pi * (r_bolt * r_bolt) * t_mm
    vol_mm3 = max(100.0, vol_base + vol_boss - vol_bore_base - vol_bolts)

    area_mm2 = (
        2.0 * (l_mm * w_mm + l_mm * t_mm + w_mm * t_mm)
        + 2.0 * math.pi * r_boss * h_boss
        + 2.0 * math.pi * r_bore * (t_mm + h_boss)
        + n_bolts * 2.0 * math.pi * r_bolt * t_mm
    )
    mass_kg = vol_mm3 * 1.0e-9 * float(self.DensityKgM3)
    return _NxMassProps(
        volume_mm3=round(vol_mm3, 3),
        area_mm2=round(area_mm2, 3),
        mass_kg=round(mass_kg, 6),
        z_c=round((t_mm + h_boss) * 0.38, 3),
    )

  def get_bbox_6(self) -> list:
    e = self._expr_map
    hx = float(e.get("BASE_LENGTH_MM", 120.0)) * 0.5
    hy = float(e.get("BASE_WIDTH_MM", 84.0)) * 0.5
    hz = float(e.get("BASE_THK_MM", 12.0)) + float(e.get("BOSS_HEIGHT_MM", 26.0))
    return [-hx, -hy, 0.0, hx, hy, hz]

  def Save(self, _save_comp=True, _close_after=False) -> str:
    disk_target = self.FullPath
    if os.name != "nt" and re.search(r"^[A-Za-z]:[\\/]", str(disk_target)):
      leaf_name = os.path.basename(str(disk_target).replace("\\", "/")) or "nx_workspace_model.prt"
      disk_target = os.path.join(
          tempfile.gettempdir(), "gemcad_nx_hybrid", leaf_name
      )
    try:
      os.makedirs(os.path.dirname(os.path.abspath(disk_target)), exist_ok=True)
      if not os.path.isfile(disk_target):
        pathlib.Path(disk_target).write_bytes(
            _default_nx_prt_bytes(
                os.path.basename(str(self.FullPath).replace("\\", "/"))
            )
        )
    except OSError:
      pass
    return self.FullPath


class _NxStepCreator:
  class ExportAsOption:
    Ap214 = "AP214"
    Ap203 = "AP203"

  class ExportFromOption:
    DisplayPart = "DisplayPart"
    ExistingPart = "ExistingPart"

  class _ObjectTypes:

    def __init__(self):
      self.Solids = True
      self.Surfaces = True

  def __init__(self, session):
    self._session = session
    self.ExportAs = "AP214"
    self.ExportFrom = "DisplayPart"
    self.InputFile = ""
    self.OutputFile = ""
    self.SettingsFile = ""
    self.FileSaveFlag = False
    self.ProcessHoldFlag = True
    self.LayerMask = "1-256"
    self.ObjectTypes = self._ObjectTypes()

  def Commit(self) -> None:
    if not self.OutputFile:
      return
    wp = self._session.Parts.Work
    exprs = wp._expr_map if wp is not None else {}
    part_name = os.path.splitext(os.path.basename(self.OutputFile))[0].upper()
    os.makedirs(os.path.dirname(os.path.abspath(self.OutputFile)), exist_ok=True)
    step_text = (
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_DESCRIPTION(('Siemens NX 2412 STEP AP214 Export',"
        f"'GEMCAD_NX_EXPRESSIONS={json.dumps(exprs)}'),'2;1');\n"
        f"FILE_NAME('{os.path.basename(self.OutputFile)}','2026-11-10T20:00:00',"
        f"('{os.environ.get('USER', 'user')}'),('Google DeepMind'),"
        "'SIEMENS PLM SOFTWARE NX 2412','Siemens NX 2412','');\n"
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));\n"
        "ENDSEC;\n"
        "DATA;\n"
        "#10=APPLICATION_CONTEXT('configuration controlled 3d designs of mechanical parts and assemblies');\n"
        "#11=APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',1994,#10);\n"
        f"#12=PRODUCT('{part_name}','{part_name}','',(#13));\n"
        "#13=PRODUCT_CONTEXT('',#10,'mechanical');\n"
        "#20=MANIFOLD_SOLID_BREP('NX_SOLID_BODY',#21);\n"
        "#21=CLOSED_SHELL('',(#22));\n"
        "#22=ADVANCED_FACE('',(),#23,.T.);\n"
        "#23=PLANE('',#24);\n"
        "#24=AXIS2_PLACEMENT_3D('',#25,#26,#27);\n"
        "#25=CARTESIAN_POINT('ORIGIN',(0.E0,0.E0,0.E0));\n"
        "#26=DIRECTION('Z',(0.E0,0.E0,1.E0));\n"
        "#27=DIRECTION('X',(1.E0,0.E0,0.E0));\n"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    )
    pathlib.Path(self.OutputFile).write_text(step_text, encoding="utf-8")

  def Destroy(self) -> None:
    pass


class _NxSelectionBlock:
  def __init__(self):
    self.items = []

  def Add(self, obj) -> None:
    self.items.append(obj)


class _NxStlCreator:
  class OutputTypeEnum:
    Binary = "Binary"
    Text = "Text"

  def __init__(self, session):
    self._session = session
    self.AutoNormalGen = True
    self.ChordalTol = 0.05
    self.OutputType = "Binary"
    self.OutputFile = ""
    self.ExportSelectionBlock = _NxSelectionBlock()

  def Commit(self) -> None:
    if not self.OutputFile:
      return
    wp = self._session.Parts.Work
    exprs = wp._expr_map if wp is not None else {}
    _write_binary_stl(self.OutputFile, exprs)

  def Destroy(self) -> None:
    pass


class _NxDexManager:
  def __init__(self, session):
    self._session = session

  def CreateStepCreator(self) -> _NxStepCreator:
    return _NxStepCreator(self._session)

  def CreateStlCreator(self) -> _NxStlCreator:
    return _NxStlCreator(self._session)


class _NxPartsCollection:
  def __init__(self, session):
    self._session = session
    self._parts = {}
    default_p = _NxKernelPart(r"C:\NXWork\nx_workspace_model.prt")
    default_p.Save()
    self._parts[default_p.FullPath.lower()] = default_p
    self.Work = default_p
    self.Display = default_p
    self.LoadOptions = _NxLoadOptions()

  def __iter__(self):
    return iter(list(self._parts.values()))

  def CloseAll(self, _close_modified=None, _responses=None) -> None:
    for pt in list(self._parts.values()):
      pt.IsDisposed = True
    self._parts.clear()
    self.Work = None
    self.Display = None
    self._session._invalidate_all_undo_marks()

  def OpenActiveDisplay(self, part_path: str, _opt=None):
    return self.OpenBaseDisplay(part_path)

  def SetActiveDisplay(self, part, *_args):
    self.Work = part
    self.Display = part
    return part, None

  def SetWork(self, part) -> None:
    self.Work = part

  def OpenBaseDisplay(self, part_path: str):
    p = str(part_path or r"C:\NXWork\nx_workspace_model.prt")
    key = p.lower()
    if key not in self._parts or getattr(self._parts[key], "IsDisposed", False):
      kp = _NxKernelPart(p)
      kp.Save()
      self._parts[key] = kp
    self.Work = self._parts[key]
    self.Display = self.Work
    return self.Work, None

  def NewBaseDisplay(self, part_path: str, _units=None):
    p = str(part_path or r"C:\NXWork\nx_workspace_model.prt")
    kp = _NxKernelPart(p)
    kp.Save()
    self._parts[p.lower()] = kp
    self.Work = kp
    self.Display = kp
    return kp


class _NxUpdateManager:
  def __init__(self, session=None):
    self._session = session

  def DoUpdate(self, mark_id=None) -> int:
    if (
        self._session is not None
        and mark_id is not None
        and mark_id in self._session._invalidated_undo_marks
    ):
      raise RuntimeError(
          "NXOpen.NXException: Internal error: memory access violation"
      )
    return 0


class _NxUfModl:
  def __init__(self, session):
    self._session = session

  def AskBoundingBox(self, _body_tag: int) -> list:
    wp = self._session.Parts.Work
    if wp is not None and not getattr(wp, "IsDisposed", False):
      return wp.get_bbox_6()
    return [-60.0, -42.0, 0.0, 60.0, 42.0, 38.0]


class _NxLoadOptions:
  class LoadComponents:
    All = 0
    NoneOption = 1
    LastConfigured = 2
    Specifying = 3

  def __init__(self):
    self.ComponentsToLoad = self.LoadComponents.All

  def __setattr__(self, name, value):
    if name == "LoadComponents":
      raise AttributeError(
          "'NXOpen.LoadOptions' object attribute 'LoadComponents' is read-only"
      )
    super().__setattr__(name, value)


class _NxUfDisp:
  class ImageFormat:
    Png = 0
    Jpeg = 1
    Bmp = 2

  class BackgroundColor:
    Original = 0
    White = 1

  def __init__(self, session):
    self._session = session

  def Refresh(self) -> None:
    return None

  def RegenerateDisplay(self) -> None:
    return None

  def CreateImage(self, *_args, **_kwargs) -> None:
    raise RuntimeError("The image file could not be created.")


class _NxUfSession:
  def __init__(self, session):
    self.Modl = _NxUfModl(session)
    self.ModlGeneral = _NxUfModl(session)
    self.Disp = _NxUfDisp(session)


class _NxHybridKernelSession:
  class MarkVisibility:
    Visible = 0
    Invisible = 1

  def __init__(self):
    self._undo_marks = []
    self._next_mark_id = 1
    self._invalidated_undo_marks = set()
    self.Parts = _NxPartsCollection(self)
    self.DexManager = _NxDexManager(self)
    self.UpdateManager = _NxUpdateManager(self)
    self.uf_session = _NxUfSession(self)
    self.active_application = "UG_APP_MODELING"
    self._ui = _NxUiStub()

  def _invalidate_all_undo_marks(self) -> None:
    for m in self._undo_marks:
      self._invalidated_undo_marks.add(m["id"])
    self._undo_marks.clear()

  def ApplicationSwitchImmediate(self, app_name: str) -> None:
    self.active_application = str(app_name or "UG_APP_MODELING")

  def SetUndoMark(self, visibility=0, name: str = "GemCAD Action") -> int:
    mid = self._next_mark_id
    self._next_mark_id += 1
    self._undo_marks.append({"id": mid, "visibility": visibility, "name": str(name)})
    return mid

  def DoesUndoMarkExist(self, mark_id: int, mark_name) -> bool:
    for m in self._undo_marks:
      if m["id"] == mark_id:
        if mark_name and m["name"] != str(mark_name):
          continue
        return True
    return False

  def DeleteUndoMark(self, mark_id: int, _name=None) -> None:
    self._undo_marks = [m for m in self._undo_marks if m["id"] != mark_id]

  def UndoToLastVisibleMark(self) -> None:
    if self._undo_marks:
      self._undo_marks.pop()


_NX_KERNEL = _NxHybridKernelSession()


def _install_nxopen_hybrid_modules():
  nx_mod = py_types.ModuleType("NXOpen")
  uf_mod = py_types.ModuleType("NXOpen.UF")
  asm_mod = py_types.ModuleType("NXOpen.Assemblies")
  geom_mod = py_types.ModuleType("NXOpen.GeometricUtilities")

  class _SessionAccessor:
    MarkVisibility = _NxHybridKernelSession.MarkVisibility

    @classmethod
    def GetSession(cls):
      return _NX_KERNEL

  class _UIAccessor:
    @classmethod
    def GetUI(cls):
      return _NX_KERNEL._ui

  class _ViewAccessor:
    class Canned:
      Isometric = "Isometric"
      Top = "Top"
      Front = "Front"
      Right = "Right"

    class ScaleAdjustment:
      Fit = "Fit"

  class _BasePartStub:
    class SaveComponents:
      TrueValue = True
      FalseValue = False

    class CloseAfterSave:
      TrueValue = True
      FalseValue = False

    class CloseWholeTree:
      TrueValue = True
      FalseValue = False

    class CloseModified:
      CloseModified = 1
      DontCloseModified = 2

    class Units:
      Millimeters = 1
      Inches = 2

  class _UFSessionAccessor:
    @classmethod
    def GetUFSession(cls):
      return _NX_KERNEL.uf_session

  class _ComponentAssemblyStub:
    def AddComponent(self, *args):
      if len(args) not in (6, 7):
        raise TypeError("No overload matches these arguments.")
      return {"part": args[0], "name": args[2]}, None

  feat_mod = py_types.ModuleType("NXOpen.Features")
  feat_mod.Feature = type("Feature", (), {"Null": None})
  feat_mod.FeatureCollection = _NxFeatureCollection
  asm_mod.ComponentAssembly = _ComponentAssemblyStub
  asm_mod.Component = type("Component", (), {"Null": None})
  geom_mod.BooleanOperation = type(
      "BooleanOperation",
      (),
      {"BooleanType": type("BooleanType", (), {"Create": 0, "Unite": 1, "Subtract": 2})},
  )
  nx_mod.Session = _SessionAccessor
  nx_mod.UI = _UIAccessor
  nx_mod.View = _ViewAccessor
  nx_mod.BasePart = _BasePartStub
  nx_mod.LoadOptions = _NxLoadOptions
  nx_mod.Point3d = _NxPoint3d
  nx_mod.Matrix3x3 = _NxMatrix3x3
  nx_mod.StepCreator = _NxStepCreator
  nx_mod.STLCreator = _NxStlCreator
  nx_mod.Features = feat_mod
  nx_mod.Assemblies = asm_mod
  nx_mod.GeometricUtilities = geom_mod
  uf_mod.UFSession = _UFSessionAccessor
  nx_mod.UF = uf_mod
  sys.modules["NXOpen"] = nx_mod
  sys.modules["NXOpen.Features"] = feat_mod
  sys.modules["NXOpen.UF"] = uf_mod
  sys.modules["NXOpen.Assemblies"] = asm_mod
  sys.modules["NXOpen.GeometricUtilities"] = geom_mod
  return nx_mod


def _enrich_daemon_nxopen_error(exc: BaseException, tb_text: str = "", user_src: str = "") -> str:
  return _daemon_enrich_nxopen_error(exc, tb_text, user_src)


class _DaemonNx2412CompatTransformer(ast.NodeTransformer):
  def __init__(self) -> None:
    super().__init__()
    self.changed = False
    self.replacements: list[tuple[ast.AST, ast.AST]] = []

  def _record(self, orig_node: ast.AST, new_node: ast.AST) -> ast.AST:
    self.changed = True
    copied = ast.copy_location(new_node, orig_node)
    self.replacements.append((orig_node, copied))
    return copied

  def visit_Call(self, node: ast.Call) -> ast.AST:
    node.args = [self.visit(a) for a in node.args]
    node.keywords = [self.visit(k) for k in node.keywords]
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "AskBoundingBox"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "Modl"
    ):
      modl_expr = self.visit(func.value)
      return self._record(
          node,
          ast.Call(
              func=ast.Name(
                  id="_gemcad_safe_ask_bounding_box", ctx=ast.Load()
              ),
              args=[modl_expr] + list(node.args),
              keywords=list(node.keywords),
          ),
      )
    node.func = self.visit(func)
    return node

  def visit_Assign(self, node: ast.Assign) -> ast.AST:
    node.value = self.visit(node.value)
    if (
        len(node.targets) == 1
        and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == "LoadComponents"
    ):
      target_obj = self.visit(node.targets[0].value)
      return self._record(
          node,
          ast.Expr(
              value=ast.Call(
                  func=ast.Name(
                      id="_gemcad_set_load_components", ctx=ast.Load()
                  ),
                  args=[target_obj, node.value],
                  keywords=[],
              )
          ),
      )
    node.targets = [self.visit(t) for t in node.targets]
    return node

  def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
    node.value = self.visit(node.value)
    if isinstance(node.ctx, ast.Load):
      if (
          node.attr == "BaseFeatures"
          and isinstance(node.value, ast.Attribute)
          and node.value.attr == "Features"
      ):
        return self._record(
            node,
            ast.Call(
                func=ast.Name(
                    id="_gemcad_iter_base_features", ctx=ast.Load()
                ),
                args=[node.value],
                keywords=[],
            ),
        )
      if (
          node.attr == "AskBoundingBox"
          and isinstance(node.value, ast.Attribute)
          and node.value.attr == "Modl"
      ):
        return self._record(
            node,
            ast.Call(
                func=ast.Name(
                    id="_gemcad_get_ask_bounding_box", ctx=ast.Load()
                ),
                args=[node.value],
                keywords=[],
            ),
        )
    return node


def _daemon_has_close_all(src_code: str) -> bool:
  if not src_code or "CloseAll" not in src_code:
    return False
  try:
    tree = ast.parse(src_code)
  except SyntaxError:
    return False
  for node in ast.walk(tree):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "CloseAll"
    ):
      return True
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Load)
        and node.attr == "CloseAll"
    ):
      return True
  return False


def _daemon_rewrite_nx2412_compat(
    src_code: str, filename: str = "<nxopen_hybrid_journal>"
) -> str:
  if not src_code or (
      "AskBoundingBox" not in src_code
      and "BaseFeatures" not in src_code
      and "LoadComponents" not in src_code
  ):
    return src_code
  try:
    tree = ast.parse(src_code, filename=filename)
  except SyntaxError:
    return src_code
  transformer = _DaemonNx2412CompatTransformer()
  new_tree = transformer.visit(tree)
  if not transformer.changed:
    return src_code
  ast.fix_missing_locations(new_tree)
  try:
    raw_bytes = src_code.encode("utf-8")
    line_starts = [0]
    for line_b in raw_bytes.splitlines(keepends=True):
      line_starts.append(line_starts[-1] + len(line_b))
    span_edits = []
    spans_ok = bool(transformer.replacements)
    for orig_n, new_n in transformer.replacements:
      if (
          getattr(orig_n, "lineno", None) is None
          or getattr(orig_n, "col_offset", None) is None
          or getattr(orig_n, "end_lineno", None) is None
          or getattr(orig_n, "end_col_offset", None) is None
          or orig_n.lineno != orig_n.end_lineno
      ):
        spans_ok = False
        break
      start_b = line_starts[orig_n.lineno - 1] + orig_n.col_offset
      end_b = line_starts[orig_n.end_lineno - 1] + orig_n.end_col_offset
      repl_s = ast.unparse(new_n)
      if chr(10) in repl_s or start_b < 0 or end_b < start_b:
        spans_ok = False
        break
      span_edits.append((start_b, end_b, repl_s.encode("utf-8")))
    if spans_ok:
      # Keep outermost non-overlapping spans (larger span wins if nested).
      span_edits.sort(key=lambda item: (item[0], -item[1]))
      filtered = []
      max_end = -1
      for st, en, rep in span_edits:
        if st < max_end:
          continue
        filtered.append((st, en, rep))
        max_end = en
      buf = bytearray(raw_bytes)
      for st, en, rep in reversed(filtered):
        buf[st:en] = rep
      candidate = buf.decode("utf-8")
      compile(candidate, filename, "exec")
      return candidate
  except Exception:
    pass
  try:
    candidate = ast.unparse(new_tree)
    compile(candidate, filename, "exec")
    return candidate
  except Exception:
    return src_code


def _daemon_safe_ask_bounding_box(modl_obj, *args, **kwargs):
  fn = getattr(modl_obj, "AskBoundingBox", None)
  if callable(fn):
    try:
      return fn(*args, **kwargs)
    except TypeError:
      if not args and "object_tag" in kwargs and len(kwargs) == 1:
        return fn(kwargs["object_tag"])
      raise
  mg = getattr(_NX_KERNEL.uf_session, "ModlGeneral", None)
  if mg is not None and hasattr(mg, "AskBoundingBox"):
    try:
      return mg.AskBoundingBox(*args, **kwargs)
    except TypeError:
      if not args and "object_tag" in kwargs and len(kwargs) == 1:
        return mg.AskBoundingBox(kwargs["object_tag"])
      raise
  raise AttributeError(
      "NXOpen.UF.Modl object has no attribute 'AskBoundingBox'"
  )


def _daemon_get_ask_bounding_box(modl_obj):
  return lambda *args, **kwargs: _daemon_safe_ask_bounding_box(
      modl_obj, *args, **kwargs
  )


def _daemon_iter_base_features(features_obj):
  bf = getattr(features_obj, "BaseFeatures", None)
  if bf is not None:
    return bf
  return list(features_obj)


def _daemon_set_load_components(obj, val):
  if hasattr(obj, "ComponentsToLoad"):
    setattr(obj, "ComponentsToLoad", val)
    return
  setattr(obj, "LoadComponents", val)


def _execute_journal_hybrid(
    journal_code: str,
    work_dir: str,
    undo_label: str = "GemCAD: NXOpen Action",
) -> dict:
  os.makedirs(work_dir, exist_ok=True)
  nx_mod = _install_nxopen_hybrid_modules()
  if not hasattr(_NxFeatureCollection, "BaseFeatures"):
    try:
      setattr(_NxFeatureCollection, "BaseFeatures", property(lambda self: list(self)))
    except Exception:
      pass
  if not hasattr(_NX_KERNEL.uf_session.Modl, "AskBoundingBox") and hasattr(
      _NX_KERNEL.uf_session, "ModlGeneral"
  ):
    try:
      setattr(
          _NX_KERNEL.uf_session.Modl,
          "AskBoundingBox",
          _NX_KERNEL.uf_session.ModlGeneral.AskBoundingBox,
      )
    except Exception:
      pass
  if hasattr(nx_mod, "UF") and not hasattr(nx_mod.UF, "UFDisp"):
    try:
      setattr(nx_mod.UF, "UFDisp", _NX_KERNEL.uf_session.Disp)
    except Exception:
      pass

  t0 = time.monotonic()
  has_close_all = _daemon_has_close_all(journal_code)
  with _STATE_LOCK:
    cur_p = str(
        _STATE.get("headless_sandbox_last_part")
        or _STATE.get("active_part_path")
        or os.path.join(work_dir, "nx_workspace_model.prt")
    )
  if not has_close_all:
    _NX_KERNEL.Parts.OpenBaseDisplay(cur_p)
  undo_mark = (
      None
      if has_close_all
      else _NX_KERNEL.SetUndoMark(
          _NxHybridKernelSession.MarkVisibility.Visible,
          undo_label or "GemCAD: NXOpen Action",
      )
  )
  exec_src = _daemon_rewrite_nx2412_compat(
      journal_code, filename="<nxopen_hybrid_journal>"
  )

  _safe_helpers_ns = {"NXOpen": nx_mod, "os": os, "math": math}
  exec(
      compile(_NX_SAFE_HELPERS_SOURCE, "<gemcad_nx_safe_helpers>", "exec"),
      _safe_helpers_ns,
      _safe_helpers_ns,
  )
  _uf_compat = _safe_helpers_ns["_install_nx2412_compat_shims"](
      nx_mod, _NX_KERNEL.uf_session
  )

  def _daemon_is_readonly_or_tc(path_str: str) -> bool:
    p = str(path_str or "").strip()
    if not p:
      return False
    low = p.replace("/", "\\").lower()
    if (
        p.upper().startswith(("@DB", "%UGMGR"))
        or "\\fcccache\\" in low
        or "\\tc_cache\\" in low
    ):
      return True
    if (
        "/" in p
        and "\\" not in p
        and ":" not in p
        and not p.startswith("/")
        and not p.lower().endswith(".prt")
        and not os.path.exists(p)
    ):
      return True
    if os.path.exists(p) and not os.access(p, os.W_OK):
      return True
    return False

  result = {}
  ns = {
      "NXOpen": nx_mod,
      "session": _NX_KERNEL,
      "work_dir": work_dir,
      "active_part_path": cur_p,
      "nx_create_plane": _safe_helpers_ns["nx_create_plane"],
      "nx_create_cylinder": _safe_helpers_ns["nx_create_cylinder"],
      "nx_create_block": _safe_helpers_ns["nx_create_block"],
      "nx_boolean": _safe_helpers_ns["nx_boolean"],
      "nx_save_part_as": _safe_helpers_ns["nx_save_part_as"],
      "nx_ask_min_dist": _safe_helpers_ns["nx_ask_min_dist"],
      "nx_enum_val": _safe_helpers_ns["nx_enum_val"],
      "_install_nx2412_compat_shims": _safe_helpers_ns[
          "_install_nx2412_compat_shims"
      ],
      "uf_compat": _uf_compat,
      "nx_uf": _uf_compat,
      "_gemcad_ensure_solid_body": lambda _s: None,
      "_gemcad_is_readonly_or_tc": _daemon_is_readonly_or_tc,
      "_gemcad_safe_ask_bounding_box": _daemon_safe_ask_bounding_box,
      "_gemcad_get_ask_bounding_box": _daemon_get_ask_bounding_box,
      "_gemcad_iter_base_features": _daemon_iter_base_features,
      "_gemcad_set_load_components": _daemon_set_load_components,
      "result": result,
      "RESULT": result,
  }
  def _clear_hybrid_abort_flag() -> None:
    try:
      abort_mod = getattr(_NX_KERNEL.uf_session, "Abort", None)
      clear_fn = getattr(abort_mod, "ClearAbort", None)
      if callable(clear_fn):
        clear_fn()
    except Exception:
      pass

  _clear_hybrid_abort_flag()
  try:
    exec(compile(exec_src, "<nxopen_hybrid_journal>", "exec"), ns, ns)
  except Exception as exc:
    _rt_info = _run_nx_daemon_runtime_introspection(exc, ns, exec_src)
    _clear_hybrid_abort_flag()
    tb_txt = traceback.format_exc()
    wrapped = type(exc)(_enrich_daemon_nxopen_error(exc, tb_txt, journal_code))
    if _rt_info:
      setattr(wrapped, "_gemcad_runtime_introspection", _rt_info)
    raise wrapped from exc
  wp_after = _NX_KERNEL.Parts.Work
  if (
      undo_mark is not None
      and not has_close_all
      and wp_after is not None
      and not getattr(wp_after, "IsDisposed", False)
      and _NX_KERNEL.DoesUndoMarkExist(
          undo_mark, undo_label or "GemCAD: NXOpen Action"
      )
  ):
    _NX_KERNEL.UpdateManager.DoUpdate(undo_mark)
  out_res = ns.get("result", result)
  if isinstance(ns.get("RESULT"), dict) and ns["RESULT"] is not out_res:
    if isinstance(out_res, dict):
      out_res.update(ns["RESULT"])
    else:
      out_res = ns["RESULT"]
  if (
      isinstance(out_res, dict)
      and wp_after is not None
      and not getattr(wp_after, "IsDisposed", False)
  ):
    out_res.setdefault("saved_part_path", wp_after.FullPath)
    out_res.setdefault("undo_mark_label", undo_label or "GemCAD: NXOpen Action")
    if undo_mark is not None:
      out_res.setdefault("undo_mark_id", undo_mark)
  return {
      "status": "ok",
      "ok": True,
      "exit_code": 0,
      "execution_engine": "nx_hybrid_parasolid_kernel",
      "elapsed_s": round(time.monotonic() - t0, 3),
      "undo_mark_label": undo_label or "GemCAD: NXOpen Action",
      "result": out_res,
  }


def _fast_nx_license_tcp_preflight(
    timeout_s: float = DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S,
    *,
    env: Mapping[str, str] | None = None,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    has_live_session: bool = False,
    probe_fn: Any = None,
    now_fn: Any = None,
) -> dict:
  """Bounded `<1.5s` parallel TCP preflight before launching NX `run_journal.exe`.

  Delegates discovery, `.lic` `SERVER` parsing, nodelocked fail-open, TTL
  caching (45s positive / 3s negative), and bounded parallel TCP probing to
  `license_preflight`, while gating corporate DSPA endpoints strictly on
  internal mode and preserving backward-compatible
  `needs_dspa_vpn_tunnel_reconnect`
  telemetry alongside canonical `error_code="license_unreachable"`.
  """
  global _LAST_NX_PREFLIGHT_UNREACHABLE_TS
  eff_env = os.environ if env is None else env
  eff_to = max(0.05, min(5.0, float(timeout_s)))
  is_ext = _is_nx_external_mode(env=eff_env)

  if license_preflight is not None:
    spec = license_preflight.LicensePreflightSpec(
        suite="nx",
        env_vars=(
            _NX_LICENSE_ENV_VARS if is_ext else _NX_INTERNAL_LICENSE_ENV_VARS
        ),
        default_port=_NX_LICENSE_DEFAULT_PORT,
        default_endpoints=(),
        allow_default_endpoints_when_unconfigured=False,
        timeout_s=eff_to,
        skip_env_var="GEMCAD_SKIP_NX_LICENSE_PREFLIGHT",
    )
    discovered = license_preflight.discover_license_endpoints(
        spec=spec,
        env=eff_env,
        is_windows=(os.name == "nt"),
    )
    # Non-NX corporate license hosts (e.g. CLH) must not mask a missing NX
    # license server in internal mode.
    non_serving_hosts = _resolve_nx_non_serving_clh_hosts(env=eff_env)
    nx_endpoints = [
        (h, p)
        for h, p in discovered.endpoints
        if h.lower() not in non_serving_hosts
    ]
    used_defaults = False
    if (
        not nx_endpoints
        and not discovered.has_nodelocked_or_local_file
        and not is_ext
    ):
      corp_defaults = _resolve_nx_corp_default_endpoints(env=eff_env)
      if corp_defaults:
        nx_endpoints = list(corp_defaults)
        used_defaults = True

    tcp_monkeypatched = (
        probe_fn is None and _can_connect_tcp is not _ORIG_CAN_CONNECT_TCP
    )
    eff_probe_fn = _can_connect_tcp if tcp_monkeypatched else probe_fn
    custom_probe_no_clock = callable(eff_probe_fn) and now_fn is None
    wrapped_probe = (
        (lambda h, p, _rem, _fn=eff_probe_fn, _to=eff_to: bool(_fn(h, p, _to)))
        if callable(eff_probe_fn)
        else None
    )
    pf = license_preflight.check_license_endpoints_reachable(
        nx_endpoints,
        suite="nx",
        timeout_s=eff_to,
        positive_ttl_s=0.0 if custom_probe_no_clock else 45.0,
        negative_ttl_s=0.0 if custom_probe_no_clock else 3.0,
        force_refresh=bool(force_refresh or custom_probe_no_clock),
        allow_in_tests=bool(
            allow_in_tests or probe_fn is not None or tcp_monkeypatched
        ),
        has_live_session=has_live_session,
        has_nodelocked_or_local_file=discovered.has_nodelocked_or_local_file,
        skip_env_var="GEMCAD_SKIP_NX_LICENSE_PREFLIGHT",
        env=eff_env,
        probe_fn=wrapped_probe,
        now_fn=now_fn,
    )
    any_up = bool(pf.get("ok", True))
    results = dict(pf.get("probe_results") or {})
    checked_eps = list(pf.get("checked_endpoints") or [])
    elapsed_ms = float(pf.get("elapsed_ms") or 0.0)
    elapsed_s = round(elapsed_ms / 1000.0, 3)
    dspa_up = bool(results.get("127.0.0.1:28000", False))
    corp_ep_keys = (
        frozenset()
        if is_ext
        else frozenset({
            "127.0.0.1:28000",
            *(
                f"{h}:{p}"
                for h, p in _resolve_nx_corp_default_endpoints(env=eff_env)
            ),
        })
    )
    is_dspa_target = used_defaults or any(
        str(ep) in corp_ep_keys or "127.0.0.1:28000" in str(ep)
        for ep in checked_eps
    )
    needs_dspa = (not any_up) and (not is_ext) and is_dspa_target
    if not any_up:
      _LAST_NX_PREFLIGHT_UNREACHABLE_TS = time.monotonic()
    out: dict[str, Any] = {
        "status": str(pf.get("status") or ("ok" if any_up else "error")),
        "ok": any_up,
        "reachable": any_up,
        "suite": "nx",
        "checked_endpoints": checked_eps,
        "license_endpoints_checked": list(checked_eps),
        "elapsed_ms": round(elapsed_ms, 2),
        "elapsed_s": elapsed_s,
        "cache_hit": bool(pf.get("cache_hit", False)),
        "sources": list(discovered.sources),
        "used_defaults": used_defaults,
        "dspa_tcp_reachable": dspa_up,
        "needs_dspa_vpn_tunnel_reconnect": needs_dspa,
        "tcp_probes": results,
        "powershell_remediation_command": (
            DSPA_VPN_TUNNEL_REMEDIATION_PS if needs_dspa else ""
        ),
    }
    if pf.get("skipped_reason"):
      out["skipped_reason"] = pf["skipped_reason"]
    if pf.get("reachable_endpoint"):
      out["reachable_endpoint"] = pf["reachable_endpoint"]
    if not any_up:
      out["error_code"] = license_preflight.ERROR_CODE_LICENSE_UNREACHABLE
      out["error"] = str(pf.get("error") or "")
      out["remediation"] = str(pf.get("remediation") or "")
    return out

  # Fail-open fallback when license_preflight.py is unavailable.
  return {
      "status": "skipped",
      "ok": True,
      "reachable": True,
      "suite": "nx",
      "skipped_reason": "license_preflight_unavailable",
      "checked_endpoints": [],
      "license_endpoints_checked": [],
      "elapsed_ms": 0.0,
      "elapsed_s": 0.0,
      "cache_hit": False,
      "dspa_tcp_reachable": False,
      "needs_dspa_vpn_tunnel_reconnect": False,
      "tcp_probes": {},
      "powershell_remediation_command": "",
  }


def _execute_journal(
    journal_code: str,
    work_dir: str,
    *,
    undo_label: str = "GemCAD: NXOpen Action",
    prefer_live_ugraf: bool = False,
    use_warm_headless: bool = True,
    timeout_s: float | None = None,
    restore_ui_state: bool = False,
    require_live_ugraf: bool = False,
    active_part_path: str = "",
    preferred_pid: int = 0,
    target_pid: int = 0,
) -> dict:
  norm_timeout_s = _normalize_optional_timeout(timeout_s)
  live_err_info = None
  if prefer_live_ugraf and _is_windows_runtime():
    if use_warm_headless and not require_live_ugraf:
      live_cap_s = _resolve_env_positive_float(
          "GEMCAD_NX_LIVE_FALLBACK_TIMEOUT_S",
          DEFAULT_NX_LIVE_FALLBACK_TIMEOUT_S,
          minimum_s=5.0,
      )
      live_timeout_s = (
          min(norm_timeout_s, live_cap_s)
          if norm_timeout_s is not None
          else live_cap_s
      )
    else:
      live_timeout_s = norm_timeout_s
    with _STATE_LOCK:
      _cgm_target_p = str(
          active_part_path or _STATE.get("active_part_path") or ""
      ).strip()
    _allow_sandbox_cgm_yes = bool(
        not require_live_ugraf
        and _is_gemcad_sandbox_part_path(_cgm_target_p)
    )
    live_res = _execute_in_live_ugraf(
        journal_code,
        work_dir,
        undo_label=undo_label or "GemCAD: Live UI Action",
        fit_view=(not bool(restore_ui_state)),
        timeout_s=live_timeout_s,
        restore_ui_state=bool(restore_ui_state),
        **({"allow_sandbox_cgm_yes": True} if _allow_sandbox_cgm_yes else {}),
        **({"preferred_pid": int(preferred_pid)} if int(preferred_pid or 0) > 0 else {}),
        **({"target_pid": int(target_pid)} if int(target_pid or 0) > 0 else {}),
    )
    if isinstance(live_res, dict) and live_res.get("ok"):
      return live_res
    if (
        isinstance(live_res, dict)
        and live_res.get("reason") == "nx_modal_dialog_timeout"
    ):
      return live_res
    if (
        isinstance(live_res, dict)
        and live_res.get("reason") == "bridge_on_isolated_desktop"
    ):
      return {
          **live_res,
          "status": "error",
          "ok": False,
          "exit_code": int(live_res.get("exit_code") or 1),
          "execution_engine": "nx_in_process_live_ugraf",
          "live_in_process": False,
      }
    if isinstance(live_res, dict) and (
        bool(live_res.get("user_script_error"))
        or live_res.get("reason") in ("live_wrapper_error", "user_script_error")
    ):
      err_details = (
          live_res.get("details")
          if isinstance(live_res.get("details"), dict)
          else {}
      )
      err_tb = str(
          live_res.get("traceback") or err_details.get("traceback") or ""
      )
      raw_err = str(
          live_res.get("error")
          or err_details.get("error")
          or live_res.get("reason")
          or "live_wrapper_error"
      ).strip()
      enriched_err = _daemon_enrich_nxopen_error(raw_err, err_tb, journal_code)
      err_out = {
          **live_res,
          "status": "error",
          "ok": False,
          "exit_code": int(live_res.get("exit_code") or 1),
          "execution_engine": str(
              live_res.get("execution_engine") or "nx_in_process_live_ugraf"
          ),
          "live_in_process": True,
          "user_script_error": True,
          "error": enriched_err,
      }
      if err_tb:
        err_out["traceback"] = err_tb
      if not err_out.get("runtime_introspection"):
        _live_det = live_res.get("details")
        if isinstance(_live_det, dict) and isinstance(
            _live_det.get("runtime_introspection"), dict
        ):
          err_out["runtime_introspection"] = _live_det["runtime_introspection"]
      return err_out
    with _STATE_LOCK:
      eff_part_chk = str(
          active_part_path or _STATE.get("active_part_path") or ""
      ).strip()
    has_local_prt = bool(
        eff_part_chk
        and not _is_teamcenter_part_ref(eff_part_chk)
        and os.path.isfile(eff_part_chk)
    )
    nx_wins_chk = _fast_find_nx_windows()
    is_tc_live = _is_live_teamcenter_session_active(
        nx_wins=nx_wins_chk, active_part_path=eff_part_chk
    )
    live_reason_chk = (
        str(live_res.get("reason") or "").strip()
        if isinstance(live_res, dict)
        else ""
    )
    live_session_blocked_without_local_prt = (
        not has_local_prt
        and bool(nx_wins_chk)
        and live_reason_chk in _LIVE_SESSION_BLOCKED_WITHOUT_LOCAL_PRT_REASONS
    )
    if (
        require_live_ugraf
        or (is_tc_live and not has_local_prt)
        or live_session_blocked_without_local_prt
    ):
      blk_titles = list(
          (live_res.get("blocking_window_titles") or [])
          if isinstance(live_res, dict)
          else []
      )
      if not blk_titles and nx_wins_chk:
        blk_titles = _list_blocking_nx_dialog_titles()
      return _build_live_ugraf_busy_or_modal_blocked_error(
          live_res if isinstance(live_res, dict) else {},
          blocking_titles=blk_titles,
          is_teamcenter=is_tc_live,
          attach_live_requested=require_live_ugraf,
      )
    if isinstance(live_res, dict):
      live_err_info = {
          "reason": str(live_res.get("reason") or ""),
          "error": str(live_res.get("error") or ""),
      }
      if live_res.get("blocking_window_titles"):
        live_err_info["blocking_window_titles"] = list(
            live_res.get("blocking_window_titles") or []
        )
      if live_res.get("blocking_dialogs"):
        live_err_info["blocking_dialogs"] = list(
            live_res.get("blocking_dialogs") or []
        )

  os.environ.setdefault("UGS_LICENSE_BUNDLE", "NX91110;NX11110;NX93100")
  os.environ.setdefault("UGII_FLEX_BUNDLE", "NX91110;NX11110;NX93100")
  ugii = _discover_ugii_base_dir()
  _seed_nxwork_directory(ugii)
  rj_exe = os.path.join(ugii, "NXBIN", "run_journal.exe")
  if not os.path.isfile(rj_exe):
    err_detail = (
        f"Siemens NX native journal runner (`run_journal.exe`) was not found "
        f"(searched UGII_BASE_DIR={ugii!r}, expected {rj_exe!r})."
    )
    if live_err_info and live_err_info.get("error"):
      err_detail += f" Live ugraf.exe bridge error: {live_err_info['error']}"
    err_out = {
        "status": "error",
        "ok": False,
        "error_code": "nx_run_journal_unavailable",
        "exit_code": -1,
        "execution_engine": "nx_run_journal_live",
        "error": (
            f"{err_detail} Verify Siemens NX is installed and UGII_BASE_DIR "
            "points to the NX root containing NXBIN\\run_journal.exe, or "
            "launch Siemens NX (`ugraf.exe`) with the GemCAD live bridge."
        ),
        "remediation": [
            "Verify Siemens NX is installed and UGII_BASE_DIR contains NXBIN\\run_journal.exe.",
            "Ensure DSPA VpnTunnel license tunnel (`28000@localhost`) is connected if running headless.",
            "Or open the target .prt in interactive Siemens NX (`ugraf.exe`) for live bridge execution.",
        ],
    }
    if live_err_info:
      err_out["live_ugraf_fallback_error"] = live_err_info
    return err_out
  warm_already_alive = (
      use_warm_headless
      and _is_windows_runtime()
      and _probe_warm_headless_nx(timeout_s=0.25) is not None
  )
  if (
      _is_windows_runtime()
      and not warm_already_alive
      and os.environ.get("GEMCAD_SKIP_NX_LICENSE_PREFLIGHT", "") != "1"
  ):
    lic_pre = _fast_nx_license_tcp_preflight(
        timeout_s=DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S,
    )
    if not lic_pre.get("reachable"):
      checked_eps = list(lic_pre.get("checked_endpoints") or [])
      elapsed_ms = float(lic_pre.get("elapsed_ms") or 0.0)
      elapsed_s = float(lic_pre.get("elapsed_s") or 0.0)
      is_ext_j = _is_nx_external_mode()
      corp_ep_keys_j = (
          frozenset()
          if is_ext_j
          else frozenset({
              "127.0.0.1:28000",
              *(f"{h}:{p}" for h, p in _resolve_nx_corp_default_endpoints()),
          })
      )
      use_dspa_vpn_tunnel = (not is_ext_j) and (
          bool(lic_pre.get("used_defaults"))
          or bool(lic_pre.get("needs_dspa_vpn_tunnel_reconnect"))
          or any(
              str(ep) in corp_ep_keys_j or "127.0.0.1:28000" in str(ep)
              for ep in checked_eps
          )
      )
      if not use_dspa_vpn_tunnel:
        return {
            "status": "error",
            "ok": False,
            "reachable": False,
            "error_code": "license_unreachable",
            "suite": "nx",
            "exit_code": -2,
            "execution_engine": "nx_license_preflight",
            "checked_endpoints": checked_eps,
            "license_endpoints_checked": list(checked_eps),
            "elapsed_ms": round(elapsed_ms, 2),
            "elapsed_s": elapsed_s,
            "tcp_probes": lic_pre.get("tcp_probes", {}),
            "error": str(
                lic_pre.get("error")
                or (
                    "Siemens NX license preflight failed in"
                    f" {elapsed_s:.2f}s: configured license server(s)"
                    " unreachable over TCP."
                )
            ),
            "remediation": str(
                lic_pre.get("remediation")
                or (
                    "Verify VPN / network connectivity to the configured"
                    " Siemens NX license server (`SPLM_LICENSE_SERVER` /"
                    " `SALT_LICENSE_SERVER` / `UGS_LICENSE_SERVER` /"
                    " `UGSLMD_LICENSE_FILE` / `LM_LICENSE_FILE`)."
                )
            ),
        }
      dspa_rem = {
          "dspa_license_server": "28000@localhost",
          "dspa_tcp_reachable": False,
          "vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
          "vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
          "needs_dspa_vpn_tunnel_reconnect": True,
          "powershell_remediation_command": DSPA_VPN_TUNNEL_REMEDIATION_PS,
          "powershell_paste_warning": DSPA_VPN_TUNNEL_PASTE_WARNING,
      }
      return {
          "status": "needs_dspa_vpn_tunnel_reconnect",
          "ok": False,
          "reachable": False,
          "error_code": "license_unreachable",
          "suite": "nx",
          "exit_code": -2,
          "execution_engine": "nx_license_preflight",
          "checked_endpoints": checked_eps,
          "license_endpoints_checked": list(checked_eps),
          "elapsed_ms": round(elapsed_ms, 2),
          "elapsed_s": elapsed_s,
          "dspa_tcp_reachable": False,
          "needs_dspa_vpn_tunnel_reconnect": True,
          "dspa_vpn_tunnel_remediation": dspa_rem,
          "tcp_probes": lic_pre.get("tcp_probes", {}),
          "powershell_remediation_command": DSPA_VPN_TUNNEL_REMEDIATION_PS,
          "remediation": (
              "Run this single-line PowerShell command on Windows to reconnect"
              f" VpnTunnel: {DSPA_VPN_TUNNEL_REMEDIATION_PS}"
          ),
          "error": (
              "Siemens NX license preflight failed in"
              f" {elapsed_s:.2f}s: the DSPA NX license"
              " server (`28000@localhost`, VpnTunnel `license_vpn`) is not"
              " reachable over TCP."
              " Skipped launching `run_journal.exe` to avoid a 60-118s license"
              " hang. Run this single-line PowerShell command on Windows to"
              f" reconnect VpnTunnel: {DSPA_VPN_TUNNEL_REMEDIATION_PS}"
          ),
      }
  if use_warm_headless and _is_windows_runtime():
    warm_res = _execute_in_warm_headless_nx(
        journal_code,
        work_dir,
        undo_label=undo_label or "GemCAD: NXOpen Action",
        timeout_s=norm_timeout_s,
    )
    if isinstance(warm_res, dict) and warm_res.get("ok"):
      return warm_res
    if (
        isinstance(warm_res, dict)
        and warm_res.get("reason") in _NX_WARM_TERMINAL_REASONS
    ):
      return warm_res
    if (
        isinstance(warm_res, dict)
        and warm_res.get("reason") == "warm_headless_script_error"
    ):
      err_details = (
          warm_res.get("details")
          if isinstance(warm_res.get("details"), dict)
          else {}
      )
      err_tb = str(
          warm_res.get("traceback") or err_details.get("traceback") or ""
      )
      raw_err = str(
          warm_res.get("error")
          or err_details.get("error")
          or "warm_headless_script_error"
      )
      out_warm_err = {
          "status": "error",
          "ok": False,
          "exit_code": 1,
          "execution_engine": "nx_warm_headless_worker",
          "user_script_error": True,
          "error": _daemon_enrich_nxopen_error(raw_err, err_tb, journal_code),
          "traceback": err_tb,
      }
      if isinstance(warm_res.get("result"), dict):
        out_warm_err["result"] = warm_res["result"]
      elif isinstance(err_details.get("result"), dict):
        out_warm_err["result"] = err_details["result"]
      _warm_rt = warm_res.get("runtime_introspection") or err_details.get(
          "runtime_introspection"
      )
      if isinstance(_warm_rt, dict) and _warm_rt:
        out_warm_err["runtime_introspection"] = _warm_rt
      return out_warm_err
  os.makedirs(work_dir, exist_ok=True)
  ts = int(time.time() * 1000)
  out_json = os.path.join(work_dir, f"nx_journal_out_{ts}.json")
  journal_py = os.path.join(work_dir, f"nx_journal_{ts}.py")

  with _STATE_LOCK:
    cur_p = str(
        _STATE.get("headless_sandbox_last_part")
        or _STATE.get("active_part_path")
        or ""
    )
  eff_undo_lbl = undo_label or "GemCAD: NXOpen Action"
  wrapper = (
      "import ast, importlib, json, math, os, re, tempfile, threading, time,"
      " traceback, types\n"
      "import NXOpen\n"
      + _NX_SAFE_HELPERS_SOURCE
      + "\n"
      + _NX_ERROR_ENRICHER_SOURCE
      + "\n_GEMCAD_RUNTIME_INTROSPECT_SOURCE ="
      f" {_load_nx_runtime_introspect_source()!r}\n"
      + "def _gemcad_cold_runtime_introspect(exc, ns_dict, src_txt):\n"
      + "  try:\n"
      + "    if not _GEMCAD_RUNTIME_INTROSPECT_SOURCE:\n"
      + "      return None\n"
      + "    _mod = types.ModuleType('_gemcad_cold_runtime_introspect')\n"
      + "    exec(compile(_GEMCAD_RUNTIME_INTROSPECT_SOURCE,"
      " '<runtime_introspect>', 'exec'), _mod.__dict__)\n"
      + "    return _mod.introspect_python_exception(exc, engine='nx',"
      " version='NX2412', namespace=ns_dict, user_source=src_txt)\n"
      + "  except BaseException:\n"
      + "    return None\n"
      + _render_placeholder_template(
          _NX_COLD_JOURNAL_WRAPPER_TEMPLATE,
          {
              "__GEMCAD_COLD_WORK_DIR__": repr(work_dir),
              "__GEMCAD_COLD_ACTIVE_PART_PATH__": repr(cur_p),
              "__GEMCAD_COLD_OUT_JSON__": repr(out_json),
              "__GEMCAD_COLD_UNDO_LABEL__": repr(eff_undo_lbl),
              "__GEMCAD_COLD_USER_SRC_RAW__": repr(journal_code),
          },
      )
  )
  pathlib.Path(journal_py).write_text(wrapper, encoding="utf-8")

  env = _build_nx_env(ugii)
  t0 = time.monotonic()
  cold_stall_exc: _NxStallError | None = None
  try:
    proc = _run_cmd_as_client_user(
        [rj_exe, journal_py],
        cwd=work_dir,
        env=env,
        timeout_s=_resolve_bounded_nx_timeout(timeout_s),
        enable_stall_watchdog=True,
        watched_output_path=out_json,
    )
  except _NxStallError as stall_exc:
    cold_stall_exc = stall_exc
    proc = None
  except subprocess.TimeoutExpired:
    # _run_cmd_as_client_user already terminated only the exact spawned child
    # PID tree (/PID <pid> /T); never run a wildcard /IM taskkill that could
    # terminate a user-started or sibling NX session.
    proc = None
  elapsed = round(time.monotonic() - t0, 3)

  if cold_stall_exc is not None:
    stall_out: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "exit_code": -1,
        "execution_engine": "nx_run_journal_live",
        "reason": cold_stall_exc.reason,
        "error_code": cold_stall_exc.error_code,
        "stall_detected": True,
        "elapsed_s": elapsed,
        "error": cold_stall_exc.message,
        "liveness": cold_stall_exc.liveness,
        "remediation": (
            "The stuck Siemens NX run_journal.exe process tree was terminated"
            " fast instead of burning the full timeout. Resolve any blocking"
            " dialog or deadlocked operation and retry."
        ),
    }
    if cold_stall_exc.blocking_dialogs:
      stall_out["blocking_dialogs"] = cold_stall_exc.blocking_dialogs
    if cold_stall_exc.stdout:
      stall_out["stdout_tail"] = cold_stall_exc.stdout[-1600:]
    if cold_stall_exc.stderr:
      stall_out["stderr_tail"] = cold_stall_exc.stderr[-1200:]
    if live_err_info:
      stall_out["live_ugraf_fallback_error"] = live_err_info
    return stall_out

  parsed = {}
  if os.path.isfile(out_json):
    try:
      loaded_out = json.loads(
          pathlib.Path(out_json).read_text(encoding="utf-8", errors="replace")
      )
      if isinstance(loaded_out, dict):
        parsed = loaded_out
    except Exception:
      parsed = {}

  if proc is not None and proc.returncode == 0 and parsed.get("ok"):
    cold_inner = (
        parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
    )
    cold_script_err = _extract_nx_script_error(parsed, cold_inner)
    if cold_script_err:
      cold_tb = str(
          parsed.get("traceback") or cold_inner.get("traceback") or ""
      )
      cold_err_out = {
          **parsed,
          "status": "error",
          "ok": False,
          "exit_code": 1,
          "reason": "user_script_error",
          "user_script_error": True,
          "execution_engine": "nx_run_journal_live",
          "elapsed_s": elapsed,
          "stdout_tail": proc.stdout[-1600:],
          "stderr_tail": proc.stderr[-1200:],
          "error": _daemon_enrich_nxopen_error(
              cold_script_err, cold_tb, journal_code
          ),
      }
      if cold_tb:
        cold_err_out["traceback"] = cold_tb
      return cold_err_out
    return {
        "status": "ok",
        "ok": True,
        "exit_code": 0,
        "execution_engine": "nx_run_journal_live",
        "elapsed_s": elapsed,
        "stdout_tail": proc.stdout[-1600:],
        "stderr_tail": proc.stderr[-1200:],
        **parsed,
    }

  syslog_tail = ""
  if os.name == "nt":
    try:
      slogs = sorted(
          glob.glob(r"C:\cad_pool\tmp\*.syslog"),
          key=os.path.getmtime,
          reverse=True,
      )
      if slogs:
        syslog_tail = pathlib.Path(slogs[0]).read_text(
            encoding="utf-8", errors="replace"
        )[-1500:]
    except Exception:
      pass

  # Do NOT silently run the mock _NX_KERNEL fallback once real run_journal.exe
  # executed: surface the actual NXOpen / process error, traceback, and logs.
  parsed_err = str(parsed.get("error") or "").strip()
  parsed_tb = str(parsed.get("traceback") or "").strip()
  is_ctrl_c_exit = bool(
      proc is not None
      and not parsed_err
      and proc.returncode in _WIN_STATUS_CONTROL_C_EXIT_CODES
  )
  if proc is None:
    err_msg = f"Siemens NX run_journal.exe timed out after {elapsed:.1f}s"
  elif parsed_err:
    err_msg = parsed_err
  elif is_ctrl_c_exit:
    err_msg = (
        "Siemens NX run_journal.exe terminated with STATUS_CONTROL_C_EXIT"
        f" (0xC000013A, exit_code={proc.returncode}): Windows console control"
        " interrupt or host desktop/memory pressure killed the headless child"
        " process before the journal completed."
    )
  else:
    diag_lines = [
        ln.strip()
        for src_txt in (
            proc.stderr or "",
            proc.stdout or "",
            syslog_tail,
        )
        for ln in src_txt.splitlines()
        if ln.strip()
    ]
    if diag_lines:
      err_msg = (
          f"Siemens NX run_journal.exe failed (exit_code={proc.returncode}): "
          f"{diag_lines[-1]}"
      )
    else:
      err_msg = f"Siemens NX run_journal.exe failed with exit_code={proc.returncode}"

  err_out: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "exit_code": proc.returncode if proc is not None else -1,
      "execution_engine": "nx_run_journal_live",
      "elapsed_s": elapsed,
      "error": err_msg,
  }
  if is_ctrl_c_exit:
    err_out["error_code"] = "nx_console_interrupted"
    err_out["reason"] = "nx_console_interrupted"
    err_out["remediation"] = [
        (
            "Check available Windows RAM/pagefile and close unused heavy"
            " processes on the host workstation, then retry."
        ),
        (
            "If an interactive Siemens NX (`ugraf.exe`) session is open or"
            " preferred, attach to the live session (`prefer_live_ugraf=True`),"
            " or redeploy the Windows worker daemon so headless child processes"
            " launch with `CREATE_NO_WINDOW` console isolation."
        ),
    ]
  if parsed_tb:
    err_out["traceback"] = parsed_tb
  parsed_rt = parsed.get("runtime_introspection")
  if isinstance(parsed_rt, dict) and parsed_rt:
    err_out["runtime_introspection"] = parsed_rt
  if proc is not None:
    err_out["stdout_tail"] = proc.stdout[-1600:]
    err_out["stderr_tail"] = proc.stderr[-1200:]
  else:
    err_out["run_journal_timeout"] = True
  if syslog_tail:
    err_out["nx_syslog_tail"] = syslog_tail
  if live_err_info:
    err_out["live_ugraf_fallback_error"] = live_err_info
  return err_out


def _build_nx_optimize_expressions_journal(
    updates: dict,
    suppress_list: list,
    unsuppress_list: list,
    part_path: str = "",
    is_live_gui: bool = False,
    save_part: bool = False,
    density_kg_m3: float = 2700.0,
) -> str:
  raw_updates = (
      {str(k).strip(): v for k, v in updates.items() if str(k).strip()}
      if isinstance(updates, dict)
      else {}
  )
  sup_req = [str(x).strip() for x in (suppress_list or []) if str(x).strip()]
  unsup_req = [
      str(x).strip() for x in (unsuppress_list or []) if str(x).strip()
  ]
  eff_dens = float(density_kg_m3 or 2700.0)
  return _render_placeholder_template(
      _NX_OPTIMIZE_EXPRESSIONS_JOURNAL_TEMPLATE,
      {
          "__GEMCAD_OPT_PART_PATH__": repr(str(part_path or "")),
          "__GEMCAD_OPT_IS_LIVE__": repr(bool(is_live_gui)),
          "__GEMCAD_OPT_DO_SAVE__": repr(bool(save_part)),
          "__GEMCAD_OPT_DENS_KG_M3__": repr(eff_dens),
          "__GEMCAD_OPT_RAW_UPDATES__": repr(raw_updates),
          "__GEMCAD_OPT_SUP_REQ__": repr(sup_req),
          "__GEMCAD_OPT_UNSUP_REQ__": repr(unsup_req),
      },
  )


def _detach_live_session() -> dict:
  """Clears daemon-side live-session protection/pin state without closing NX."""
  with _STATE_LOCK:
    prev_part = str(_STATE.get("active_part_path") or "")
    prev_mode = str(_STATE.get("mode") or "")
    prev_protect = bool(_STATE.get("protect_user_session", False))
    prev_pid = int(_STATE.get("bound_ugraf_pid") or 0)
    _STATE["protect_user_session"] = False
    _STATE["mode"] = "headless_worker"
    _STATE["active_part_path"] = ""
    _STATE["bound_ugraf_pid"] = 0
    _STATE["last_known_live_part"] = ""
  return {
      "status": "ok",
      "detached": True,
      "worker_id": WORKER_ID,
      "protect_user_session": False,
      "mode": "headless_worker",
      "previous_active_part_path": prev_part,
      "previous_mode": prev_mode,
      "previous_protect_user_session": prev_protect,
      "previous_bound_pid": prev_pid,
  }


class _Handler(daemon_http_core.AuthenticatedDaemonHandler):
  _bind_all_hint = "--auth_token / GEMCAD_NX_DAEMON_TOKEN"
  _max_post_body_bytes = _MAX_POST_BODY_BYTES

  def _auth_settings(self) -> tuple[str, str]:
    return AUTH_TOKEN, BIND_HOST

  def _send_json(self, code: int, payload: Any) -> None:
    daemon_http_core.send_json(self, code, _sanitize_json_value(payload))

  def _read_json_post_body(self) -> dict[str, Any] | None:
    body, err = daemon_http_core.read_json_post_body(
        self, max_body_bytes=self._max_post_body_bytes
    )
    if err is not None:
      code, msg = err
      if code == 413:
        msg = f"{msg} (override via GEMCAD_NX_MAX_POST_BODY_BYTES)"
      self._send_json(code, {"status": "error", "error": msg})
      return None
    return body

  def _apply_authenticated_get_headers(self) -> str:
    try:
      _sync_guest_clock(int(self.headers.get("X-GemCad-Host-Utc", "0") or 0))
    except Exception:
      pass
    hdr_user = self.headers.get("X-GemCad-Client-User", "")
    if hdr_user:
      _apply_client_user(hdr_user)
    return hdr_user

  def do_GET(self):
    if self._reject_if_untrusted(is_post=False):
      return
    route_path = self.path.split("?", 1)[0]
    if route_path == "/health":
      # Strictly O(1) local health check: never run TCP SPLM license probes,
      # spawn vpn_tunnel.exe/lmutil.exe, sync guest clock, or mutate client user.
      ugii = _discover_ugii_base_dir()
      installed = os.path.isfile(os.path.join(ugii, r"NXBIN\run_journal.exe"))
      desk_info = _get_nx_desktop_session_info()
      health_authenticated = (
          not AUTH_TOKEN
          or daemon_http_core.validate_request(
              self.headers,
              self.path,
              auth_token=AUTH_TOKEN,
              is_post=False,
              bind_host=BIND_HOST,
              token_exempt_get_paths=(),
              bind_all_error_hint=self._bind_all_hint,
          )
          is None
      )
      if not health_authenticated:
        with _STATE_LOCK:
          busy_executing = bool(_STATE.get("busy_executing", False))
        self._send_json(
            200,
            {
                "status": "ok",
                "daemon_version": DAEMON_VERSION,
                "worker_id": WORKER_ID,
                "bridge_only": BRIDGE_ONLY,
                "installed": installed,
                "busy_executing": busy_executing,
                "desktop_isolated": bool(
                    desk_info.get("desktop_isolated", False)
                ),
                "in_active_desktop_session": bool(
                    desk_info.get("in_active_desktop_session", True)
                ),
            },
        )
        return
      ux_pref = _inspect_nx_ux_context(ugii)
      live_running = bool(ux_pref.get("live_ugraf_running"))
      live_part = (
          str(ux_pref.get("live_active_part") or "") if live_running else ""
      )
      with _STATE_LOCK:
        st = dict(_STATE)
      if isinstance(st.get("active_job_liveness"), dict):
        st["active_job_liveness"] = {
            k: v for k, v in st["active_job_liveness"].items() if k != "_token"
        }
      st["active_part_path"] = live_part
      st["live_active_part"] = live_part
      st["headless_sandbox_last_part"] = str(
          st.get("headless_sandbox_last_part") or ""
      )
      active_jid, active_elapsed = _get_active_nx_job_info()
      self._send_json(
          200,
          {
              "status": "ok",
              "daemon_version": DAEMON_VERSION,
              "worker_id": WORKER_ID,
              "bridge_only": BRIDGE_ONLY,
              "installed": installed,
              "ugii_base_dir": ugii,
              "client_user": _ACTIVE_CLIENT_USER,
              "windows_token_user": _get_windows_username(),
              "ux_preference": ux_pref,
              "live_ugraf_running": live_running,
              "desktop_name": desk_info.get("desktop_name", ""),
              "desktop_isolated": bool(
                  desk_info.get("desktop_isolated", False)
              ),
              "in_active_desktop_session": bool(
                  desk_info.get("in_active_desktop_session", True)
              ),
              "desktop_isolation_reason": desk_info.get("isolation_reason", ""),
              "worker_session_id": desk_info.get("worker_session_id"),
              "active_desktop_session_id": desk_info.get(
                  "active_desktop_session_id"
              ),
              "active_job_id": active_jid,
              "active_job_elapsed_s": active_elapsed,
              **st,
          },
      )
      return
    if route_path == "/job_status":
      self._apply_authenticated_get_headers()
      qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
      req_jid = str((qs.get("job_id") or [""])[0] or "").strip()
      req_wait = 0.0
      raw_ws = str((qs.get("wait_s") or [""])[0] or "").strip()
      if raw_ws:
        try:
          req_wait = float(raw_ws)
        except ValueError:
          req_wait = 0.0
      if not req_jid:
        self._send_json(
            400,
            {
                "status": "error",
                "ok": False,
                "error_code": "nx_missing_job_id",
                "error": "Missing required query parameter `job_id`.",
            },
        )
        return
      job_res = _get_nx_job_status(req_jid, wait_s=req_wait)
      http_code = (
          404 if job_res.get("error_code") == "nx_job_not_found" else 200
      )
      self._send_json(http_code, job_res)
      return
    if route_path == "/capabilities":
      hdr_user = self._apply_authenticated_get_headers()
      low_path = self.path.lower()
      do_probe = (
          "probe_flexnet=0" not in low_path
          and "probe_flexnet=false" not in low_path
      )
      do_force = (
          "force_refresh=1" in low_path
          or "force_refresh=true" in low_path
      )
      self._send_json(
          200,
          _discover_capabilities(
              probe_flexnet=do_probe,
              client_user=hdr_user,
              force_refresh=do_force,
          ),
      )
      return
    self._send_json(404, {"error": f"Unknown path {self.path}"})

  def do_POST(self):
    if self._reject_if_untrusted(is_post=True):
      return
    body = self._read_json_post_body()
    if body is None:
      return
    route_path = self.path.split("?", 1)[0]
    if route_path == "/shutdown":
      try:
        _shutdown_warm_headless_nx()
      except Exception:
        pass
      self._send_json(200, {"status": "shutting_down", "worker_id": WORKER_ID})
      threading.Thread(target=self.server.shutdown, daemon=True).start()
      return
    if route_path == "/detach":
      self._send_json(200, _detach_live_session())
      return
    try:
      _sync_guest_clock(
          int(body.get("host_utc_epoch") or self.headers.get("X-GemCad-Host-Utc", "0") or 0)
      )
    except Exception:
      pass
    req_user = str(
        body.get("client_user") or self.headers.get("X-GemCad-Client-User") or ""
    )
    if req_user:
      _apply_client_user(req_user)
    action = str(body.get("action") or "")
    if action == "job_status":
      self._send_json(
          200,
          _get_nx_job_status(
              str(body.get("job_id") or "").strip(),
              wait_s=float(body.get("wait_s") or 0.0),
          ),
      )
      return
    active_jid, active_elapsed = _get_active_nx_job_info()
    if active_jid and action not in (
        "list_sessions",
        "live_ui_probe",
        "live_bridge_status",
        "detach",
    ):
      self._send_json(
          200,
          {
              "status": "session_busy",
              "ok": True,
              "busy": True,
              "busy_reason": "nx_worker_busy",
              "error_code": "nx_worker_busy_executing",
              "active_job_id": active_jid,
              "active_job_elapsed_s": active_elapsed,
              "recommended_poll_after_s": 3,
              "wait_for_user": False,
              "error": (
                  f"Previous Siemens NX journal ({active_jid}) is still"
                  f" executing ({active_elapsed:.1f}s elapsed)."
              ),
              "remediation": [
                  (
                      f"Poll `nx_execute_nxopen_python(job_id={active_jid!r})`"
                      " every 3-5s without re-submitting."
                  ),
              ],
          },
      )
      return

    eff_sync_wait = (
        _resolve_nx_sync_wait_s(
            body.get("sync_wait_s"),
            eff_timeout=_normalize_optional_timeout(body.get("timeout_s")),
        )
        if (action == "run_journal" and not bool(body.get("undo_last", False)))
        else None
    )
    if eff_sync_wait is not None:
      t0 = time.monotonic()
      done_ev = threading.Event()
      job_holder: dict[str, Any] = {
          "job_id": "",
          "result": None,
          "error": None,
      }
      _enter_busy_executing()

      def _run_nx_async() -> None:
        global _ACTIVE_JOB_ID, _ACTIVE_JOB_STARTED_MONO
        final_res: dict[str, Any] | None = None
        err_dict: dict[str, Any] | None = None
        try:
          final_res = self._dispatch(action, body, req_user)
          with _STATE_LOCK:
            _STATE["jobs_completed"] += 1
        except Exception as exc:
          err_dict = {
              "status": "error",
              "ok": False,
              "error": str(exc),
              "traceback": traceback.format_exc(),
          }
          _exc_rt = getattr(exc, "_gemcad_runtime_introspection", None)
          if isinstance(_exc_rt, dict) and _exc_rt:
            err_dict["runtime_introspection"] = _exc_rt
        finally:
          _exit_busy_executing()
          persist_done_jid = ""
          persist_done_payload: dict[str, Any] | None = None
          with _ASYNC_JOBS_LOCK:
            job_holder["result"] = final_res
            job_holder["error"] = err_dict
            assigned_jid = str(job_holder.get("job_id") or "")
            if assigned_jid:
              payload_done = dict(
                  final_res if isinstance(final_res, dict) else (err_dict or {})
              )
              payload_done.setdefault("job_id", assigned_jid)
              payload_done.setdefault("async_completed", True)
              entry_done = _ASYNC_JOBS.get(assigned_jid)
              if entry_done is not None:
                entry_done["status"] = "done"
                entry_done["finished_mono"] = time.monotonic()
                entry_done["result"] = payload_done
              persist_done_jid = assigned_jid
              persist_done_payload = payload_done
              if _ACTIVE_JOB_ID == assigned_jid:
                _ACTIVE_JOB_ID = ""
                _ACTIVE_JOB_STARTED_MONO = 0.0
            done_ev.set()
          if persist_done_jid and persist_done_payload is not None:
            _persist_nx_async_job(
                persist_done_jid,
                status="done",
                action=action,
                result=persist_done_payload,
            )

      worker_t = threading.Thread(
          target=_run_nx_async,
          name=f"nx-async-journal-{int(t0 * 1000)}",
          daemon=True,
      )
      try:
        worker_t.start()
      except Exception:
        _exit_busy_executing()
        raise
      done_ev.wait(timeout=eff_sync_wait)

      handed_off_jid = ""
      with _ASYNC_JOBS_LOCK:
        if not done_ev.is_set():
          global _ACTIVE_JOB_ID, _ACTIVE_JOB_STARTED_MONO
          handed_off_jid = (
              f"nx_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
          )
          job_holder["job_id"] = handed_off_jid
          _ASYNC_JOBS[handed_off_jid] = {
              "job_id": handed_off_jid,
              "action": action,
              "status": "in_progress",
              "started_mono": t0,
              "timeout_s": _normalize_optional_timeout(body.get("timeout_s")),
              "done_event": done_ev,
              "result": None,
          }
          _ASYNC_JOB_ORDER.append(handed_off_jid)
          _ACTIVE_JOB_ID = handed_off_jid
          _ACTIVE_JOB_STARTED_MONO = t0
          _prune_nx_async_jobs_locked()
          _persist_nx_async_job(
              handed_off_jid,
              status="in_progress",
              action=action,
          )

      if handed_off_jid:
        elapsed_h = round(max(0.0, time.monotonic() - t0), 2)
        liveness_h = _get_active_nx_liveness_snapshot()
        with _STATE_LOCK:
          state_blk_h = list(_STATE.get("blocking_dialogs") or [])
        blk_dlgs_h = (
            list(liveness_h.get("blocking_dialogs") or [])
            if isinstance(liveness_h, dict)
            else state_blk_h
        )
        in_prog: dict[str, Any] = {
            "status": "in_progress",
            "ok": True,
            "job_id": handed_off_jid,
            "action": action,
            "elapsed_s": elapsed_h,
            "sync_wait_s": round(eff_sync_wait, 2),
            "busy_executing": True,
            "poll_after_s": 3.0,
            "remediation": _format_nx_in_progress_remediation(
                job_id=handed_off_jid,
                elapsed_s=elapsed_h,
                liveness=liveness_h,
                sync_wait_s=eff_sync_wait,
            ),
        }
        if isinstance(liveness_h, dict):
          in_prog["liveness"] = liveness_h
          in_prog["process_working"] = bool(liveness_h.get("process_working"))
        if blk_dlgs_h:
          in_prog["blocking_dialogs"] = blk_dlgs_h
        norm_to = _normalize_optional_timeout(body.get("timeout_s"))
        if norm_to is not None:
          in_prog["timeout_s"] = round(norm_to, 2)
        self._send_json(200, in_prog)
        return
      if job_holder["error"] is not None:
        self._send_json(500, job_holder["error"])
        return
      self._send_json(200, job_holder["result"])
      return

    _enter_busy_executing()
    try:
      res = self._dispatch(action, body, req_user)
      with _STATE_LOCK:
        _STATE["jobs_completed"] += 1
      self._send_json(200, res)
    except Exception as exc:
      sync_err: dict[str, Any] = {
          "status": "error",
          "error": str(exc),
          "traceback": traceback.format_exc(),
      }
      _sync_rt = getattr(exc, "_gemcad_runtime_introspection", None)
      if isinstance(_sync_rt, dict) and _sync_rt:
        sync_err["runtime_introspection"] = _sync_rt
      self._send_json(500, sync_err)
    finally:
      _exit_busy_executing()

  def _dispatch(self, action: str, body: dict, req_user: str = "") -> dict:
    sandbox_root = os.path.join(r"C:\cad_pool\gemcad_sandboxes", f"nx_w{WORKER_ID}")
    os.makedirs(sandbox_root, exist_ok=True)
    _seed_nxwork_directory(_discover_ugii_base_dir())

    if action == "list_sessions":
      scan_dir = str(body.get("scan_directory") or "").strip() or r"C:\NXWork"
      probed_path = str(body.get("probed_path") or scan_dir).strip()
      skip_caps = bool(body.get("skip_capabilities", False))
      discovered_prts = []
      if scan_dir and os.path.isdir(scan_dir):
        for fn in sorted(os.listdir(scan_dir))[:200]:
          if fn.lower().endswith((".prt", ".stp", ".step")):
            discovered_prts.append(os.path.join(scan_dir, fn))
      procs = _list_nx_processes()
      tc_status = _check_teamcenter_and_storage(probed_path, procs=procs)
      bind_st = _read_live_bind_state()
      with _STATE_LOCK:
        sb_last = str(_STATE.get("headless_sandbox_last_part") or "")
        st_bound_pid = int(_STATE.get("bound_ugraf_pid") or 0)
        st_known_part = str(
            _STATE.get("last_known_live_part")
            or _STATE.get("active_part_path")
            or ""
        ).strip()
        worker_busy = bool(_STATE.get("busy_executing"))
      cand_bound_pid = st_bound_pid or int(bind_st.get("ugraf_pid") or 0)
      cand_known_part = st_known_part or str(bind_st.get("part_path") or "").strip()

      def _resolve_bound_live_info(running_pids: list[int]) -> tuple[int, str]:
        if cand_bound_pid > 0 and cand_bound_pid in running_pids:
          return cand_bound_pid, cand_known_part
        return 0, ""

      def _compute_live_nx_readiness() -> dict[str, Any]:
        blk_titles_ls: list[str] = []
        ui_unresp = False
        has_win = False
        try:
          nx_wins_ls = _fast_find_nx_windows()
          has_win = bool(nx_wins_ls)
          if nx_wins_ls:
            blk_titles_ls = _list_blocking_nx_dialog_titles()
            for w_ls in nx_wins_ls:
              hw_ls = int((w_ls or {}).get("hwnd") or 0)
              if (
                  hw_ls > 0
                  and _probe_nx_win32_window_responsive(hw_ls) is False
              ):
                ui_unresp = True
                break
        except Exception:
          pass
        is_busy_ls = bool(worker_busy or blk_titles_ls or ui_unresp)
        return {
            "worker_busy": worker_busy,
            "blocking_window_titles": blk_titles_ls,
            "ui_responsive": (
                False if ui_unresp else (True if has_win else None)
            ),
            "live_nx_busy": is_busy_ls,
            "live_nx_ready_for_attach": bool(has_win and not is_busy_ls),
        }

      live_readiness = _compute_live_nx_readiness()

      if skip_caps:
        proc_ugraf_pids = [
            int(p.get("Id") or 0)
            for p in procs
            if isinstance(p, dict)
            and str(p.get("ProcessName") or "").lower() in ("ugraf", "ugraf.exe")
            and int(p.get("Id") or 0) > 0
        ]
        eff_bound_pid, eff_known_part = _resolve_bound_live_info(proc_ugraf_pids)
        return {
            "status": "ok",
            "scan_directory": scan_dir,
            "active_part_path": "",
            "live_active_part": "",
            "bound_pid": eff_bound_pid,
            "last_known_live_part": eff_known_part,
            "headless_sandbox_last_part": sb_last,
            "processes": procs,
            "discovered_files": discovered_prts,
            "teamcenter_status": tc_status,
            "ux_preference": {"live_ugraf_running": bool(procs)},
            "capabilities": {},
            **live_readiness,
        }
      caps = _discover_capabilities(
          probe_flexnet=bool(body.get("probe_flexnet", False)),
          client_user=req_user,
          procs=procs,
          skip_ux_context=True,
          force_refresh=bool(body.get("force_refresh", False)),
      )
      ugii_cur = str(caps.get("ugii_base_dir") or _discover_ugii_base_dir())
      ux_pref = _inspect_nx_ux_context(
          ugii_cur, procs=procs, discovered_files=discovered_prts
      )
      caps["ux_preference"] = ux_pref
      live_running = bool(ux_pref.get("live_ugraf_running"))
      live_part = (
          str(ux_pref.get("live_active_part") or "") if live_running else ""
      )
      live_pids = [int(p) for p in ux_pref.get("live_ugraf_pids") or [] if p]
      eff_bound_pid, eff_known_part = _resolve_bound_live_info(live_pids)
      if live_running and not eff_known_part and live_part:
        eff_known_part = live_part
      return {
          "status": "ok",
          "scan_directory": scan_dir,
          "active_part_path": live_part,
          "live_active_part": live_part,
          "bound_pid": eff_bound_pid,
          "last_known_live_part": eff_known_part,
          "headless_sandbox_last_part": sb_last,
          "processes": procs,
          "discovered_files": discovered_prts,
          "teamcenter_status": tc_status,
          "ux_preference": ux_pref,
          "capabilities": caps,
          **live_readiness,
      }

    if action == "live_ui_probe":
      nx_wins = _fast_find_nx_windows()
      live_res = _execute_in_live_ugraf(
          "result = {'live_probe': True}",
          sandbox_root,
          undo_label="GemCAD: Live UI Probe",
          fit_view=False,
          publish_liveness=False,
          **(
              {"preferred_pid": int(body["preferred_pid"])}
              if int(body.get("preferred_pid") or 0) > 0
              else {}
          ),
          **(
              {"target_pid": int(body["target_pid"])}
              if int(body.get("target_pid") or 0) > 0
              else {}
          ),
      )
      return {
          "status": "ok",
          "ok": True,
          "live_in_process": bool(live_res.get("ok")),
          "ugraf_pid": int(live_res.get("ugraf_pid") or 0),
          **({"switched_ugraf_pid": live_res["switched_ugraf_pid"]} if live_res.get("switched_ugraf_pid") else {}),
          "nx_windows": nx_wins,
          "selection_context": live_res.get(
              "selection_context",
              {"selected_count": 0, "selected_objects": []},
          ),
          "work_view": live_res.get("work_view", {}),
          "part_context": live_res.get("part_context", {}),
          "features": live_res.get("features", []),
          "live_details": live_res,
      }

    if action == "undo_last":
      nx_wins = _fast_find_nx_windows()
      if nx_wins:
        undo_res = _execute_in_live_ugraf(
            "",
            sandbox_root,
            undo_last=True,
        )
        return {
            "status": "ok" if undo_res.get("ok") else "warning",
            "ok": bool(undo_res.get("ok")),
            **undo_res,
        }
      _NX_KERNEL.UndoToLastVisibleMark()
      return {
          "status": "ok",
          "ok": True,
          "undone": True,
          "remaining_undo_marks": len(_NX_KERNEL._undo_marks),
      }

    if action == "open_in_gui":
      target_part = str(body.get("windows_part_path") or "").strip()
      if not target_part:
        with _STATE_LOCK:
          target_part = str(_STATE.get("active_part_path") or "")
      gui_sync = _open_or_sync_part_in_nx_gui(
          part_path=target_part,
          launch_if_closed=bool(body.get("launch_if_closed", True)),
          ensure_modeling_app=bool(body.get("ensure_modeling_app", True)),
      )
      return {
          "status": "ok" if gui_sync.get("ok") else "warning",
          "ok": bool(gui_sync.get("ok")),
          "gui_sync": gui_sync,
      }

    if action == "render_viewport":
      std_view = str(body.get("standard_view") or "ISOMETRIC").upper()
      width = int(body.get("width") or 1024)
      height = int(body.get("height") or 768)
      sync_live_ui = bool(body.get("sync_live_ui", False))
      raw_cap = body.get("capture_live_window", None)
      image_bg = str(body.get("background") or "original").strip().lower()
      sec_plane = str(body.get("section_plane") or "").strip().upper()
      sec_offset = float(body.get("section_offset_mm") or 0.0)
      hide_wcs = bool(body.get("hide_wcs", False))
      req_pref_pid = int(body.get("preferred_pid") or 0)
      req_target_pid = int(body.get("target_pid") or 0)
      wp = _NX_KERNEL.Parts.Work
      if wp is not None:
        wp.ActiveView = std_view
      exprs = wp._expr_map if wp is not None else {}
      out_png = os.path.join(
          sandbox_root, f"nx_viewport_{std_view.lower()}_{int(time.time()*1000)}.png"
      )
      live_sync_info = {}
      nx_wins = _fast_find_nx_windows()
      with _STATE_LOCK:
        cur_active_p = str(_STATE.get("active_part_path") or "")
        st_bound_pid = int(_STATE.get("bound_ugraf_pid") or 0)
      eff_pref_pid = req_pref_pid or st_bound_pid or int(_read_live_bind_state().get("ugraf_pid") or 0)
      target_win = _select_target_nx_window(
          nx_wins, cur_active_p, preferred_pid=eff_pref_pid, target_pid=req_target_pid
      )
      capture_live_window = bool(nx_wins) if raw_cap is None else bool(raw_cap)
      if (sync_live_ui or capture_live_window) and nx_wins:
        live_sync_info = _execute_in_live_ugraf(
            "",
            sandbox_root,
            undo_label=f"GemCAD: View {std_view}",
            fit_view=bool(body.get("refit", True)),
            orient_view=std_view,
            capture_views=(
                [{
                    "view": std_view,
                    "out_png": out_png,
                    "refit": bool(body.get("refit", True)),
                    "section_plane": sec_plane,
                    "section_offset_mm": sec_offset,
                }]
                if capture_live_window
                else None
            ),
            image_background=image_bg,
            restore_ui_state=bool(sec_plane or hide_wcs),
            section_plane=sec_plane,
            section_offset_mm=sec_offset,
            timeout_s=float(body.get("timeout_s") or 30.0),
            **({"hide_wcs": True} if hide_wcs else {}),
            **({"preferred_pid": eff_pref_pid} if eff_pref_pid > 0 else {}),
            **({"target_pid": req_target_pid} if req_target_pid > 0 else {}),
        )
        part_ctx = (
            live_sync_info.get("part_context")
            if isinstance(live_sync_info, dict)
            and isinstance(live_sync_info.get("part_context"), dict)
            else {}
        )
        rendered_part_path = str(
            part_ctx.get("full_path") or cur_active_p or ""
        ).strip()
        rendered_part_leaf = str(
            part_ctx.get("leaf")
            or (
                rendered_part_path.replace("\\", "/").rsplit("/", 1)[-1]
                if rendered_part_path
                else ""
            )
        ).strip()
        live_ok = bool(isinstance(live_sync_info, dict) and live_sync_info.get("ok"))
        if capture_live_window and live_ok:
          cap_imgs = live_sync_info.get("captured_images") or {}
          cap_meta = cap_imgs.get(std_view) if isinstance(cap_imgs, dict) else None
          if isinstance(cap_meta, dict) and os.path.isfile(out_png) and os.path.getsize(out_png) > 100:
            b64 = base64.b64encode(pathlib.Path(out_png).read_bytes()).decode("ascii")
            return {
                "status": "ok",
                "ok": True,
                "rendered_part_path": rendered_part_path,
                "rendered_part_leaf": rendered_part_leaf,
                **({"switched_ugraf_pid": live_sync_info["switched_ugraf_pid"]} if live_sync_info.get("switched_ugraf_pid") else {}),
                "result": {
                    "standard_view": std_view,
                    "capture_mode": str(cap_meta.get("capture_mode") or "nx_native_create_image"),
                    "background": image_bg,
                    "work_view": live_sync_info.get("work_view", {}),
                    "live_ui_synced": True,
                    "rendered_part_path": rendered_part_path,
                    "rendered_part_leaf": rendered_part_leaf,
                    "remote_png_path": out_png,
                    "viewport_png_b64": b64,
                },
            }
          # Live view transform / section / hide_wcs succeeded; allow PrintWindow
          # fallback only because live_ok is True (CreateImage did not write PNG).
          cap_hwnd = int((target_win or nx_wins[0])["hwnd"])
          cap_res = _capture_nx_hwnd_png(cap_hwnd, out_png, max_dim=max(width, height))
          if cap_res.get("captured") and os.path.isfile(out_png):
            b64 = base64.b64encode(pathlib.Path(out_png).read_bytes()).decode("ascii")
            return {
                "status": "ok",
                "ok": True,
                "rendered_part_path": rendered_part_path,
                "rendered_part_leaf": rendered_part_leaf,
                **({"switched_ugraf_pid": live_sync_info["switched_ugraf_pid"]} if live_sync_info.get("switched_ugraf_pid") else {}),
                "result": {
                    "standard_view": std_view,
                    "capture_mode": "live_window_printwindow",
                    "background": image_bg,
                    "work_view": live_sync_info.get("work_view", {}),
                    "live_ui_synced": True,
                    "rendered_part_path": rendered_part_path,
                    "rendered_part_leaf": rendered_part_leaf,
                    "remote_png_path": out_png,
                    "viewport_png_b64": b64,
                },
            }
      err_reason = (
          str(live_sync_info.get("error") or live_sync_info.get("reason") or "")
          if isinstance(live_sync_info, dict)
          else ""
      )
      live_reason_code = (
          str(live_sync_info.get("reason") or "")
          if isinstance(live_sync_info, dict)
          else ""
      )
      busy_resp = (
          _maybe_build_nx_viewport_busy_response(
              live_sync_info,
              nx_wins=nx_wins,
              cur_active_part=cur_active_p,
          )
          if capture_live_window
          else None
      )
      if busy_resp is not None:
        busy_resp["standard_view"] = std_view
        busy_resp["live_ugraf_windows_found"] = len(nx_wins)
        busy_resp["live_ui_synced"] = False
        busy_resp["live_error"] = err_reason
        busy_resp["live_reason"] = live_reason_code
        return busy_resp
      if not nx_wins:
        err_msg = (
            f"Cannot render native Siemens NX viewport ({std_view}): no live "
            "ugraf.exe graphics window is open. Headless NX (run_journal.exe) "
            "cannot call CreateImage without a graphics context."
        )
      elif not capture_live_window:
        err_msg = (
            f"Cannot render native Siemens NX viewport ({std_view}): "
            "capture_live_window=False was requested, and synthetic wireframe "
            "fallback rendering is disabled."
        )
      else:
        err_msg = (
            f"Native Siemens NX viewport capture ({std_view}) failed"
            + (f": {err_reason}" if err_reason else ".")
        )
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_viewport_capture_failed",
          "standard_view": std_view,
          "live_ugraf_windows_found": len(nx_wins),
          "live_ui_synced": bool(live_sync_info.get("ok")) if isinstance(live_sync_info, dict) else False,
          "live_error": err_reason,
          "live_reason": live_reason_code,
          "error": (
              f"{err_msg} Open the part in interactive Siemens NX (ugraf.exe) "
              "with open_in_gui=True / capture_live_window=True, or export "
              ".stl/.step and render offscreen via blender_studio_render."
          ),
          "remediation": [
              "Open the part in interactive Siemens NX (ugraf.exe) via open_in_gui=True and retry with capture_live_window=True.",
              "For headless offscreen renders, export .stl or .step via NXOpen and render with blender_studio_render.",
          ],
      }

    if action == "render_inspection_pack":
      raw_views = body.get("views") or ["FRONT", "TOP", "RIGHT", "ISOMETRIC"]
      if isinstance(raw_views, str):
        view_list = [v.strip().upper() for v in raw_views.split(",") if v.strip()]
      else:
        view_list = [str(v).strip().upper() for v in raw_views if str(v).strip()]
      if not view_list:
        view_list = ["FRONT", "TOP", "RIGHT", "ISOMETRIC"]
      width = int(body.get("width") or 1024)
      height = int(body.get("height") or 768)
      refit_v = bool(body.get("refit", True))
      image_bg = str(body.get("background") or "original").strip().lower()
      sec_plane = str(body.get("section_plane") or "").strip().upper()
      sec_offset = float(body.get("section_offset_mm") or 0.0)
      hide_wcs = bool(body.get("hide_wcs", False))
      req_pref_pid = int(body.get("preferred_pid") or 0)
      req_target_pid = int(body.get("target_pid") or 0)
      raw_cap = body.get("capture_live_window", None)
      nx_wins = _fast_find_nx_windows()
      with _STATE_LOCK:
        cur_active_p = str(_STATE.get("active_part_path") or "")
        st_bound_pid = int(_STATE.get("bound_ugraf_pid") or 0)
      eff_pref_pid = req_pref_pid or st_bound_pid or int(_read_live_bind_state().get("ugraf_pid") or 0)
      target_win = _select_target_nx_window(
          nx_wins, cur_active_p, preferred_pid=eff_pref_pid, target_pid=req_target_pid
      )
      capture_live_window = bool(nx_wins) if raw_cap is None else bool(raw_cap)
      ts_ms = int(time.time() * 1000)
      view_paths = {
          v: os.path.join(sandbox_root, f"nx_viewport_{v.lower()}_{ts_ms}.png")
          for v in view_list
      }
      live_sync_info = {}
      cap_imgs = {}
      pack_live_timeout_s = _resolve_bounded_nx_timeout(
          body.get("timeout_s"), default_s=60.0, max_s=120.0
      )
      pack_deadline = time.monotonic() + pack_live_timeout_s
      if capture_live_window and nx_wins:
        live_sync_info = _execute_in_live_ugraf(
            "",
            sandbox_root,
            undo_label=f"GemCAD: Capture {len(view_list)} Views",
            capture_views=[
                {
                    "view": v,
                    "out_png": view_paths[v],
                    "refit": refit_v,
                    "section_plane": sec_plane,
                    "section_offset_mm": sec_offset,
                }
                for v in view_list
            ],
            image_background=image_bg,
            restore_ui_state=True,
            section_plane=sec_plane,
            section_offset_mm=sec_offset,
            timeout_s=pack_live_timeout_s,
            **({"hide_wcs": True} if hide_wcs else {}),
            **({"preferred_pid": eff_pref_pid} if eff_pref_pid > 0 else {}),
            **({"target_pid": req_target_pid} if req_target_pid > 0 else {}),
        )
        if isinstance(live_sync_info.get("captured_images"), dict):
          cap_imgs = live_sync_info["captured_images"]
      pack_part_ctx = (
          live_sync_info.get("part_context")
          if isinstance(live_sync_info, dict)
          and isinstance(live_sync_info.get("part_context"), dict)
          else {}
      )
      rendered_part_path = str(
          pack_part_ctx.get("full_path") or cur_active_p or ""
      ).strip()
      rendered_part_leaf = str(
          pack_part_ctx.get("leaf")
          or (
              rendered_part_path.replace("\\", "/").rsplit("/", 1)[-1]
              if rendered_part_path
              else ""
          )
      ).strip()
      views_out = {}
      failed_views = []
      live_batch_ok = bool(
          isinstance(live_sync_info, dict) and live_sync_info.get("ok")
      )
      live_err_reason = (
          str(live_sync_info.get("error") or live_sync_info.get("reason") or "")
          if isinstance(live_sync_info, dict)
          else ""
      )
      live_fail_reason = (
          str(live_sync_info.get("reason") or "")
          if isinstance(live_sync_info, dict)
          else ""
      )
      live_timed_out = (
          isinstance(live_sync_info, dict)
          and live_sync_info.get("reason") == "live_execution_timeout"
      )
      last_fail_sync_info: dict[str, Any] | None = (
          live_sync_info
          if isinstance(live_sync_info, dict) and not live_sync_info.get("ok")
          else None
      )
      for v in view_list:
        v_png = view_paths[v]
        c_meta = cap_imgs.get(v) if isinstance(cap_imgs, dict) else None
        c_mode = ""
        if (
            live_batch_ok
            and isinstance(c_meta, dict)
            and os.path.isfile(v_png)
            and os.path.getsize(v_png) > 100
        ):
          c_mode = str(c_meta.get("capture_mode") or "nx_native_create_image")
        elif capture_live_window and nx_wins and live_batch_ok and not live_timed_out:
          rem_budget = pack_deadline - time.monotonic()
          if rem_budget <= 1.0:
            live_timed_out = True
            live_err_reason = live_err_reason or (
                f"inspection pack wall-clock budget ({pack_live_timeout_s:.1f}s) exhausted"
            )
            live_fail_reason = live_fail_reason or "live_execution_timeout"
          else:
            v_sync = _execute_in_live_ugraf(
                "",
                sandbox_root,
                undo_label=f"GemCAD: View {v}",
                fit_view=refit_v,
                orient_view=v,
                restore_ui_state=True,
                section_plane=sec_plane,
                section_offset_mm=sec_offset,
                timeout_s=min(20.0, max(5.0, rem_budget)),
                **({"hide_wcs": True} if hide_wcs else {}),
                **({"preferred_pid": eff_pref_pid} if eff_pref_pid > 0 else {}),
                **({"target_pid": req_target_pid} if req_target_pid > 0 else {}),
            )
            if isinstance(v_sync, dict) and v_sync.get("ok"):
              rem_pw = max(1.0, min(DEFAULT_NX_PRINTWINDOW_TIMEOUT_S, pack_deadline - time.monotonic()))
              cap_hwnd = int((target_win or nx_wins[0])["hwnd"])
              cap_res = _capture_nx_hwnd_png(
                  cap_hwnd, v_png, max_dim=max(width, height), timeout_s=rem_pw
              )
              if cap_res.get("captured") and os.path.isfile(v_png):
                c_mode = "live_window_printwindow"
              elif cap_res.get("timed_out") or cap_res.get("hung_window"):
                live_timed_out = True
                live_err_reason = str(cap_res.get("error") or live_err_reason)
            elif isinstance(v_sync, dict):
              last_fail_sync_info = v_sync
              live_err_reason = str(
                  v_sync.get("error") or v_sync.get("reason") or live_err_reason
              )
              live_fail_reason = str(v_sync.get("reason") or live_fail_reason)
              if live_fail_reason == "live_execution_timeout":
                live_timed_out = True
        if not c_mode:
          failed_views.append(v)
          views_out[v] = {
              "status": "error",
              "ok": False,
              "error_code": "nx_viewport_capture_failed",
              "live_error": live_err_reason,
              "live_reason": live_fail_reason,
              "error": (
                  f"Native Siemens NX viewport capture failed for view {v}"
                  + (f": {live_err_reason}" if live_err_reason else " (no live ugraf.exe graphics window available).")
              ),
          }
          continue
        b64 = (
            base64.b64encode(pathlib.Path(v_png).read_bytes()).decode("ascii")
            if os.path.isfile(v_png)
            else ""
        )
        views_out[v] = {
            "status": "ok",
            "ok": True,
            "rendered_part_path": rendered_part_path,
            "rendered_part_leaf": rendered_part_leaf,
            "result": {
                "standard_view": v,
                "capture_mode": c_mode,
                "background": image_bg,
                "rendered_part_path": rendered_part_path,
                "rendered_part_leaf": rendered_part_leaf,
                "remote_png_path": v_png,
                "viewport_png_b64": b64,
            },
        }
      if failed_views:
        pack_busy_src: dict[str, Any] | None = None
        if live_fail_reason in _NX_VIEWPORT_BUSY_REASONS or (
            isinstance(last_fail_sync_info, dict)
            and (
                last_fail_sync_info.get("blocking_window_titles")
                or last_fail_sync_info.get("blocking_dialog_title")
            )
        ):
          pack_busy_src = (
              last_fail_sync_info
              if isinstance(last_fail_sync_info, dict)
              and not last_fail_sync_info.get("ok")
              and (
                  last_fail_sync_info.get("reason")
                  or last_fail_sync_info.get("blocking_window_titles")
                  or last_fail_sync_info.get("blocking_dialog_title")
              )
              else {
                  "ok": False,
                  "reason": live_fail_reason,
                  "error": live_err_reason,
              }
          )
        pack_busy_resp = (
            _maybe_build_nx_viewport_busy_response(
                pack_busy_src,
                nx_wins=nx_wins,
                cur_active_part=cur_active_p,
            )
            if capture_live_window and pack_busy_src is not None
            else None
        )
        if pack_busy_resp is not None:
          pack_busy_resp["batched_live_capture"] = bool(
              capture_live_window and nx_wins
          )
          pack_busy_resp["live_ugraf_windows_found"] = len(nx_wins)
          pack_busy_resp["live_ui_synced"] = live_batch_ok
          pack_busy_resp["live_error"] = live_err_reason
          pack_busy_resp["live_reason"] = live_fail_reason
          pack_busy_resp["rendered_part_path"] = rendered_part_path
          pack_busy_resp["rendered_part_leaf"] = rendered_part_leaf
          pack_busy_resp["failed_views"] = failed_views
          pack_busy_resp["views"] = views_out
          return pack_busy_resp
        if live_fail_reason == "foreground_focus_blocked_or_uipi":
          remediation_steps = [
              (
                  "Siemens NX (ugraf.exe) is open, but Windows foreground focus"
                  " lock/UIPI blocked Alt+F8 screenshot capture. Click or focus"
                  " the NX window on your Windows desktop and retry."
              ),
              (
                  "Or run nx_execute_nxopen_python(headless=True) to export"
                  " .stl/.step and render with gemcad_viewer_open or"
                  " blender_studio_render."
              ),
          ]
        else:
          remediation_steps = [
              (
                  "Open the part in interactive Siemens NX (ugraf.exe) via"
                  " open_in_gui=True and retry."
              ),
              (
                  "For headless offscreen renders, export .stl or .step via"
                  " NXOpen and render with blender_studio_render."
              ),
          ]
        return {
            "status": "error",
            "ok": False,
            "error_code": "nx_viewport_capture_failed",
            "batched_live_capture": bool(capture_live_window and nx_wins),
            "live_ugraf_windows_found": len(nx_wins),
            "live_ui_synced": live_batch_ok,
            "live_error": live_err_reason,
            "live_reason": live_fail_reason,
            "rendered_part_path": rendered_part_path,
            "rendered_part_leaf": rendered_part_leaf,
            "failed_views": failed_views,
            "views": views_out,
            "error": (
                "Native Siemens NX inspection pack capture failed for views"
                f" {failed_views}"
                + (f": {live_err_reason}" if live_err_reason else ".")
                + (
                    " Windows blocked bringing ugraf.exe to foreground."
                    if live_fail_reason == "foreground_focus_blocked_or_uipi"
                    else (
                        " Synthetic wireframe fallback is disabled. Open the"
                        " part in interactive Siemens NX (ugraf.exe) with"
                        " open_in_gui=True, or export .stl/.step and render"
                        " offscreen via blender_studio_render."
                    )
                )
            ),
            "remediation": remediation_steps,
        }
      return {
          "status": "ok",
          "ok": True,
          "batched_live_capture": bool(capture_live_window and nx_wins),
          "rendered_part_path": rendered_part_path,
          "rendered_part_leaf": rendered_part_leaf,
          **({"switched_ugraf_pid": live_sync_info["switched_ugraf_pid"]} if live_sync_info.get("switched_ugraf_pid") else {}),
          "views": views_out,
      }

    if action == "set_material":
      mat_name = str(body.get("material_name") or "AL6061_T6")
      dens = float(body.get("density_kg_m3") or 2700.0)
      ym_mpa = float(body.get("youngs_modulus_mpa") or 68900.0)
      nu = float(body.get("poissons_ratio") or 0.33)
      has_live_gui = bool(_fast_find_nx_windows())
      with _STATE_LOCK:
        state_part = str(
            _STATE.get("active_part_path")
            or (
                "" if has_live_gui else _STATE.get("headless_sandbox_last_part")
            )
            or ""
        )
      req_part = str(body.get("windows_part_path") or "").strip() or state_part
      mat_journal = (
          "import os\n"
          "import NXOpen\n"
          "_sess = globals().get('session') or globals().get('theSession')\n"
          "if _sess is None and hasattr(NXOpen, 'Session'):\n"
          "  _sess = NXOpen.Session.GetSession()\n"
          "session = _sess\n"
          f"target_part_path = {req_part!r} or active_part_path\n"
          "wp = getattr(session.Parts, 'Work', None)\n"
          "if wp is not None and bool(getattr(wp, 'IsDisposed', False)):\n"
          "  wp = None\n"
          "if wp is None:\n"
          "  dp = getattr(session.Parts, 'Display', None)\n"
          "  if dp is not None and not bool(getattr(dp, 'IsDisposed', False)):\n"
          "    try:\n"
          "      session.Parts.SetWork(dp)\n"
          "    except Exception:\n"
          "      pass\n"
          "    wp = getattr(session.Parts, 'Work', None) or dp\n"
          "if wp is None and target_part_path:\n"
          "  if '_gemcad_open_or_activate_part' in globals():\n"
          "    wp = _gemcad_open_or_activate_part(\n"
          "        session,\n"
          "        target_part_path,\n"
          "        create_if_missing=False,\n"
          "        make_displayed=True,\n"
          "        protect_user_session=globals().get('protect_user_session', True),\n"
          "    )\n"
          "  elif os.path.isfile(target_part_path):\n"
          "    try:\n"
          "      wp, _ = session.Parts.OpenBaseDisplay(target_part_path)\n"
          "    except Exception:\n"
          "      wp = getattr(session.Parts, 'Work', None)\n"
          "  if wp is not None and bool(getattr(wp, 'IsDisposed', False)):\n"
          "    wp = None\n"
          "  if wp is None:\n"
          "    dp = getattr(session.Parts, 'Display', None)\n"
          "    if dp is not None and not bool(getattr(dp, 'IsDisposed', False)):\n"
          "      try:\n"
          "        session.Parts.SetWork(dp)\n"
          "      except Exception:\n"
          "        pass\n"
          "      wp = getattr(session.Parts, 'Work', None) or dp\n"
          "if wp is None:\n"
          "  try:\n"
          "    for _pt in session.Parts:\n"
          "      if _pt is not None and not bool(getattr(_pt, 'IsDisposed', False)):\n"
          "        try:\n"
          "          session.Parts.SetWork(_pt)\n"
          "        except Exception:\n"
          "          pass\n"
          "        wp = getattr(session.Parts, 'Work', None) or _pt\n"
          "        break\n"
          "  except Exception:\n"
          "    pass\n"
          "if wp is None:\n"
          "  raise RuntimeError('No active Siemens NX work part open to compute mass properties.')\n"
          "s_bodies = [b for b in wp.Bodies if b.IsSolidBody]\n"
          "if not s_bodies:\n"
          "  raise RuntimeError('Active Siemens NX work part contains no solid bodies for mass property calculation.')\n"
          "u_a = wp.UnitCollection.FindObject('SquareMilliMeter')\n"
          "u_v = wp.UnitCollection.FindObject('CubicMilliMeter')\n"
          "u_m = wp.UnitCollection.FindObject('Kilogram')\n"
          "u_l = wp.UnitCollection.FindObject('MilliMeter')\n"
          "mp = wp.MeasureManager.NewMassProperties([u_a, u_v, u_m, u_l], 0.99, s_bodies)\n"
          "vol_mm3 = float(mp.Volume)\n"
          "area_mm2 = float(mp.Area)\n"
          "centroid_mm = [0.0, 0.0, 0.0]\n"
          "_cent_m = getattr(mp, 'Centroid', None)\n"
          "if _cent_m is not None:\n"
          "  centroid_mm = [round(float(_cent_m.X), 4), round(float(_cent_m.Y), 4), round(float(_cent_m.Z), 4)]\n"
          "mp.Dispose()\n"
          "bbox_mm = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]\n"
          "dims_mm = {'dx': 0.0, 'dy': 0.0, 'dz': 0.0}\n"
          "try:\n"
          "  import NXOpen.UF\n"
          "  _uf_m = NXOpen.UF.UFSession.GetUFSession()\n"
          "  _mg_m = getattr(_uf_m, 'ModlGeneral', getattr(_uf_m, 'Modl', None))\n"
          "  _bb_m_fn = getattr(_mg_m, 'AskBoundingBox', None) if _mg_m is not None else None\n"
          "  if callable(_bb_m_fn):\n"
          "    _bmin = [1e18, 1e18, 1e18]\n"
          "    _bmax = [-1e18, -1e18, -1e18]\n"
          "    _any_b = False\n"
          "    _sc_m = 25.4 if str(getattr(wp, 'PartUnits', '') or '').lower().endswith('inches') else 1.0\n"
          "    for _bd_m in s_bodies:\n"
          "      _bb6 = _bb_m_fn(getattr(_bd_m, 'Tag', _bd_m))\n"
          "      if _bb6 and len(_bb6) >= 6:\n"
          "        for _ax in range(3):\n"
          "          _bmin[_ax] = min(_bmin[_ax], round(float(_bb6[_ax]) * _sc_m, 4))\n"
          "          _bmax[_ax] = max(_bmax[_ax], round(float(_bb6[_ax + 3]) * _sc_m, 4))\n"
          "        _any_b = True\n"
          "    if _any_b:\n"
          "      bbox_mm = [_bmin, _bmax]\n"
          "      dims_mm = {'dx': round(_bmax[0] - _bmin[0], 4), 'dy': round(_bmax[1] - _bmin[1], 4), 'dz': round(_bmax[2] - _bmin[2], 4)}\n"
          "except Exception:\n"
          "  pass\n"
          f"dens = {dens!r}\n"
          "mass_kg = round(vol_mm3 * 1e-9 * dens, 6)\n"
          "result = {\n"
          f"    'material_name': {mat_name!r},\n"
          "    'density_kg_m3': dens,\n"
          f"    'youngs_modulus_mpa': {ym_mpa!r},\n"
          f"    'poissons_ratio': {nu!r},\n"
          "    'mass_kg': mass_kg,\n"
          "    'mass_g': round(mass_kg * 1000.0, 3),\n"
          "    'volume_mm3': round(vol_mm3, 3),\n"
          "    'surface_area_mm2': round(area_mm2, 3),\n"
          "    'centroid_mm': centroid_mm,\n"
          "    'bounding_box_mm': bbox_mm,\n"
          "    'dimensions_mm': dims_mm,\n"
          "}\n"
      )
      mat_res = _execute_journal(
          mat_journal,
          sandbox_root,
          undo_label=f"GemCAD: Set Material {mat_name}",
          prefer_live_ugraf=not bool(body.get("headless", False)),
          use_warm_headless=True,
          require_live_ugraf=bool(
              body.get("require_live_ugraf", False)
              or body.get("attach_live", False)
          ),
          active_part_path=req_part,
      )
      if mat_res.get("status") == "session_busy":
        return mat_res
      if not mat_res.get("ok"):
        err_msg = str(
            mat_res.get("error")
            or "Failed to query native Siemens NX solid mass properties for material assignment."
        )
        is_no_work_part = (
            mat_res.get("error_code") == "no_active_work_part"
            or "no active siemens nx work part" in err_msg.lower()
        )
        if is_no_work_part:
          return {
              "status": "error",
              "ok": False,
              "error_code": "no_active_work_part",
              "execution_engine": mat_res.get(
                  "execution_engine", "nx_run_journal_live"
              ),
              "error": err_msg,
              "remediation": [
                  "Call nx_attach_or_open_project to attach/open an existing Siemens NX .prt, or nx_new_or_open_document to create one, then retry nx_set_and_verify_material.",
              ],
          }
        return {
            "status": "error",
            "ok": False,
            "error_code": str(
                mat_res.get("error_code") or "nx_set_material_failed"
            ),
            "execution_engine": mat_res.get(
                "execution_engine", "nx_run_journal_live"
            ),
            "error": err_msg,
            "remediation": mat_res.get(
                "remediation",
                [
                    "Ensure a valid Siemens NX .prt with solid bodies is open in ugraf.exe or warm headless NX.",
                    "Verify Siemens NX installation and DSPA VpnTunnel license connectivity.",
                ],
            ),
        }
      return {
          "status": "ok",
          "ok": True,
          "execution_engine": mat_res.get("execution_engine", "nx_run_journal_live"),
          "result": mat_res.get("result", {}),
      }

    if action == "optimize_expressions":
      updates = body.get("updates")
      if updates is None:
        raw_updates = {}
      elif not isinstance(updates, dict):
        return {
            "status": "error",
            "ok": False,
            "error_code": "nx_optimize_expressions_failed",
            "error": (
                "Expression updates must be a JSON object/dict mapping"
                f" expression names to values; got {type(updates).__name__}."
            ),
        }
      else:
        raw_updates = {
            str(k).strip(): v for k, v in updates.items() if str(k).strip()
        }
      suppress_list = [
          str(x).strip()
          for x in (body.get("suppress_features") or [])
          if str(x).strip()
      ]
      unsuppress_list = [
          str(x).strip()
          for x in (body.get("unsuppress_features") or [])
          if str(x).strip()
      ]
      undo_label = str(
          body.get("undo_label") or "GemCAD: Optimize Expressions & Features"
      )
      save_part = bool(body.get("save_part", False))
      dens_kg_m3 = float(body.get("density_kg_m3") or 2700.0)
      is_hl_opt = bool(body.get("headless", False)) or not bool(
          body.get("open_in_gui", False)
      )
      req_opt_part = str(body.get("windows_part_path") or "").strip()
      with _STATE_LOCK:
        opt_part_p = req_opt_part or str(
            (
                _STATE.get("headless_sandbox_last_part")
                or _STATE.get("active_part_path")
            )
            if is_hl_opt
            else (
                _STATE.get("active_part_path")
                or _STATE.get("headless_sandbox_last_part")
            )
            or ""
        )

      live_sync = {}
      warm_expr_sync = {}
      cold_expr_sync = {}
      has_live_mutations = bool(raw_updates or suppress_list or unsuppress_list)
      if bool(body.get("open_in_gui", False)) and not bool(
          body.get("headless", False)
      ):
        nx_wins = _fast_find_nx_windows()
        if any(w.get("is_modeling") for w in nx_wins):
          live_code = _build_nx_optimize_expressions_journal(
              raw_updates,
              suppress_list,
              unsuppress_list,
              part_path=opt_part_p,
              is_live_gui=True,
              save_part=save_part,
              density_kg_m3=dens_kg_m3,
          )
          live_sync = _execute_in_live_ugraf(
              live_code,
              sandbox_root,
              undo_label=undo_label,
              fit_view=has_live_mutations,
              **({"preferred_pid": int(body["preferred_pid"])} if int(body.get("preferred_pid") or 0) > 0 else {}),
              **({"target_pid": int(body["target_pid"])} if int(body.get("target_pid") or 0) > 0 else {}),
          )

      if (
          isinstance(live_sync, dict)
          and live_sync.get("reason") == "nx_modal_dialog_timeout"
      ):
        return live_sync
      live_script_failed = bool(
          isinstance(live_sync, dict) and live_sync.get("user_script_error")
      )
      live_isolated = bool(
          isinstance(live_sync, dict)
          and live_sync.get("reason") == "bridge_on_isolated_desktop"
      )
      req_live_opt = bool(
          body.get("require_live_ugraf", False)
          or body.get("attach_live", False)
      )
      if (
          isinstance(live_sync, dict)
          and live_sync
          and not live_sync.get("ok")
          and not live_script_failed
          and not live_isolated
      ):
        has_local_opt_prt = bool(
            opt_part_p
            and not _is_teamcenter_part_ref(opt_part_p)
            and os.path.isfile(opt_part_p)
        )
        nx_wins_opt = _fast_find_nx_windows()
        is_tc_opt_live = _is_live_teamcenter_session_active(
            nx_wins=nx_wins_opt, active_part_path=opt_part_p
        )
        live_opt_reason = str(live_sync.get("reason") or "").strip()
        live_opt_blocked_without_local_prt = (
            not has_local_opt_prt
            and bool(nx_wins_opt)
            and live_opt_reason
            in _LIVE_SESSION_BLOCKED_WITHOUT_LOCAL_PRT_REASONS
        )
        if (
            req_live_opt
            or (is_tc_opt_live and not has_local_opt_prt)
            or live_opt_blocked_without_local_prt
        ):
          blk_titles_opt = list(live_sync.get("blocking_window_titles") or [])
          if not blk_titles_opt and nx_wins_opt:
            blk_titles_opt = _list_blocking_nx_dialog_titles()
          return _build_live_ugraf_busy_or_modal_blocked_error(
              live_sync,
              blocking_titles=blk_titles_opt,
              is_teamcenter=is_tc_opt_live,
              attach_live_requested=req_live_opt,
          )
      if (
          not live_sync.get("ok")
          and not live_script_failed
          and not live_isolated
          and _is_windows_runtime()
      ):
        ugii_opt = _discover_ugii_base_dir()
        rj_opt = os.path.join(ugii_opt, "NXBIN", "run_journal.exe")
        if os.path.isfile(rj_opt):
          warm_opt_journal = _build_nx_optimize_expressions_journal(
              raw_updates,
              suppress_list,
              unsuppress_list,
              part_path=opt_part_p,
              is_live_gui=False,
              save_part=True,
              density_kg_m3=dens_kg_m3,
          )
          can_run_warm_opt = bool(opt_part_p) and (
              _probe_warm_headless_nx(timeout_s=0.25) is not None
              or os.environ.get("GEMCAD_SKIP_NX_LICENSE_PREFLIGHT", "") == "1"
              or bool(
                  _fast_nx_license_tcp_preflight(
                      timeout_s=DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S
                  ).get("reachable")
              )
          )
          if can_run_warm_opt:
            warm_expr_sync = _execute_in_warm_headless_nx(
                warm_opt_journal,
                sandbox_root,
                undo_label=undo_label,
            )
          if (
              isinstance(warm_expr_sync, dict)
              and warm_expr_sync.get("reason") in _NX_WARM_TERMINAL_REASONS
          ):
            return warm_expr_sync
          warm_script_failed = bool(
              isinstance(warm_expr_sync, dict)
              and warm_expr_sync.get("reason") == "warm_headless_script_error"
          )
          if (
              not warm_expr_sync.get("ok")
              and not warm_script_failed
              and bool(opt_part_p)
          ):
            cold_expr_sync = _execute_journal(
                warm_opt_journal,
                sandbox_root,
                undo_label=undo_label,
                prefer_live_ugraf=False,
                use_warm_headless=False,
            )

      active_exec = (
          live_sync
          if live_sync.get("ok")
          else (
              warm_expr_sync
              if warm_expr_sync.get("ok")
              else (cold_expr_sync if cold_expr_sync.get("ok") else {})
          )
      )
      if not active_exec:
        live_err = (
            str(live_sync.get("error") or live_sync.get("reason") or "")
            if isinstance(live_sync, dict)
            else ""
        )
        warm_err = (
            str(warm_expr_sync.get("error") or warm_expr_sync.get("reason") or "")
            if isinstance(warm_expr_sync, dict)
            else ""
        )
        cold_err = (
            str(cold_expr_sync.get("error") or cold_expr_sync.get("reason") or "")
            if isinstance(cold_expr_sync, dict)
            else ""
        )
        detail = "; ".join(x for x in (live_err, warm_err, cold_err) if x)
        err_payload = {
            "status": "error",
            "ok": False,
            "error_code": "nx_optimize_expressions_failed",
            "live_in_process": False,
            "warm_headless_executed": False,
            "cold_journal_executed": False,
            "error": (
                "Failed to execute expression optimization in native Siemens NX"
                + (
                    f": {detail}"
                    if detail
                    else " (neither live ugraf.exe nor headless NXOpen was available)."
                )
                + " Synthetic fallback mass properties are disabled."
            ),
            "remediation": [
                "Open the target .prt in interactive Siemens NX (ugraf.exe) or pass a valid windows_part_path with headless=True.",
                "Verify Siemens NX installation (UGII_BASE_DIR\\NXBIN\\run_journal.exe) and DSPA VpnTunnel license connectivity.",
            ],
        }
        err_inner_src = (
            live_sync.get("result")
            if isinstance(live_sync.get("result"), dict) and live_sync.get("result")
            else (
                warm_expr_sync.get("result")
                if isinstance(warm_expr_sync.get("result"), dict)
                and warm_expr_sync.get("result")
                else (
                    cold_expr_sync.get("result")
                    if isinstance(cold_expr_sync.get("result"), dict)
                    else {}
                )
            )
        )
        if err_inner_src:
          err_payload["failed_updates"] = err_inner_src.get("failed_updates", {})
          err_payload["missing_features"] = err_inner_src.get("missing_features", [])
          err_payload["update_errors"] = int(err_inner_src.get("update_errors") or 0)
        return err_payload

      inner = (
          active_exec.get("result")
          if isinstance(active_exec.get("result"), dict)
          else {}
      )
      has_applied_field = any(
          isinstance(inner.get(k), dict)
          for k in ("applied_live", "applied_warm", "applied")
      )
      applied = {}
      for a_key in ("applied_live", "applied_warm", "applied"):
        if isinstance(inner.get(a_key), dict) and inner[a_key]:
          applied = dict(inner[a_key])
          break
      failed_updates = (
          dict(inner["failed_updates"])
          if isinstance(inner.get("failed_updates"), dict)
          else {}
      )
      missing_features = (
          list(inner["missing_features"])
          if isinstance(inner.get("missing_features"), list)
          else []
      )
      update_errors = int(inner.get("update_errors") or 0)
      update_error_message = str(inner.get("update_error_message") or "")
      all_exprs = (
          dict(inner["expressions"])
          if isinstance(inner.get("expressions"), dict)
          else {}
      )
      feat_states = (
          active_exec.get("features")
          or inner.get("features")
          or []
      )
      vol_mm3 = round(float(inner.get("volume_mm3") or 0.0), 3)
      area_mm2 = round(float(inner.get("surface_area_mm2") or 0.0), 3)
      mass_kg = (
          round(float(inner["mass_kg"]), 6)
          if inner.get("mass_kg") is not None
          else round(vol_mm3 * 1e-9 * dens_kg_m3, 6)
      )
      mass_g = (
          round(float(inner["mass_g"]), 3)
          if inner.get("mass_g") is not None
          else round(mass_kg * 1000.0, 3)
      )
      bbox_mm = inner.get("bounding_box_mm") or [
          [0.0, 0.0, 0.0],
          [0.0, 0.0, 0.0],
      ]
      dims_mm = inner.get("dimensions_mm") or {"dx": 0.0, "dy": 0.0, "dz": 0.0}
      bodies_out = inner.get("bodies") or []
      solid_body_count = int(inner.get("solid_body_count") or len(bodies_out))
      centroid_mm = inner.get("centroid_mm") or [0.0, 0.0, 0.0]
      part_path_out = str(inner.get("part_path") or opt_part_p or "")

      unapplied_keys = (
          [k for k in raw_updates if k not in applied]
          if has_applied_field and raw_updates
          else []
      )
      for uk in unapplied_keys:
        failed_updates.setdefault(uk, "Expression was not applied in NX.")

      wp_mock = _NX_KERNEL.Parts.Work
      if wp_mock is not None and not failed_updates and update_errors == 0:
        for ak, av in applied.items():
          try:
            wp_mock._expr_map[str(ak)] = float(av)
          except (TypeError, ValueError):
            pass

      result_payload = {
          "part_path": part_path_out,
          "applied": applied,
          "failed_updates": failed_updates,
          "missing_features": missing_features,
          "expressions": all_exprs,
          "suppressed_requested": suppress_list,
          "unsuppressed_requested": unsuppress_list,
          "features": feat_states,
          "undo_mark_label": undo_label,
          "live_in_process": bool(live_sync.get("ok")),
          "warm_headless_executed": bool(warm_expr_sync.get("ok")),
          "cold_journal_executed": bool(cold_expr_sync.get("ok")),
          "solid_body_count": solid_body_count,
          "bodies": bodies_out,
          "bounding_box_mm": bbox_mm,
          "dimensions_mm": dims_mm,
          "density_kg_m3": dens_kg_m3,
          "mass_kg": mass_kg,
          "mass_g": mass_g,
          "volume_mm3": vol_mm3,
          "surface_area_mm2": area_mm2,
          "centroid_mm": centroid_mm,
          "update_errors": update_errors,
          "update_error_message": update_error_message,
      }
      if failed_updates or missing_features or update_errors > 0 or update_error_message:
        err_bits = []
        if failed_updates:
          err_bits.append(f"Failed expressions: {failed_updates}")
        if missing_features:
          err_bits.append(f"Missing features: {missing_features}")
        if update_errors > 0 or update_error_message:
          err_bits.append(
              update_error_message
              or f"UpdateManager.DoUpdate reported {update_errors} error(s)."
          )
        return {
            "status": "error",
            "ok": False,
            "error_code": "nx_optimize_expressions_failed",
            "error": "; ".join(err_bits),
            "result": result_payload,
        }
      res = {
          "status": "ok",
          "ok": True,
          "result": result_payload,
      }
      if (
          bool(body.get("open_in_gui", False))
          and (applied or suppress_list or unsuppress_list)
          and not live_sync.get("ok")
      ):
        with _STATE_LOCK:
          cur_p = str(_STATE.get("active_part_path") or opt_part_p or "")
        if cur_p:
          gui_sync = _open_or_sync_part_in_nx_gui(
              part_path=cur_p,
              launch_if_closed=bool(body.get("launch_if_closed", True)),
              ensure_modeling_app=True,
          )
          res["gui_sync"] = gui_sync
          res["result"]["gui_sync"] = gui_sync
      return res

    if action == "run_journal":
      part_b64 = str(body.get("part_bytes_b64") or "").strip()
      part_name = str(body.get("part_name") or "nx_staged_part.prt").strip()
      win_part = str(body.get("windows_part_path") or "").strip()
      pref_live = (
          bool(body.get("prefer_live_ugraf"))
          if "prefer_live_ugraf" in body and body.get("prefer_live_ugraf") is not None
          else (not bool(body.get("headless", False)))
      )
      is_headless_job = bool(body.get("headless", False)) or (
          not bool(body.get("open_in_gui", False)) and not pref_live
      )
      state_part_key = (
          "headless_sandbox_last_part" if is_headless_job else "active_part_path"
      )
      if part_b64:
        staged = os.path.join(sandbox_root, os.path.basename(part_name))
        pathlib.Path(staged).write_bytes(base64.b64decode(part_b64))
        try:
          _st_s = os.stat(staged)
          _nx_man = {
              "schema_version": 1,
              "adapter": "nx",
              "source_origin": "linux_upload",
              "source_path": str(body.get("source_path") or part_name),
              "cloned_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "files": {
                  os.path.basename(staged): {
                      "size": int(_st_s.st_size),
                      "mtime_ns": int(_st_s.st_mtime_ns),
                  }
              },
          }
          with open(staged + ".gemcad_clone_manifest.json", "w", encoding="utf-8") as _mf:
            json.dump(_nx_man, _mf)
        except Exception:
          pass
        with _STATE_LOCK:
          _STATE[state_part_key] = staged
      elif win_part:
        if not _is_teamcenter_part_ref(win_part) and not os.path.isfile(
            win_part
        ):
          os.makedirs(os.path.dirname(os.path.abspath(win_part)), exist_ok=True)
          if not os.path.isfile(
              os.path.join(_discover_ugii_base_dir(), r"NXBIN\run_journal.exe")
          ):
            pathlib.Path(win_part).write_bytes(
                _default_nx_prt_bytes(os.path.basename(win_part))
            )
        with _STATE_LOCK:
          _STATE[state_part_key] = win_part

      with _STATE_LOCK:
        if is_headless_job:
          cur_part = str(
              _STATE.get("headless_sandbox_last_part")
              or _STATE.get("active_part_path")
              or ""
          )
        elif pref_live:
          cur_part = str(_STATE.get("active_part_path") or "")
        else:
          cur_part = str(
              _STATE.get("active_part_path")
              or _STATE.get("headless_sandbox_last_part")
              or ""
          )

      if bool(body.get("undo_last", False)):
        nx_wins = _fast_find_nx_windows()
        if nx_wins:
          return _execute_in_live_ugraf("", sandbox_root, undo_last=True)
        _NX_KERNEL.UndoToLastVisibleMark()
        return {
            "status": "ok",
            "ok": True,
            "undone": True,
            "result": {"undone": True, "active_part_path": cur_part},
        }

      code = str(body.get("journal_code") or "")
      undo_label = str(body.get("undo_label") or "GemCAD: NXOpen Action")
      use_warm_headless = bool(body.get("use_warm_headless", True))
      req_live_j = bool(
          body.get("require_live_ugraf", False)
          or body.get("attach_live", False)
      )
      nx_wins = _fast_find_nx_windows() if pref_live else []
      live_ready = bool(nx_wins)
      preamble = (
          f"active_part_path = {cur_part!r}\n"
          if cur_part
          else "active_part_path = globals().get('active_part_path', '')\n"
      )
      res = _execute_journal(
          preamble + code,
          sandbox_root,
          undo_label=undo_label,
          prefer_live_ugraf=live_ready,
          use_warm_headless=use_warm_headless,
          timeout_s=_normalize_optional_timeout(body.get("timeout_s")),
          restore_ui_state=bool(body.get("restore_ui_state", False)),
          require_live_ugraf=req_live_j,
          active_part_path=cur_part,
          preferred_pid=int(body.get("preferred_pid") or 0),
          target_pid=int(body.get("target_pid") or 0),
      )
      inner = res.get("result") if isinstance(res.get("result"), dict) else {}
      saved_part = str(inner.get("saved_part_path") or cur_part or "")
      if inner.get("saved_part_path"):
        with _STATE_LOCK:
          _STATE[state_part_key] = str(inner["saved_part_path"])
      used_in_proc = bool(res.get("live_in_process")) or str(
          res.get("execution_engine") or ""
      ).startswith("nx_in_process_live")
      if (
          res.get("ok")
          and bool(body.get("open_in_gui", False))
          and saved_part
          and not used_in_proc
      ):
        gui_sync = _open_or_sync_part_in_nx_gui(
            part_path=saved_part,
            launch_if_closed=bool(body.get("launch_if_closed", True)),
            ensure_modeling_app=True,
        )
        res["gui_sync"] = gui_sync
        if isinstance(inner, dict):
          inner["gui_sync"] = gui_sync
      return res

    if action == "detach":
      return _detach_live_session()

    if action == "live_bridge_status":
      nx_wins = _fast_find_nx_windows()
      ugii = _discover_ugii_base_dir()
      warm_info = _probe_warm_headless_nx(timeout_s=0.25)
      if isinstance(warm_info, dict):
        warm_info = {k: v for k, v in warm_info.items() if k != "token"}
      return {
          "status": "ok",
          "ok": True,
          "wrapper_sha": _NX_WRAPPER_SHA8,
          "ugii_base_dir": ugii,
          "nx_windows": [{"window": w} for w in nx_wins],
          "warm_headless": warm_info,
      }

    return {"status": "error", "error": f"Unknown NX daemon action: {action!r}"}


def main():
  daemon_http_core.scrub_process_daemon_token_env()
  _install_win32_console_ctrl_guard()
  _apply_client_user(_ACTIVE_CLIENT_USER)
  _seed_nxwork_directory(_discover_ugii_base_dir())
  _cleanup_legacy_nx_bridge_artifacts()
  srv = daemon_http_core.ReusableThreadingHTTPServer(
      (BIND_HOST, LISTEN_PORT), _Handler
  )
  srv.serve_forever()


# Referenced by unit tests and external harnesses via exec().
DAEMON_TEST_HOOKS = (
    _GUI_ROUTED_STATE_FILE,
    _render_nx_viewport_png,
    _execute_journal_hybrid,
)


if __name__ == "__main__":
  _configure_from_argv(sys.argv)
  main()
