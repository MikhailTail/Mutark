"""Isolated Out-of-Process SOLIDWORKS 2024 SP5.0 Worker Daemon (`sw_pool_daemon.py`).

Spawns or attaches to an isolated `SLDWORKS.exe` instance via
`win32com.client.DispatchEx("SldWorks.Application")`, records its Win32 PID and
HWND, keeps its window un-minimized (`SW_SHOWNOACTIVATE = 4`) for concurrent
`PrintWindow(..., PW_RENDERFULLCONTENT=2)` captures, dismisses modal popups in a
background thread, and serves fast HTTP JSON RPC requests on `127.0.0.1:<port>`.
"""

# pylint: disable=broad-exception-caught,comparison-with-itself,exec-used
# pylint: disable=g-bare-generic,g-doc-args,g-doc-return-or-yield
# pylint: disable=g-docstring-has-escape,g-import-not-at-top,g-importing-member
# pylint: disable=g-long-ternary,g-multiple-import,invalid-name,line-too-long
# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=protected-access,redefined-builtin,redefined-outer-name
# pylint: disable=reimported,subprocess-run-check,unused-argument,unused-import
# pylint: disable=unused-variable

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import contextlib
import ctypes
from ctypes import wintypes
import glob
from http.server import BaseHTTPRequestHandler
import importlib.machinery
import io
import json
import os
import pathlib
import queue
import re
import site
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
import types
from typing import Any
import winreg

_RUNTIME_INTROSPECT_SOURCE = "__GEMCAD_RUNTIME_INTROSPECT_SOURCE__"
_SW_INTROSPECT_MOD_CACHE: Any = None
_SW_INTROSPECT_FILE_MTIME: float = -1.0


def _load_sw_runtime_introspect_module() -> Any:
  """Loads `runtime_introspect` from C:\\sw_pool, sentinel, or sibling file."""
  global _SW_INTROSPECT_MOD_CACHE, _SW_INTROSPECT_FILE_MTIME
  try:
    pool_path = r"C:\sw_pool\runtime_introspect.py"
    if os.path.isfile(pool_path):
      mtime = os.path.getmtime(pool_path)
      if (
          _SW_INTROSPECT_MOD_CACHE is not None
          and _SW_INTROSPECT_FILE_MTIME == mtime
      ):
        return _SW_INTROSPECT_MOD_CACHE
      with open(pool_path, "r", encoding="utf-8") as rf:
        src = rf.read()
      mod = types.ModuleType("_gemcad_sw_runtime_introspect")
      exec(compile(src, pool_path, "exec"), mod.__dict__)
      _SW_INTROSPECT_MOD_CACHE = mod
      _SW_INTROSPECT_FILE_MTIME = mtime
      return mod
    if _SW_INTROSPECT_MOD_CACHE is not None:
      return _SW_INTROSPECT_MOD_CACHE
    if (
        isinstance(_RUNTIME_INTROSPECT_SOURCE, str)
        and _RUNTIME_INTROSPECT_SOURCE
        and not _RUNTIME_INTROSPECT_SOURCE.startswith("__GEMCAD_")
    ):
      mod = types.ModuleType("_gemcad_sw_runtime_introspect")
      exec(
          compile(_RUNTIME_INTROSPECT_SOURCE, "<runtime_introspect>", "exec"),
          mod.__dict__,
      )
      _SW_INTROSPECT_MOD_CACHE = mod
      return mod
    if "__file__" in globals() and __file__:
      here_dir = os.path.dirname(os.path.abspath(__file__))
      for cand in (
          os.path.join(here_dir, "runtime_scripts", "runtime_introspect.py"),
          os.path.join(here_dir, "runtime_introspect.py"),
      ):
        if os.path.isfile(cand):
          with open(cand, "r", encoding="utf-8") as rf:
            src = rf.read()
          mod = types.ModuleType("_gemcad_sw_runtime_introspect")
          exec(compile(src, cand, "exec"), mod.__dict__)
          _SW_INTROSPECT_MOD_CACHE = mod
          return mod
  except BaseException:
    return None
  return None


def _run_sw_runtime_introspection(
    exc: BaseException,
    ns_dict: Mapping[str, Any] | None,
    user_code: str,
    native_com_err: Mapping[str, Any] | None,
    sw_pid: int,
    sw_version: str = "",
) -> dict[str, Any] | None:
  """Fail-open read-only COM/Python runtime introspection on STA thread."""
  try:
    if sw_pid > 0 and not _is_pid_alive(sw_pid):
      return None
    mod = _load_sw_runtime_introspect_module()
    if mod is None:
      return None
    hr_val = (
        native_com_err.get("hresult")
        if isinstance(native_com_err, Mapping)
        else None
    )
    arg_err = (
        native_com_err.get("argerror")
        if isinstance(native_com_err, Mapping)
        else None
    )
    com_info = mod.introspect_com_exception(
        exc,
        engine="solidworks",
        version=sw_version,
        hresult=hr_val,
        arg_error_index=arg_err,
        namespace=ns_dict,
        user_source=user_code,
    )
    if com_info:
      return com_info
    if isinstance(exc, (AttributeError, NameError, TypeError)):
      return mod.introspect_python_exception(
          exc,
          engine="solidworks",
          version=sw_version,
          namespace=ns_dict,
          user_source=user_code,
      )
  except BaseException:
    return None
  return None


try:
  _user_site = site.getusersitepackages()
  if _user_site and os.path.isdir(_user_site):
    site.addsitedir(_user_site)
except Exception:
  pass


def _ensure_sibling_runtime_paths() -> None:
  """Appends daemon directory and packaged parent (`runtime/`) to `sys.path`."""
  cur_file = globals().get("__file__")
  if not cur_file:
    return
  try:
    here = pathlib.Path(cur_file).resolve().parent
    cands: list[pathlib.Path] = []
    if here != here.parent:
      cands.append(here)
    parent = here.parent
    if parent != parent.parent and (
        here.name in ("harness", "tool_harness")
        or (parent / "license_preflight.py").is_file()
        or (parent / "corp_overlay.py").is_file()
    ):
      cands.append(parent)
    for cand in cands:
      cand_str = str(cand)
      if cand_str and cand_str not in sys.path:
        sys.path.append(cand_str)
  except OSError:
    pass


try:
  from tool_harness import daemon_http_core
except ImportError:
  _ensure_sibling_runtime_paths()
  import daemon_http_core  # type: ignore[import-not-found,no-redef]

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

try:
  import pythoncom
  import win32com.client
  import win32com.gen_py as _sw_gen_py
  import win32gui
  import win32process
except ImportError:
  pythoncom = None
  win32com = None
  _sw_gen_py = None
  win32gui = None
  win32process = None

if _sw_gen_py is not None and getattr(_sw_gen_py, "__spec__", None) is None:
  _gp_spec = importlib.machinery.ModuleSpec(
      "win32com.gen_py", None, is_package=True
  )
  _gp_spec.submodule_search_locations = list(
      getattr(_sw_gen_py, "__path__", [])
  )
  _sw_gen_py.__spec__ = _gp_spec


def _parse_daemon_cli_args(argv):
  worker_id = 0
  listen_port = None
  work_dir_override = ""
  bridge_only = os.environ.get("GEMCAD_BRIDGE_ONLY", "").strip() == "1"
  pos_ints = []
  idx = 1
  while idx < len(argv):
    tok = str(argv[idx]).strip()
    if tok == "--bridge_only":
      bridge_only = True
    elif tok in ("--port", "-p") and idx + 1 < len(argv):
      try:
        listen_port = int(argv[idx + 1])
      except ValueError:
        pass
      idx += 1
    elif tok.startswith("--port="):
      try:
        listen_port = int(tok.split("=", 1)[1])
      except ValueError:
        pass
    elif tok in ("--worker_id", "--slot") and idx + 1 < len(argv):
      try:
        worker_id = int(argv[idx + 1])
      except ValueError:
        pass
      idx += 1
    elif tok.startswith("--worker_id=") or tok.startswith("--slot="):
      try:
        worker_id = int(tok.split("=", 1)[1])
      except ValueError:
        pass
    elif tok == "--work_dir" and idx + 1 < len(argv):
      work_dir_override = str(argv[idx + 1]).strip()
      idx += 1
    elif tok.startswith("--work_dir="):
      work_dir_override = tok.split("=", 1)[1].strip()
    elif tok in ("--auth_token", "--auth-token") and idx + 1 < len(argv):
      idx += 1
    elif tok.startswith("--auth_token=") or tok.startswith("--auth-token="):
      pass
    elif not tok.startswith("-"):
      try:
        pos_ints.append(int(tok))
      except ValueError:
        pass
    idx += 1
  if pos_ints:
    worker_id = pos_ints[0]
  if len(pos_ints) >= 2 and listen_port is None:
    listen_port = pos_ints[1]
  if listen_port is None:
    listen_port = 8766 + worker_id
  return worker_id, listen_port, work_dir_override, bridge_only


WORKER_ID, LISTEN_PORT, _WORK_DIR_OVERRIDE, BRIDGE_ONLY = (
    _parse_daemon_cli_args(sys.argv)
)


def _initial_auth_token(argv: Sequence[str], environ: Mapping[str, str]) -> str:
  """Resolves the bearer token from CLI args, env, or token file."""
  return daemon_http_core.resolve_daemon_auth_token(
      argv,
      environ,
      (
          "GEMCAD_SW_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
      include_loopback_token_path=True,
  )


AUTH_TOKEN = _initial_auth_token(sys.argv, os.environ)


POOL_ROOT = r"C:\sw_pool"
WORK_DIR = _WORK_DIR_OVERRIDE or rf"C:\sw_pool\worker_{WORKER_ID}"
WORKER_TEMP_DIR = os.path.join(WORK_DIR, "temp")
STUDIO_DIR = os.path.expanduser(r"~\solidworks-ai-studio")


def _resolve_local_windows_hostname() -> str:
  try:
    h = (socket.gethostname() or "").strip()
  except OSError:
    h = ""
  return (
      h or os.environ.get("COMPUTERNAME", "").strip() or "<your-windows-host>"
  )


def _safe_float(val, default: float = 0.0) -> float:
  if val is None or isinstance(val, bool):
    return default
  try:
    f_val = float(val)
    return f_val if (f_val == f_val and abs(f_val) != float("inf")) else default
  except (TypeError, ValueError, OverflowError):
    return default


def _opt_float(val, default=None):
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, str) and not val.strip():
    return default
  try:
    f_val = float(val)
    return f_val if (f_val == f_val and abs(f_val) != float("inf")) else default
  except (TypeError, ValueError, OverflowError):
    return default


def _safe_int(val, default: int = 0) -> int:
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, int):
    return val
  try:
    f_val = float(val)
    return (
        int(f_val)
        if (f_val == f_val and abs(f_val) != float("inf"))
        else default
    )
  except (TypeError, ValueError, OverflowError):
    return default


DEFAULT_COM_EXEC_TIMEOUT_S = 240.0
MIN_COM_EXEC_TIMEOUT_S = 30.0
MAX_COM_EXEC_TIMEOUT_S = 3600.0
DEFAULT_SW_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_SW_PREEXISTING_MODAL_STALL_TIMEOUT_S = 6.0
DAEMON_VERSION = "v5_adaptive_autoscale_r13_modal_fastfail"


def _resolve_com_exec_timeout_s(
    raw_t, default_s: float = DEFAULT_COM_EXEC_TIMEOUT_S
) -> float:
  # Keep self-contained (no daemon_http_core) for sw_dogfood_fixes_test slicing.
  eff_default = (
      float(default_s)
      if not isinstance(default_s, bool)
      else float(DEFAULT_COM_EXEC_TIMEOUT_S)
  )
  eff_default = min(
      max(MIN_COM_EXEC_TIMEOUT_S, eff_default), MAX_COM_EXEC_TIMEOUT_S
  )
  if isinstance(raw_t, bool) or raw_t is None:
    return eff_default
  try:
    val = float(raw_t)
  except (TypeError, ValueError):
    return eff_default
  if not (0.0 < val < float("inf")):
    return eff_default
  return min(max(MIN_COM_EXEC_TIMEOUT_S, val), MAX_COM_EXEC_TIMEOUT_S)


def _daemon_is_protected_live_session() -> bool:
  if (
      bool(_STATE.get("hosting_user_doc", False))
      or bool(_STATE.get("attached_existing_sw", False))
      or bool(getattr(sys, "_gemcad_hosting_user_doc", False))
  ):
    return True
  try:
    frame = sys._getframe(1)
    for _ in range(8):
      if frame is None:
        break
      if bool(frame.f_globals.get("_GEMCAD_PROTECT_CLOSE", False)) or bool(
          frame.f_locals.get("_GEMCAD_PROTECT_CLOSE", False)
      ):
        return True
      frame = frame.f_back
  except (AttributeError, ValueError):
    pass
  return False


@contextlib.contextmanager
def sw_batch_rebuild_guard(
    sw_app: Any = None,
    doc: Any = None,
    *,
    rebuild_on_exit: bool = True,
    preserve_user_session: Any = None,
) -> Any:
  if (
      doc is None
      and sw_app is not None
      and (hasattr(sw_app, "FeatureManager") or hasattr(sw_app, "ActiveView"))
      and not hasattr(sw_app, "ActiveDoc")
  ):
    target_doc = sw_app
    app_obj = None
  else:
    app_obj = sw_app
    target_doc = doc
  if target_doc is None and app_obj is not None:
    try:
      ad = getattr(app_obj, "ActiveDoc", None)
      target_doc = ad() if callable(ad) else ad
    except Exception:
      target_doc = None
  effective_preserve = (
      bool(preserve_user_session)
      if preserve_user_session is not None
      else _daemon_is_protected_live_session()
  )
  if effective_preserve or target_doc is None:
    yield target_doc
    return
  mod_view = None
  feat_mgr = None
  prev_gfx = True
  prev_ft = True
  prev_ftw = True
  try:
    av = getattr(target_doc, "ActiveView", None)
    mod_view = av() if callable(av) else av
    if mod_view is not None:
      rg = getattr(mod_view, "EnableGraphicsUpdate", True)
      rg = rg() if callable(rg) else rg
      prev_gfx = True if rg is None else bool(rg)
      mod_view.EnableGraphicsUpdate = False
  except Exception:
    pass
  try:
    fm = getattr(target_doc, "FeatureManager", None)
    feat_mgr = fm() if callable(fm) else fm
    if feat_mgr is not None:
      rft = getattr(feat_mgr, "EnableFeatureTree", True)
      rft = rft() if callable(rft) else rft
      prev_ft = True if rft is None else bool(rft)
      feat_mgr.EnableFeatureTree = False
      try:
        rftw = getattr(feat_mgr, "EnableFeatureTreeWindow", True)
        rftw = rftw() if callable(rftw) else rftw
        prev_ftw = True if rftw is None else bool(rftw)
        feat_mgr.EnableFeatureTreeWindow = False
      except Exception:
        pass
  except Exception:
    pass
  ok_exit = False
  try:
    yield target_doc
    ok_exit = True
  finally:
    if feat_mgr is not None:
      try:
        feat_mgr.EnableFeatureTree = prev_ft
      except Exception:
        pass
      try:
        feat_mgr.EnableFeatureTreeWindow = prev_ftw
      except Exception:
        pass
    if mod_view is not None:
      try:
        mod_view.EnableGraphicsUpdate = prev_gfx
      except Exception:
        pass
    if rebuild_on_exit and ok_exit and target_doc is not None:
      try:
        target_doc.ForceRebuild3(False)
      except Exception:
        pass
      try:
        target_doc.GraphicsRedraw2()
      except Exception:
        pass


os.makedirs(WORK_DIR, exist_ok=True)
os.makedirs(WORKER_TEMP_DIR, exist_ok=True)
os.environ["TEMP"] = WORKER_TEMP_DIR
os.environ["TMP"] = WORKER_TEMP_DIR
os.environ["TMPDIR"] = WORKER_TEMP_DIR
os.environ["PYTHONUTF8"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for _mkl_k, _mkl_v in (
    ("MKL_ENABLE_INSTRUCTIONS", "AVX2"),
    ("MKL_CBWR", "COMPATIBLE"),
    ("MKL_DISABLE_FAST_MM", "1"),
    ("KMP_AFFINITY", "disabled"),
    ("MKL_NUM_THREADS", "4"),
    ("OMP_NUM_THREADS", "4"),
):
  os.environ.setdefault(_mkl_k, _mkl_v)
for _extra_p in (POOL_ROOT, STUDIO_DIR):
  if _extra_p not in sys.path:
    sys.path.insert(0, _extra_p)

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32
try:
  user32.SetProcessDPIAware()
except Exception:
  pass

SW_SHOWNOACTIVATE = 4
SW_RESTORE = 9
WM_CLOSE = 0x0010
PW_RENDERFULLCONTENT = 2

_EXEC_LOCK = threading.Lock()
_CAPABILITIES_MOD_LOCK = threading.Lock()


def _load_sw_client_capabilities() -> Any:
  """Imports and safely hot-reloads `sw_client_capabilities` under a lock."""
  with _CAPABILITIES_MOD_LOCK:
    if r"C:\sw_pool" not in sys.path:
      sys.path.insert(0, r"C:\sw_pool")
    import sw_client_capabilities  # pylint: disable=g-import-not-at-top

    cap_f = getattr(sw_client_capabilities, "__file__", "")
    if cap_f and os.path.isfile(cap_f):
      cap_mt = os.path.getmtime(cap_f)
      if getattr(sw_client_capabilities, "__loaded_mtime__", 0.0) < cap_mt:
        import importlib as _il_cap  # pylint: disable=g-import-not-at-top

        sw_client_capabilities = _il_cap.reload(sw_client_capabilities)
        sw_client_capabilities.__loaded_mtime__ = cap_mt
    return sw_client_capabilities


_STATE_LOCK = threading.Lock()
_RECYCLE_LOCK = threading.Lock()
_USER_OWNED_PIDS: set[int] = set()
_DETACHED_USER_PIDS: set[int] = set()


class _SwPreservedSessionBusyError(RuntimeError):
  """Preserved user SolidWorks PID is still running/busy in ROT."""

  def __init__(
      self,
      message: str,
      *,
      preserved_pid: int = 0,
      bind_existing_if_open: bool = True,
  ) -> None:
    super().__init__(message)
    self.preserved_pid = _safe_int(preserved_pid, 0)
    self.bind_existing_if_open = bool(bind_existing_if_open)


class _SwLicenseUnreachableError(RuntimeError):
  """All configured SOLIDWORKS network license servers failed TCP preflight."""

  def __init__(
      self,
      message: str,
      *,
      payload: dict[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.payload = dict(payload or {})


def _record_user_owned_pid(pid) -> int:
  clean_pid = _safe_int(pid, 0)
  if clean_pid > 0:
    with _STATE_LOCK:
      _USER_OWNED_PIDS.add(clean_pid)
  return clean_pid


def _is_user_owned_pid(pid) -> bool:
  clean_pid = _safe_int(pid, 0)
  if clean_pid <= 0:
    return False
  with _STATE_LOCK:
    return clean_pid in _USER_OWNED_PIDS


def _record_daemon_spawned_pid(pid) -> int:
  clean_pid = _safe_int(pid, 0)
  if clean_pid > 0:
    with _STATE_LOCK:
      spawned = _STATE.setdefault("daemon_spawned_pids", set())
      if isinstance(spawned, set):
        spawned.add(clean_pid)
  return clean_pid


def _is_daemon_spawned_pid(pid) -> bool:
  clean_pid = _safe_int(pid, 0)
  if clean_pid <= 0:
    return False
  with _STATE_LOCK:
    spawned = _STATE.get("daemon_spawned_pids")
    return isinstance(spawned, set) and clean_pid in spawned


def _extract_req_attached_sw_pid(req=None) -> int:
  if not isinstance(req, dict):
    return 0
  for key in ("attached_sw_pid", "target_sw_pid"):
    pid_val = _safe_int(req.get(key), 0)
    if pid_val > 0:
      return pid_val
  preset_g = req.get("preset_globals")
  if isinstance(preset_g, dict):
    preset_pid = _safe_int(preset_g.get("_GEMCAD_ATTACHED_PID"), 0)
    if preset_pid > 0:
      return preset_pid
  return 0


def _effective_target_sw_pid(req=None) -> int:
  req_pid = _extract_req_attached_sw_pid(req)
  if req_pid > 0:
    return req_pid
  with _STATE_LOCK:
    exec_att = _safe_int(_STATE.get("exec_attached_sw_pid"), 0)
    if exec_att > 0:
      return exec_att
    if bool(_STATE.get("attached_existing_sw", False)):
      att_pid = _safe_int(_STATE.get("attached_user_sw_pid"), 0)
      if att_pid > 0:
        return att_pid
    return _safe_int(_STATE.get("sw_pid"), 0)


_STATE = {
    "worker_id": WORKER_ID,
    "port": LISTEN_PORT,
    "work_dir": WORK_DIR,
    "bridge_only": BRIDGE_ONLY,
    "sw_app": None,
    "sw_pid": 0,
    "attached_user_sw_pid": 0,
    "exec_attached_sw_pid": 0,
    "exec_main_hwnd": 0,
    "daemon_spawned_pids": set(),
    "spawning_pid": 0,
    "last_preserved_user_pid": 0,
    "sw_hwnd": 0,
    "sw_revision": "32.5.0",
    "warming_up": not BRIDGE_ONLY,
    "busy": False,
    "job_started_at": 0.0,
    "job_timeout_s": None,
    "protect_user_session": False,
    "exec_monitored_pids": [],
    "exec_baseline_dialog_hwnds": set(),
    "blocking_dialogs": [],
    "active_job_liveness": {},
    "last_warmup_error": "",
    "started_at": time.time(),
    "last_recycle_at": time.time(),
    "com_gen": 0,
    "jobs_completed": 0,
    "jobs_failed": 0,
    "com_queue": None,
    "com_thread": None,
    "hosting_user_doc": False,
    "hosted_user_doc_paths": [],
    "com_wedged_event": None,
    "com_wedged_since": 0.0,
    "com_wedged_pid": 0,
}


class _WTS_SESSION_INFOW(ctypes.Structure):
  _fields_ = [
      ("SessionId", wintypes.DWORD),
      ("pWinStationName", wintypes.LPWSTR),
      ("State", ctypes.c_int),
  ]


def _get_windows_session_info() -> dict:
  """Return worker Terminal Services SessionId vs active desktop SessionId (CRD / Console)."""
  own_sid = wintypes.DWORD(0)
  own_sid_int = None
  try:
    if kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(own_sid)):
      own_sid_int = int(own_sid.value)
  except Exception:
    own_sid_int = None
  active_sids = []
  try:
    wtsapi32 = ctypes.windll.wtsapi32
    p_info = ctypes.POINTER(_WTS_SESSION_INFOW)()
    cnt = wintypes.DWORD(0)
    if wtsapi32.WTSEnumerateSessionsW(
        0, 0, 1, ctypes.byref(p_info), ctypes.byref(cnt)
    ):
      try:
        for idx in range(int(cnt.value)):
          entry = p_info[idx]
          if int(entry.State) == 0:  # WTSActive
            active_sids.append(int(entry.SessionId))
      finally:
        wtsapi32.WTSFreeMemory(p_info)
  except Exception:
    pass
  active_sid_int = active_sids[0] if active_sids else own_sid_int
  if own_sid_int == 0:
    in_active = False
  elif not active_sids:
    in_active = True
  else:
    in_active = own_sid_int in active_sids
  return {
      "worker_session_id": own_sid_int,
      "active_desktop_session_id": active_sid_int,
      "in_active_desktop_session": in_active,
  }


class _PROCESSENTRY32(ctypes.Structure):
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
      ("szExeFile", ctypes.c_char * 260),
  ]


class _SW_IO_COUNTERS(ctypes.Structure):
  _fields_ = [
      ("ReadOperationCount", ctypes.c_uint64),
      ("WriteOperationCount", ctypes.c_uint64),
      ("OtherOperationCount", ctypes.c_uint64),
      ("ReadTransferCount", ctypes.c_uint64),
      ("WriteTransferCount", ctypes.c_uint64),
      ("OtherTransferCount", ctypes.c_uint64),
  ]


def _has_child_procmon(sw_pid: int) -> bool:
  """Return True if `SLDWORKS.exe` (`sw_pid`) has its live companion `sldProcMon.exe` child process."""
  if not sw_pid or sw_pid <= 0:
    return False
  try:
    procs = daemon_http_core.iter_win32_processes(
        ("sldprocmon.exe",), query_image_path=False, raise_on_error=True
    )
  except OSError:
    return True
  return any(proc.parent_pid == int(sw_pid) for proc in procs)


def _is_pid_alive(pid: int) -> bool:
  if not pid or pid <= 0:
    return False
  PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
  STILL_ACTIVE = 259
  hproc = kernel32.OpenProcess(
      PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
  )
  if not hproc:
    return False
  try:
    code = wintypes.DWORD(0)
    if kernel32.GetExitCodeProcess(hproc, ctypes.byref(code)):
      if int(code.value) != STILL_ACTIVE:
        return False
  finally:
    kernel32.CloseHandle(hproc)
  return _has_child_procmon(int(pid))


def _call_or_val(v):
  return v() if callable(v) else v


def _find_hwnd_for_pid(target_pid: int) -> int:
  large_afx = []
  fallback = []

  def _enum_cb(hwnd, _):
    try:
      if not win32gui.IsWindowVisible(hwnd):
        return True
      _, pid = win32process.GetWindowThreadProcessId(hwnd)
      if pid == target_pid:
        title = win32gui.GetWindowText(hwnd) or ""
        cls_name = win32gui.GetClassName(hwnd) or ""
        if "SOLIDWORKS" in title.upper() or "Afx:" in cls_name:
          try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            if (r - l) >= 400 and (b - t) >= 300:
              large_afx.append(hwnd)
              return True
          except Exception:
            pass
          fallback.append(hwnd)
    except Exception:
      pass
    return True

  try:
    win32gui.EnumWindows(_enum_cb, None)
  except Exception:
    pass
  if large_afx:
    return large_afx[0]
  return fallback[0] if fallback else 0


def _resolve_monitored_sw_pids(req=None) -> set[int]:
  attached_pid = 0
  if isinstance(req, dict):
    for _k in ("attached_sw_pid", "target_sw_pid"):
      _p = _safe_int(req.get(_k), 0)
      if _p > 0:
        attached_pid = _p
        break
    if attached_pid <= 0:
      _pg = req.get("preset_globals")
      if isinstance(_pg, dict):
        _ap = _safe_int(_pg.get("_GEMCAD_ATTACHED_PID"), 0)
        if _ap > 0:
          attached_pid = _ap
  if attached_pid > 0:
    return {attached_pid}
  with _STATE_LOCK:
    exec_att = _safe_int(_STATE.get("exec_attached_sw_pid"), 0)
    if exec_att > 0:
      return {exec_att}
    if bool(_STATE.get("attached_existing_sw", False)):
      state_att = _safe_int(_STATE.get("attached_user_sw_pid"), 0)
      if state_att > 0:
        return {state_att}
    pids = set()
    for _sk in ("sw_pid", "spawning_pid"):
      _sp = _safe_int(_STATE.get(_sk), 0)
      if _sp > 0:
        pids.add(_sp)
    for _mp in _STATE.get("exec_monitored_pids") or ():
      _mpi = _safe_int(_mp, 0)
      if _mpi > 0:
        pids.add(_mpi)
  return pids


_SW_LIVENESS_PREV: dict[str, Any] = {}


def _reset_sw_liveness_tracker() -> None:
  with _STATE_LOCK:
    _SW_LIVENESS_PREV.clear()


def _sample_sw_process_tree_activity(target_pids) -> dict[str, Any]:
  """Samples Win32 CPU and Read+Write+Other I/O across SOLIDWORKS + children."""
  if isinstance(target_pids, int):
    root_pids = {target_pids} if target_pids > 0 else set()
  else:
    root_pids = {
        _safe_int(p, 0) for p in target_pids or () if _safe_int(p, 0) > 0
    }
  if os.name != "nt" or not root_pids:
    return {"available": False, "process_count": 0, "actively_working": False}

  win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
  if not callable(win_dll_cls):
    return {"available": False, "process_count": 0, "actively_working": False}

  try:
    k32 = win_dll_cls("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Process32First.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32First.restype = wintypes.BOOL
    k32.Process32Next.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32Next.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.c_void_p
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

    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    children_map: dict[int, list[int]] = {}
    all_pids: set[int] = set()
    invalid_handle = ctypes.c_void_p(-1).value
    if snap and snap != invalid_handle:
      try:
        pe = _PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32)
        ok = k32.Process32First(snap, ctypes.byref(pe))
        while ok:
          pid_val = int(pe.th32ProcessID)
          ppid_val = int(pe.th32ParentProcessID)
          if pid_val > 0:
            all_pids.add(pid_val)
            children_map.setdefault(ppid_val, []).append(pid_val)
          ok = k32.Process32Next(snap, ctypes.byref(pe))
      finally:
        k32.CloseHandle(snap)

    tree_pids: set[int] = set()
    frontier = list(root_pids)
    while frontier:
      cur = frontier.pop()
      if cur in tree_pids:
        continue
      if all_pids and cur not in all_pids:
        continue
      tree_pids.add(cur)
      for ch in children_map.get(cur, ()):
        if ch not in tree_pids:
          frontier.append(ch)
    if not tree_pids:
      tree_pids = set(root_pids)

    cpu_total_s = 0.0
    io_total_bytes = 0
    sampled = 0
    access_denied = False
    get_last_err: Any = getattr(ctypes, "get_last_error", None)
    for pid_val in sorted(tree_pids):
      h_proc = k32.OpenProcess(0x1000, False, int(pid_val))
      if not h_proc:
        if callable(get_last_err) and int(get_last_err()) == 5:
          access_denied = True
        continue
      try:
        ft_c = wintypes.FILETIME()
        ft_e = wintypes.FILETIME()
        ft_k = wintypes.FILETIME()
        ft_u = wintypes.FILETIME()
        got_any = False
        if k32.GetProcessTimes(
            h_proc,
            ctypes.byref(ft_c),
            ctypes.byref(ft_e),
            ctypes.byref(ft_k),
            ctypes.byref(ft_u),
        ):
          k100 = (ft_k.dwHighDateTime << 32) | ft_k.dwLowDateTime
          u100 = (ft_u.dwHighDateTime << 32) | ft_u.dwLowDateTime
          cpu_total_s += (k100 + u100) / 1e7
          got_any = True
        io_c = _SW_IO_COUNTERS()
        if k32.GetProcessIoCounters(h_proc, ctypes.byref(io_c)):
          io_total_bytes += (
              int(io_c.ReadTransferCount)
              + int(io_c.WriteTransferCount)
              + int(io_c.OtherTransferCount)
          )
          got_any = True
        if got_any:
          sampled += 1
      finally:
        k32.CloseHandle(h_proc)

    if sampled == 0:
      return {
          "available": False,
          "process_count": len(tree_pids) if access_denied else 0,
          "pids": sorted(tree_pids),
          "actively_working": False,
      }

    now_mono = time.monotonic()
    cpu_delta_s = 0.0
    io_delta_bytes = 0
    sample_interval_s = 0.0
    actively_working = False
    idle_seconds = 0.0
    has_delta = False
    with _STATE_LOCK:
      prev = dict(_SW_LIVENESS_PREV)
      prev_ts = float(prev.get("ts") or 0.0)
      last_active_ts = float(prev.get("last_active_ts") or now_mono)
      base_cpu_s = float(
          prev.get("baseline_cpu_s", prev.get("cpu_time_s") or cpu_total_s)
      )
      base_io_bytes = int(
          prev.get(
              "baseline_io_bytes", prev.get("io_total_bytes") or io_total_bytes
          )
      )
      base_pids = set(prev.get("baseline_pids", prev.get("pids") or tree_pids))
      if prev_ts > 0.0 and now_mono > prev_ts:
        has_delta = True
        sample_interval_s = round(now_mono - prev_ts, 3)
        cpu_delta_s = round(
            max(0.0, cpu_total_s - float(prev.get("cpu_time_s") or 0.0)), 4
        )
        io_delta_bytes = max(
            0, io_total_bytes - int(prev.get("io_total_bytes") or 0)
        )
        cpu_since_active_s = abs(cpu_total_s - base_cpu_s)
        io_since_active_bytes = abs(io_total_bytes - base_io_bytes)
        pid_set_changed = base_pids != tree_pids
        if (
            cpu_since_active_s > 0.05
            or io_since_active_bytes > 4096
            or pid_set_changed
        ):
          actively_working = True
          last_active_ts = now_mono
          base_cpu_s = cpu_total_s
          base_io_bytes = io_total_bytes
          base_pids = set(tree_pids)
        else:
          idle_seconds = round(max(0.0, now_mono - last_active_ts), 2)
      else:
        base_cpu_s = cpu_total_s
        base_io_bytes = io_total_bytes
        base_pids = set(tree_pids)
      _SW_LIVENESS_PREV.clear()
      _SW_LIVENESS_PREV.update({
          "ts": now_mono,
          "last_active_ts": last_active_ts,
          "cpu_time_s": cpu_total_s,
          "io_total_bytes": io_total_bytes,
          "pids": sorted(tree_pids),
          "baseline_cpu_s": base_cpu_s,
          "baseline_io_bytes": base_io_bytes,
          "baseline_pids": sorted(base_pids),
      })
    return {
        "available": True,
        "has_delta": has_delta,
        "process_count": len(tree_pids),
        "pids": sorted(tree_pids),
        "cpu_time_s": round(cpu_total_s, 4),
        "cpu_delta_s": cpu_delta_s,
        "io_total_bytes": io_total_bytes,
        "io_delta_bytes": io_delta_bytes,
        "sample_interval_s": sample_interval_s,
        "actively_working": actively_working,
        "idle_seconds": idle_seconds,
    }
  except Exception:
    return {"available": False, "process_count": 0, "actively_working": False}


def _snapshot_sw_modal_dialogs(
    target_pids, main_hwnd: int = 0
) -> dict[int, dict]:
  """Strictly read-only snapshot of visible `#32770` modal dialogs for SOLIDWORKS PIDs.

  Never posts window messages, clicks buttons, or mutates any window state.
  """
  if win32gui is None or win32process is None:
    return {}
  if isinstance(target_pids, int):
    pid_set = {target_pids} if target_pids > 0 else set()
  else:
    pid_set = {
        _safe_int(p, 0) for p in target_pids or () if _safe_int(p, 0) > 0
    }
  if not pid_set:
    return {}
  dialogs = {}

  def _enum_cb(hwnd, _):
    try:
      if not win32gui.IsWindowVisible(hwnd):
        return True
      if main_hwnd and int(hwnd) == main_hwnd:
        return True
      _, pid = win32process.GetWindowThreadProcessId(hwnd)
      if int(pid) not in pid_set:
        return True
      cls_name = win32gui.GetClassName(hwnd) or ""
      if cls_name != "#32770":
        return True
      raw_title = (win32gui.GetWindowText(hwnd) or "").strip()
      child_texts = []
      has_progress_ctrl = False
      dhc_mod = globals().get("daemon_http_core")
      read_hwnd_text = (
          getattr(dhc_mod, "read_win32_hwnd_text_readonly", None)
          if dhc_mod is not None
          else None
      )
      wm_probes_used = [0]
      wm_timed_out = [False]

      def _child_cb(ch, _):
        nonlocal has_progress_ctrl
        ccls_raw = ""
        try:
          ccls_raw = (win32gui.GetClassName(ch) or "").strip()
          if "progress" in ccls_raw.lower():
            has_progress_ctrl = True
        except Exception:
          pass
        try:
          ctxt = (win32gui.GetWindowText(ch) or "").strip()
          ccls_low = ccls_raw.lower()
          is_edit_like = ccls_low in (
              "edit",
              "combobox",
              "scintilla",
          ) or ccls_low.startswith("richedit")
          if (
              callable(read_hwnd_text)
              and (not ctxt or is_edit_like)
              and not wm_timed_out[0]
              and wm_probes_used[0] < 24
          ):
            wm_probes_used[0] += 1
            wm_txt = (
                read_hwnd_text(
                    ch,
                    class_name=ccls_raw,
                    max_chars=240,
                    timed_out_out=wm_timed_out,
                )
                or ""
            ).strip()
            if wm_txt:
              ctxt = wm_txt
          if ctxt and len(child_texts) < 12:
            child_texts.append(ctxt[:240])
        except Exception:
          pass
        return True

      try:
        win32gui.EnumChildWindows(hwnd, _child_cb, None)
      except Exception:
        pass
      if not raw_title and child_texts[:2] == ["Title", "Description"]:
        return True
      title_up = raw_title.upper()
      joined_up = " ".join(child_texts).upper()
      blocking_overrides = (
          "ERROR",
          "WARNING",
          "CONFIRM",
          "FAILED",
          "CANNOT",
          "OVERWRITE",
          "SAVE CHANGES",
          "LICENSE",
          "LARGE DESIGN REVIEW",
          "RECOVERY",
          "AUTO RECOVER",
      )
      if not any(
          ov in title_up or ov in joined_up for ov in blocking_overrides
      ):
        progress_title_tokens = (
            "PROGRESS",
            "MESHING",
            "SOLVING",
            "EXPORTING",
            "SAVING",
            "REBUILDING",
            "LOADING",
            "UPDATING",
            "CONVERTING",
            "TRANSLATING",
            "IMPORTING",
            "GENERATING",
            "COMPUTING",
            "PROCESSING",
            "PLEASE WAIT",
        )
        if (
            has_progress_ctrl
            or any(tok in title_up for tok in progress_title_tokens)
            or any(
                tok in joined_up for tok in ("MESHING", "SOLVING", "PROGRESS")
            )
        ):
          return True
      dialogs[int(hwnd)] = {
          "hwnd": int(hwnd),
          "pid": int(pid),
          "title": raw_title,
          "texts": child_texts[:8],
      }
    except Exception:
      pass
    return True

  try:
    win32gui.EnumWindows(_enum_cb, None)
  except Exception:
    pass
  return dialogs


def _collect_new_modal_dialogs(
    target_pids,
    baseline_hwnds=None,
    main_hwnd: int = 0,
    first_seen_map=None,
    now_t=None,
) -> list[dict]:
  """Returns newly opened `#32770` modal dialogs absent from `baseline_hwnds`."""
  t_now = time.time() if now_t is None else float(now_t)
  base_set = {int(h) for h in baseline_hwnds or ()}
  cur_map = _snapshot_sw_modal_dialogs(target_pids, main_hwnd=main_hwnd)
  new_items = []
  active_new = set()
  for hwnd in sorted(cur_map):
    if hwnd in base_set:
      continue
    active_new.add(hwnd)
    entry = dict(cur_map[hwnd])
    if first_seen_map is not None:
      t_first = first_seen_map.setdefault(hwnd, t_now)
      entry["age_s"] = round(max(0.0, t_now - float(t_first)), 2)
    else:
      entry["age_s"] = 0.0
    new_items.append(entry)
  if first_seen_map is not None:
    for old_h in list(first_seen_map):
      if old_h not in active_new:
        first_seen_map.pop(old_h, None)
  return new_items


def _get_observed_blocking_dialogs(req=None) -> list[dict]:
  """Returns currently observed newly-opened SOLIDWORKS modal dialogs (read-only)."""
  with _STATE_LOCK:
    base_hwnds = set(_STATE.get("exec_baseline_dialog_hwnds") or ())
    cached = list(_STATE.get("blocking_dialogs") or [])
    main_h = _safe_int(_STATE.get("sw_hwnd"), 0)
  if win32gui is None or win32process is None:
    return cached
  mon_pids = _resolve_monitored_sw_pids(req)
  if not mon_pids:
    return cached
  live = _collect_new_modal_dialogs(
      mon_pids, baseline_hwnds=base_hwnds, main_hwnd=main_h
  )
  if live:
    with _STATE_LOCK:
      _STATE["blocking_dialogs"] = live
    return live
  return cached


def _poll_protected_live_modals_once(seen_hwnd_since: dict) -> list[dict]:
  """Single strictly read-only modal poll iteration for `BRIDGE_ONLY`/live user sessions."""
  if bool(_STATE.get("busy", False)):
    mon_pids = _resolve_monitored_sw_pids()
    with _STATE_LOCK:
      base_hwnds = set(_STATE.get("exec_baseline_dialog_hwnds") or ())
      main_h = _safe_int(_STATE.get("sw_hwnd"), 0)
    new_dlgs = _collect_new_modal_dialogs(
        mon_pids,
        baseline_hwnds=base_hwnds,
        main_hwnd=main_h,
        first_seen_map=seen_hwnd_since,
        now_t=time.time(),
    )
    with _STATE_LOCK:
      _STATE["blocking_dialogs"] = new_dlgs
    return new_dlgs
  seen_hwnd_since.clear()
  with _STATE_LOCK:
    if _STATE.get("blocking_dialogs"):
      _STATE["blocking_dialogs"] = []
  return []


_DAEMON_STARTUP_MODAL_ALLOWLIST = (
    "JOURNAL FILE COULD NOT BE CREATED",
    "AUTO RECOVER WILL NOT WORK",
    "ANOTHER SESSION OF SOLIDWORKS",
)
_DAEMON_STARTUP_MODAL_DENYLIST = (
    "SAVE CHANGES",
    "OVERWRITE",
    "NEW SOLIDWORKS DOCUMENT",
    "DELETE",
    "CHECK OUT",
    "PDM",
)


def _dismiss_daemon_spawned_startup_modals_once(
    target_pid: int,
    main_hwnd: int = 0,
    dismissed_hwnds: dict[tuple[int, int], float] | None = None,
    *,
    retry_cooldown_s: float = 3.0,
    now_t: float | None = None,
) -> list[dict]:
  """Dismisses harmless startup modals strictly on daemon-spawned non-user PIDs."""
  clean_pid = _safe_int(target_pid, 0)
  if clean_pid <= 0 or win32gui is None or win32process is None:
    return []
  if (
      not _is_daemon_spawned_pid(clean_pid)
      or _is_user_owned_pid(clean_pid)
      or bool(_STATE.get("hosting_user_doc", False))
      or bool(_STATE.get("attached_existing_sw", False))
      or bool(_STATE.get("protect_user_session", False))
  ):
    return []
  dismissed_map = dismissed_hwnds if isinstance(dismissed_hwnds, dict) else {}
  eff_now = float(now_t) if now_t is not None else time.monotonic()
  eff_cooldown_s = max(0.0, float(retry_cooldown_s))
  visible_keys: set[tuple[int, int]] = set()
  dismissed_now: list[dict] = []
  wm_command = 0x0111
  id_ok = 1

  def _enum_cb(hwnd, _):
    try:
      h_int = int(hwnd)
      if not win32gui.IsWindowVisible(hwnd):
        return True
      if main_hwnd and h_int == main_hwnd:
        return True
      _, pid = win32process.GetWindowThreadProcessId(hwnd)
      if int(pid) != clean_pid:
        return True
      key = (h_int, clean_pid)
      visible_keys.add(key)
      prev_ts = dismissed_map.get(key)
      if prev_ts is not None and (eff_now - prev_ts) < eff_cooldown_s:
        return True
      cls_name = win32gui.GetClassName(hwnd) or ""
      if cls_name == "swWelcomeScreen":
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        dismissed_map[key] = eff_now
        dismissed_now.append({
            "hwnd": h_int,
            "pid": clean_pid,
            "class_name": cls_name,
            "title": "swWelcomeScreen",
        })
        return True
      if cls_name != "#32770":
        return True
      raw_title = (win32gui.GetWindowText(hwnd) or "").strip()
      child_texts: list[str] = []

      def _child_cb(ch, _):
        try:
          ctxt = (win32gui.GetWindowText(ch) or "").strip()
          if ctxt and len(child_texts) < 12:
            child_texts.append(ctxt[:120])
        except Exception:
          pass
        return True

      try:
        win32gui.EnumChildWindows(hwnd, _child_cb, None)
      except Exception:
        pass
      combined_up = f"{raw_title} {' '.join(child_texts)}".upper()
      if any(deny in combined_up for deny in _DAEMON_STARTUP_MODAL_DENYLIST):
        return True
      if any(allow in combined_up for allow in _DAEMON_STARTUP_MODAL_ALLOWLIST):
        user32.PostMessageW(hwnd, wm_command, id_ok, 0)
        dismissed_map[key] = eff_now
        dismissed_now.append({
            "hwnd": h_int,
            "pid": clean_pid,
            "class_name": cls_name,
            "title": raw_title,
            "texts": child_texts[:6],
        })
        print(
            f"[modal_killer w{WORKER_ID}] Dismissed daemon-spawned startup"
            f" dialog hwnd={h_int} pid={clean_pid} title={raw_title!r}"
            f" children={child_texts[:4]!r}",
            flush=True,
        )
    except Exception:
      pass
    return True

  try:
    win32gui.EnumWindows(_enum_cb, None)
  except Exception:
    pass
  for stale_key in [k for k in dismissed_map if k not in visible_keys]:
    dismissed_map.pop(stale_key, None)
  return dismissed_now


def _modal_dialog_killer_loop():
  """Continuously close unexpected modal error/warning popups owned strictly by this worker's SLDWORKS PID."""
  WM_COMMAND = 0x0111
  IDOK = 1
  IDYES = 6
  seen_hwnd_since = {}
  dismissed_startup_hwnds: dict[tuple[int, int], float] = {}
  keyword_triggers = (
      "ERROR",
      "WARNING",
      "RECOVERY",
      "REBUILD",
      "SAVE",
      "MEMORY",
      "SERVER BUSY",
      "MICROSOFT VISUAL C++",
      "LARGE DESIGN REVIEW",
  )
  while True:
    time.sleep(0.45)
    if (
        bool(_STATE.get("hosting_user_doc", False))
        or bool(_STATE.get("protect_user_session", False))
        or BRIDGE_ONLY
    ):
      if (
          BRIDGE_ONLY
          and not bool(_STATE.get("hosting_user_doc", False))
          and not bool(_STATE.get("protect_user_session", False))
          and not bool(_STATE.get("attached_existing_sw", False))
      ):
        cand_spawn_pid = _safe_int(_STATE.get("spawning_pid"), 0) or _safe_int(
            _STATE.get("sw_pid"), 0
        )
        if (
            cand_spawn_pid > 0
            and _is_daemon_spawned_pid(cand_spawn_pid)
            and not _is_user_owned_pid(cand_spawn_pid)
        ):
          _dismiss_daemon_spawned_startup_modals_once(
              cand_spawn_pid,
              main_hwnd=_safe_int(_STATE.get("sw_hwnd"), 0),
              dismissed_hwnds=dismissed_startup_hwnds,
          )
      _poll_protected_live_modals_once(seen_hwnd_since)
      continue
    target_pid = int(
        _STATE.get("sw_pid", 0) or _STATE.get("spawning_pid", 0) or 0
    )
    if target_pid <= 0:
      continue
    main_hwnd = int(_STATE.get("sw_hwnd", 0) or 0)
    is_busy = bool(_STATE.get("busy", False))
    now_t = time.time()
    active_hwnds = set()

    def _cb(hwnd, _):
      try:
        if not win32gui.IsWindowVisible(hwnd):
          return True
        if main_hwnd and int(hwnd) == main_hwnd:
          return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid != target_pid:
          return True
        cls_name = win32gui.GetClassName(hwnd) or ""
        if cls_name == "swWelcomeScreen":
          user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
          return True
        if cls_name != "#32770":
          return True
        active_hwnds.add(int(hwnd))
        t_first = seen_hwnd_since.setdefault(int(hwnd), now_t)
        age_s = now_t - t_first
        raw_title = win32gui.GetWindowText(hwnd) or ""
        title = raw_title.upper()
        has_progress_bar = (
            "PROGRESS" in title
            and "ERROR" not in title
            and "WARNING" not in title
        )
        child_texts = []
        if not has_progress_bar:

          def _child_cb(ch, _):
            nonlocal has_progress_bar
            try:
              ccls = (win32gui.GetClassName(ch) or "").lower()
              ctxt = (win32gui.GetWindowText(ch) or "").strip()
              if ctxt:
                child_texts.append(ctxt[:80])
              if "progress" in ccls or any(
                  w in ctxt.upper() for w in ("PROGRESS", "MESHING", "SOLVING")
              ):
                has_progress_bar = True
            except Exception:
              pass
            return True

          try:
            win32gui.EnumChildWindows(hwnd, _child_cb, None)
          except Exception:
            pass
        # Ignore uninitialized SolidWorks notification toast templates (title=='' with placeholder children)
        if not raw_title and child_texts[:2] == ["Title", "Description"]:
          return True
        joined_children_up = " ".join(child_texts).upper()
        is_large_design_review = (
            "LARGE DESIGN REVIEW" in title
            or "LARGE DESIGN REVIEW" in joined_children_up
        )
        is_startup_popup = is_large_design_review or any(
            k in joined_children_up
            for k in (
                "JOURNAL FILE",
                "AUTO RECOVER",
                "ANOTHER SESSION",
                "RECOVERY",
                "LARGE DESIGN REVIEW",
            )
        )
        active_timeout_s = (
            _resolve_com_exec_timeout_s(
                _STATE.get("job_timeout_s"),
                default_s=DEFAULT_COM_EXEC_TIMEOUT_S,
            )
            if is_busy
            else 65.0
        )
        progress_grace_s = max(65.0, active_timeout_s - 15.0)
        if is_large_design_review:
          has_progress_bar = False
        if has_progress_bar and age_s < progress_grace_s:
          return True
        min_wait_s = 0.0 if is_startup_popup else (1.0 if is_busy else 4.0)
        if age_s < min_wait_s:
          return True
        if (
            is_startup_popup
            or is_busy
            or any(k in title for k in keyword_triggers)
            or age_s >= 6.0
        ):
          user32.PostMessageW(hwnd, WM_COMMAND, IDOK, 0)
          if not is_large_design_review:
            user32.PostMessageW(hwnd, WM_COMMAND, IDYES, 0)
          if age_s >= (3.5 if is_busy else 8.0):
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
          print(
              f"[modal_killer w{WORKER_ID}] Dismissed #32770 hwnd={hwnd}"
              f" pid={pid} age={age_s:.1f}s title={raw_title!r}"
              f" children={child_texts[:4]!r}",
              flush=True,
          )
      except Exception:
        pass
      return True

    try:
      win32gui.EnumWindows(_cb, None)
      for old_h in list(seen_hwnd_since):
        if old_h not in active_hwnds:
          seen_hwnd_since.pop(old_h, None)
    except Exception:
      pass


def _get_dpi_scale(hwnd: int) -> float:
  try:
    dpi_sys = (
        int(user32.GetDpiForSystem())
        if hasattr(user32, "GetDpiForSystem")
        else 96
    )
    dpi_win = (
        int(user32.GetDpiForWindow(hwnd))
        if (hwnd and hasattr(user32, "GetDpiForWindow"))
        else 96
    ) or 96
    return max(1.0, float(dpi_sys) / float(dpi_win))
  except Exception:
    return 1.0


def _ensure_window_unminimized(
    hwnd: int, preserve_window_layout: bool = False
) -> None:
  if not hwnd:
    return
  if preserve_window_layout:
    try:
      if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    except Exception:
      pass
    return
  try:
    if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
      user32.ShowWindow(hwnd, SW_RESTORE)
    else:
      user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    scale = _get_dpi_scale(hwnd)
    scr_w = max(1600, int(user32.GetSystemMetrics(0) or 1920))
    scr_h = max(1000, int(user32.GetSystemMetrics(1) or 1080))
    phys_w = min(scr_w, int(round(1600 * scale)))
    phys_h = min(max(960, scr_h - 64), int(round(1000 * scale)))
    user32.MoveWindow(hwnd, 0, 0, phys_w, phys_h, True)
  except Exception:
    pass

  # Collapse the right-side "Auto Hider" Task Pane container on isolated pool workers only
  def _hide_tp_cb(ch, _):
    try:
      if (
          win32gui.IsWindowVisible(ch)
          and win32gui.GetWindowText(ch) == "Auto Hider"
      ):
        user32.ShowWindow(ch, 0)
    except Exception:
      pass
    return True

  try:
    win32gui.EnumChildWindows(hwnd, _hide_tp_cb, None)
  except Exception:
    pass


def _is_blank_sw_shell_image(img) -> bool:
  """Returns True if `img` shows an un-rendered SolidWorks shell (no MDI viewport/tree)."""
  try:
    from PIL import ImageStat

    w, h = img.size
    if w < 300 or h < 220:
      return True
    vp = img.crop((int(w * 0.25), int(h * 0.20), int(w * 0.90), int(h * 0.85)))
    vp_stat = ImageStat.Stat(vp)
    vp_mean = sum(vp_stat.mean[:3]) / (3.0 * 255.0)
    vp_std = sum(vp_stat.stddev[:3]) / (3.0 * 255.0)
    if vp_std < 0.008:
      return True
    tree = img.crop(
        (max(6, int(w * 0.035)), int(h * 0.22), int(w * 0.14), int(h * 0.55))
    )
    tree_stat = ImageStat.Stat(tree)
    tree_std = sum(tree_stat.stddev[:3]) / (3.0 * 255.0)
    if vp_mean > 0.88 and vp_std < 0.105 and tree_std < 0.035:
      return True
    return False
  except Exception:
    return False


def _flush_sw_mdi_and_opengl_for_capture(
    hwnd: int,
    force_activate: bool = False,
    preserve_window_layout: bool = False,
) -> bool:
  """Flushes SolidWorks MDI window visibility, OpenGL redraw, and Win32 STA paint queue."""
  has_doc = False
  sw_inst = _STATE.get("sw_app")
  if sw_inst is not None:
    try:
      sw_inst.CommandInProgress = False
      if not preserve_window_layout:
        sw_inst.Visible = True
        sw_inst.DocumentVisible(True, 1)
        sw_inst.DocumentVisible(True, 2)
    except Exception:
      pass
    try:
      adoc = _call_or_val(sw_inst.ActiveDoc)
      if adoc is not None:
        has_doc = True
        if force_activate and not preserve_window_layout:
          try:
            adoc.Visible = True
          except Exception:
            pass
          try:
            p_str = str(_call_or_val(adoc.GetPathName) or "").strip()
            t_str = str(_call_or_val(adoc.GetTitle) or "").strip()
            err_v = win32com.client.VARIANT(
                pythoncom.VT_BYREF | pythoncom.VT_I4, 0
            )
            for cand_nm in (
                t_str,
                os.path.basename(p_str),
                os.path.splitext(os.path.basename(p_str))[0],
            ):
              if cand_nm:
                try:
                  sw_inst.ActivateDoc3(cand_nm, False, 2, err_v)
                except Exception:
                  pass
          except Exception:
            pass
          try:
            adoc.ViewZoomtofit2()
          except Exception:
            pass
        if not preserve_window_layout:
          try:
            _av_fl = _call_or_val(getattr(adoc, "ActiveView", None))
            if _av_fl is not None:
              _av_fl.EnableGraphicsUpdate = True
          except Exception:
            pass
          try:
            _fm_fl = _call_or_val(getattr(adoc, "FeatureManager", None))
            if _fm_fl is not None:
              _fm_fl.EnableFeatureTree = True
              _fm_fl.EnableFeatureTreeWindow = True
          except Exception:
            pass
        try:
          adoc.GraphicsRedraw2()
        except Exception:
          pass
    except Exception:
      pass
  try:
    pythoncom.PumpWaitingMessages()
  except Exception:
    pass
  if hwnd > 0:
    try:
      user32.RedrawWindow(hwnd, None, 0, 0x0001 | 0x0080 | 0x0100)
    except Exception:
      pass
  try:
    pythoncom.PumpWaitingMessages()
  except Exception:
    pass
  return has_doc


def capture_window_png_bytes(
    hwnd: int = 0, preserve_window_layout: bool = False
) -> bytes:
  """Capture full un-occluded DirectX/OpenGL window buffer via Win32 PrintWindow(PW_RENDERFULLCONTENT=2)."""
  from PIL import Image

  own_hwnd = int(_STATE.get("sw_hwnd", 0) or 0)
  if not hwnd:
    hwnd = own_hwnd
  elif own_hwnd != int(hwnd):
    # Never resize, move, unmaximize, or collapse panes on an attached user window!
    preserve_window_layout = True
  if not preserve_window_layout:
    target_pid = int(_STATE.get("sw_pid", 0) or 0)
    if hwnd > 0 and target_pid > 0:
      try:
        _, owner_pid = win32process.GetWindowThreadProcessId(hwnd)
        if int(owner_pid) != target_pid:
          hwnd = 0
      except Exception:
        pass
    if hwnd <= 0 and target_pid > 0:
      hwnd = _find_hwnd_for_pid(target_pid)
      if hwnd > 0:
        _STATE["sw_hwnd"] = hwnd
  _ensure_window_unminimized(
      hwnd, preserve_window_layout=preserve_window_layout
  )

  class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]

  class BITMAPINFOHEADER(ctypes.Structure):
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

  rc = RECT()
  user32.GetWindowRect(hwnd, ctypes.byref(rc))
  w_phys = max(1, rc.right - rc.left)
  h_phys = max(1, rc.bottom - rc.top)
  if (w_phys < 400 or h_phys < 300) and not preserve_window_layout:
    rebound_hwnd = 0
    sw_inst = _STATE.get("sw_app")
    if sw_inst is not None:
      try:
        frame = _call_or_val(sw_inst.Frame)
        if frame is not None:
          cand = int(_call_or_val(frame.GetHWnd))
          if cand > 0 and cand != hwnd:
            rebound_hwnd = cand
      except Exception:
        pass
    if not rebound_hwnd and _STATE.get("sw_pid", 0):
      rebound_hwnd = _find_hwnd_for_pid(int(_STATE["sw_pid"]))
    if rebound_hwnd and rebound_hwnd != hwnd:
      hwnd = rebound_hwnd
      _STATE["sw_hwnd"] = hwnd
      _ensure_window_unminimized(
          hwnd, preserve_window_layout=preserve_window_layout
      )
      user32.GetWindowRect(hwnd, ctypes.byref(rc))
      w_phys = max(1, rc.right - rc.left)
      h_phys = max(1, rc.bottom - rc.top)

  def _grab_pil_once(target_h: int):
    user32.GetWindowRect(target_h, ctypes.byref(rc))
    wp = max(1, rc.right - rc.left)
    hp = max(1, rc.bottom - rc.top)
    sc = _get_dpi_scale(target_h)
    lw = max(1, int(round(wp / sc)))
    lh = max(1, int(round(hp / sc)))
    hdc = user32.GetWindowDC(target_h)
    mdc = gdi32.CreateCompatibleDC(hdc)
    bm = gdi32.CreateCompatibleBitmap(hdc, lw, lh)
    gdi32.SelectObject(mdc, bm)
    user32.PrintWindow(target_h, mdc, PW_RENDERFULLCONTENT)
    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = lw
    bmi.biHeight = -lh
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0
    buf = ctypes.create_string_buffer(lw * lh * 4)
    gdi32.GetDIBits(mdc, bm, 0, lh, buf, ctypes.byref(bmi), 0)
    gdi32.DeleteObject(bm)
    gdi32.DeleteDC(mdc)
    user32.ReleaseDC(target_h, hdc)
    im = Image.frombuffer("RGBA", (lw, lh), buf, "raw", "BGRA", 0, 1).convert(
        "RGB"
    )
    bb = im.getbbox()
    if bb and bb[2] >= 600 and bb[3] >= 400 and (bb[2] < lw or bb[3] < lh):
      im = im.crop((0, 0, bb[2], bb[3]))
    return im

  has_active_doc = _flush_sw_mdi_and_opengl_for_capture(
      hwnd, force_activate=False, preserve_window_layout=preserve_window_layout
  )
  img = _grab_pil_once(hwnd)
  if has_active_doc and _is_blank_sw_shell_image(img):
    for wait_s in (0.15, 0.35, 0.65, 1.0):
      _flush_sw_mdi_and_opengl_for_capture(
          hwnd,
          force_activate=True,
          preserve_window_layout=preserve_window_layout,
      )
      time.sleep(wait_s)
      _flush_sw_mdi_and_opengl_for_capture(
          hwnd,
          force_activate=False,
          preserve_window_layout=preserve_window_layout,
      )
      img = _grab_pil_once(hwnd)
      if not _is_blank_sw_shell_image(img):
        break

  bio = io.BytesIO()
  img.save(bio, format="PNG")
  return bio.getvalue()


_SW_LICENSE_DEFAULT_PORT = 25734
_SW_INTERNAL_LICENSE_ENV_VARS = ("SW_D_LICENSE_FILE",)
_SW_LICENSE_ENV_VARS = ("SW_D_LICENSE_FILE", "LM_LICENSE_FILE")
_SW_INTERNAL_LICENSE_REGISTRY_VALUES = (
    ("HKLM", r"SOFTWARE\FLEXlm License Manager", "SW_D_LICENSE_FILE"),
    ("HKCU", r"Software\FLEXlm License Manager", "SW_D_LICENSE_FILE"),
)
_SW_LICENSE_REGISTRY_VALUES = (
    ("HKLM", r"SOFTWARE\FLEXlm License Manager", "SW_D_LICENSE_FILE"),
    ("HKCU", r"Software\FLEXlm License Manager", "SW_D_LICENSE_FILE"),
    ("HKLM", r"SOFTWARE\FLEXlm License Manager", "LM_LICENSE_FILE"),
    ("HKCU", r"Software\FLEXlm License Manager", "LM_LICENSE_FILE"),
)
_SW_VPN_TUNNEL_EXE = r"C:\Program Files\VpnClient\vpn_tunnel.exe"


def _is_sw_external_mode(env: Mapping[str, str] | None = None) -> bool:
  """Returns True when running in external (non-corp) mode."""
  if env is not None and "GEMCAD_EXTERNAL_MODE" in env:
    raw_flag = str(env.get("GEMCAD_EXTERNAL_MODE") or "").strip().lower()
  else:
    raw_flag = str(os.environ.get("GEMCAD_EXTERNAL_MODE") or "").strip().lower()
  if raw_flag in ("1", "true", "yes", "on"):
    return True
  if corp_overlay is not None and hasattr(corp_overlay, "is_external_mode"):
    try:
      return bool(corp_overlay.is_external_mode(env=env))
    except TypeError:
      return bool(corp_overlay.is_external_mode())
    except Exception:
      return True
  return True


def _resolve_sw_default_license_endpoints(
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[str, int], ...]:
  """Returns corporate fallback endpoints only when running in internal mode."""
  if _is_sw_external_mode(env=env):
    return ()
  if corp_overlay is not None and hasattr(
      corp_overlay, "get_corp_default_license_endpoints"
  ):
    try:
      eps = tuple(
          corp_overlay.get_corp_default_license_endpoints("solidworks", env=env)
      )
    except TypeError:
      eps = tuple(corp_overlay.get_corp_default_license_endpoints("solidworks"))
    if eps:
      return eps
  return ()


def _build_sw_license_preflight_spec(
    *,
    timeout_s: float = 1.5,
    env: Mapping[str, str] | None = None,
    positive_ttl_s: float | None = None,
    negative_ttl_s: float | None = None,
) -> Any:
  default_eps = _resolve_sw_default_license_endpoints(env=env)
  # When corporate SOLIDWORKS defaults apply (internal mode), avoid letting a
  # generic `LM_LICENSE_FILE` (often pointing to NX, Creo, or Allegro on
  # multi-CAD workstations) shadow SOLIDWORKS's corporate triad.
  use_sw_specific_only = bool(default_eps)
  spec_kwargs: dict[str, Any] = {
      "suite": "solidworks",
      "env_vars": (
          _SW_INTERNAL_LICENSE_ENV_VARS
          if use_sw_specific_only
          else _SW_LICENSE_ENV_VARS
      ),
      "registry_values": (
          _SW_INTERNAL_LICENSE_REGISTRY_VALUES
          if use_sw_specific_only
          else _SW_LICENSE_REGISTRY_VALUES
      ),
      "default_port": _SW_LICENSE_DEFAULT_PORT,
      "default_endpoints": default_eps,
      "allow_default_endpoints_when_unconfigured": bool(default_eps),
      "timeout_s": max(0.05, min(5.0, float(timeout_s))),
  }
  if positive_ttl_s is not None:
    spec_kwargs["positive_ttl_s"] = positive_ttl_s
  if negative_ttl_s is not None:
    spec_kwargs["negative_ttl_s"] = negative_ttl_s
  return license_preflight.LicensePreflightSpec(**spec_kwargs)


def _check_flexlm_fast(
    timeout_s: float = 1.5,
    *,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    has_live_session: bool = False,
    env: Mapping[str, str] | None = None,
    read_registry_fn: Any = None,
    probe_fn: Any = None,
    now_fn: Any = None,
) -> tuple[bool, dict]:
  """Runs bounded `<1.5s` parallel TCP preflight for SOLIDWORKS network licenses.

  Discovers SolidNetWork license servers from `SW_D_LICENSE_FILE` (plus generic
  `LM_LICENSE_FILE` when no corporate defaults apply) and Windows Registry
  (`HKLM`/`HKCU` FLEXlm License Manager) via `license_preflight`, falling back
  to corp endpoints ONLY in internal mode. Strictly fails open for live ROT
  sessions, external/standalone serial-number installations with no configured
  network servers, nodelocked `.lic` files, and hermetic unit tests
  (`TEST_TMPDIR`).
  """
  if license_preflight is not None:
    custom_probe_no_clock = callable(probe_fn) and now_fn is None
    spec = _build_sw_license_preflight_spec(
        timeout_s=timeout_s,
        env=env,
        positive_ttl_s=0.0 if custom_probe_no_clock else None,
        negative_ttl_s=0.0 if custom_probe_no_clock else None,
    )
    res = license_preflight.check_license_preflight(
        spec,
        env=env,
        read_registry_fn=read_registry_fn,
        force_refresh=bool(force_refresh or custom_probe_no_clock),
        allow_in_tests=allow_in_tests,
        has_live_session=has_live_session,
        probe_fn=probe_fn,
        now_fn=now_fn,
    )
    return bool(res.get("ok", True)), res

  # Fail-open fallback when license_preflight.py is unavailable.
  return True, {
      "status": "skipped",
      "ok": True,
      "reachable": True,
      "suite": "solidworks",
      "skipped_reason": "license_preflight_unavailable",
      "checked_endpoints": [],
      "elapsed_ms": 0.0,
      "cache_hit": False,
  }


def _is_pool_scratch_path(path_str: str) -> bool:
  """Return True for empty paths or internal C:\\sw_pool scratch/sandbox/upload paths."""
  raw = str(path_str or "").strip()
  if not raw:
    return True
  norm = os.path.normcase(os.path.normpath(raw))
  scratch_prefixes = (
      os.path.normcase(r"C:\sw_pool\worker_"),
      os.path.normcase(r"C:\sw_pool\gemcad_sandboxes"),
      os.path.normcase(r"C:\sw_pool\gemcad_uploads"),
      os.path.normcase(r"C:\sw_pool\tmp"),
      os.path.normcase(os.path.normpath(WORKER_TEMP_DIR)),
  )
  return any(norm.startswith(pfx) for pfx in scratch_prefixes)


def _is_active_com_gen() -> bool:
  """Return False when executing on a superseded STA COM worker thread."""
  cur_thr = threading.current_thread()
  guard = getattr(cur_thr, "_gemcad_is_cur_gen", None)
  if callable(guard):
    return bool(guard())
  return True


def _update_state_if_active_com_gen(
    bind_sys_sw: bool = False, **updates: Any
) -> bool:
  """Apply `_STATE` updates only if the current STA COM thread generation is active."""
  cur_thr = threading.current_thread()
  setter = getattr(cur_thr, "_gemcad_set_state_if_cur_gen", None)
  if callable(setter):
    return bool(setter(bind_sys_sw=bind_sys_sw, **updates))
  if not _is_active_com_gen():
    return False
  with _STATE_LOCK:
    _STATE.update(updates)
    if bind_sys_sw:
      if "sw_app" in updates:
        sys._bound_worker_sw_app = updates["sw_app"]
      if "sw_pid" in updates:
        sys._bound_worker_sw_pid = updates["sw_pid"]
  return True


def _inspect_external_user_docs(sw_app, write_state: bool = True) -> list[str]:
  """Inspect `sw_app` for external user documents opened in this worker (e.g.

  via Explorer DDE).
  """
  ext_paths: list[str] = []
  if sw_app is not None:
    seen_p = set()
    try:
      adoc = _call_or_val(sw_app.ActiveDoc)
      if adoc is not None:
        ap = str(_call_or_val(adoc.GetPathName) or "").strip()
        if ap and not _is_pool_scratch_path(ap):
          seen_p.add(os.path.normcase(ap))
          ext_paths.append(ap)
    except Exception:
      pass
    try:
      cur = _call_or_val(sw_app.GetFirstDocument)
      guard = 0
      while cur is not None and guard < 64:
        guard += 1
        try:
          cp = str(_call_or_val(cur.GetPathName) or "").strip()
          if cp and not _is_pool_scratch_path(cp):
            nk = os.path.normcase(cp)
            if nk not in seen_p:
              seen_p.add(nk)
              ext_paths.append(cp)
        except Exception:
          pass
        try:
          cur = _call_or_val(cur.GetNext)
        except Exception:
          break
    except Exception:
      pass
  if write_state:
    if not _is_active_com_gen():
      return ext_paths
    if ext_paths:
      _ext_pid = 0
      if sw_app is not None:
        try:
          _ext_pid = _safe_int(_call_or_val(sw_app.GetProcessID), 0)
        except Exception:
          _ext_pid = 0
      if _ext_pid <= 0:
        _ext_pid = _safe_int(_STATE.get("sw_pid"), 0)
      _record_user_owned_pid(_ext_pid)
    _update_state_if_active_com_gen(
        hosting_user_doc=(
            bool(ext_paths) or bool(_STATE.get("attached_existing_sw", False))
        ),
        hosted_user_doc_paths=ext_paths,
    )
  return ext_paths


def _pid_has_external_user_doc(pid: int) -> bool:
  """Return True if `pid` is user-owned or holds any external user document that must never be closed or killed."""
  clean_pid = _safe_int(pid, 0)
  if clean_pid <= 0:
    return False
  if _is_user_owned_pid(clean_pid):
    return True
  if clean_pid == _safe_int(_STATE.get("sw_pid"), 0) and (
      bool(_STATE.get("hosting_user_doc", False))
      or bool(_STATE.get("attached_existing_sw", False))
  ):
    _record_user_owned_pid(clean_pid)
    return True
  try:
    pythoncom.CoInitialize()
    disp = _bind_rot_pid(clean_pid)
    if disp is not None and _inspect_external_user_docs(
        disp, write_state=False
    ):
      _record_user_owned_pid(clean_pid)
      return True
  except Exception:
    pass
  return False


def _bind_rot_pid(target_pid: int):
  """Bind exclusively to a specific SLDWORKS.exe process via its ROT moniker `SolidWorks_PID_<pid>`."""
  if target_pid <= 0:
    return None
  target_moniker = f"SolidWorks_PID_{target_pid}"
  ctx = pythoncom.CreateBindCtx(0)
  rot = pythoncom.GetRunningObjectTable()
  for mk in rot.EnumRunning():
    try:
      name = str(mk.GetDisplayName(ctx, None) or "").lstrip("!")
      if name == target_moniker:
        raw_obj = rot.GetObject(mk)
        disp = win32com.client.Dispatch(
            raw_obj.QueryInterface(pythoncom.IID_IDispatch)
        )
        actual_pid = int(_call_or_val(disp.GetProcessID))
        if actual_pid == target_pid:
          return disp
    except Exception:
      pass
  return None


def _try_bind_existing_sw_app():
  """Scan the Windows ROT for an already-open SLDWORKS.exe not owned by another pool worker and bind to it without launching a new instance."""
  try:
    pythoncom.CoInitialize()
    other_worker_pids = set()
    for pf_cand in glob.glob(r"C:\sw_pool\worker_*\sw_pid.txt"):
      try:
        cand_dir = os.path.basename(os.path.dirname(pf_cand))
        if cand_dir == f"worker_{WORKER_ID}":
          continue
        with open(pf_cand, "r", encoding="utf-8") as pf_f:
          cpid = int(pf_f.read().strip())
          if cpid > 0:
            other_worker_pids.add(cpid)
      except Exception:
        pass
    with _STATE_LOCK:
      detached_pids = set(_DETACHED_USER_PIDS)
    ctx = pythoncom.CreateBindCtx(0)
    rot = pythoncom.GetRunningObjectTable()
    best_disp = None
    best_pid = 0
    best_has_doc = False
    for mk in rot.EnumRunning():
      try:
        name = str(mk.GetDisplayName(ctx, None) or "").lstrip("!")
        if not name.startswith("SolidWorks_PID_"):
          continue
        cand_pid = int(name.split("SolidWorks_PID_", 1)[1])
        if (
            cand_pid <= 0
            or cand_pid in other_worker_pids
            or cand_pid in detached_pids
        ):
          continue
        raw_obj = rot.GetObject(mk)
        disp = win32com.client.Dispatch(
            raw_obj.QueryInterface(pythoncom.IID_IDispatch)
        )
        actual_pid = int(_call_or_val(disp.GetProcessID))
        if (
            actual_pid <= 0
            or actual_pid in other_worker_pids
            or actual_pid in detached_pids
        ):
          continue
        has_doc = False
        try:
          has_doc = (_call_or_val(disp.ActiveDoc) is not None) or bool(
              _inspect_external_user_docs(disp, write_state=False)
          )
        except Exception:
          pass
        if best_disp is None or (has_doc and not best_has_doc):
          best_disp = disp
          best_pid = actual_pid
          best_has_doc = has_doc
      except Exception:
        pass
    if best_disp is not None and best_pid > 0:
      if not _is_active_com_gen():
        return None
      hwnd = 0
      try:
        frame = _call_or_val(best_disp.Frame)
        if frame is not None:
          hwnd = int(_call_or_val(frame.GetHWnd))
      except Exception:
        pass
      if not hwnd:
        hwnd = _find_hwnd_for_pid(best_pid)
      if not _update_state_if_active_com_gen(
          attached_existing_sw=True, attached_user_sw_pid=best_pid
      ):
        return None
      _record_user_owned_pid(best_pid)
      _configure_bound_sw_app(
          best_disp, best_pid, hwnd, preserve_user_session=True
      )
      if not _is_active_com_gen():
        return None
      return best_disp
  except Exception:
    pass
  return None


@contextlib.contextmanager
def _stagger_sw_spawn_lock():
  """Serialize `subprocess.Popen([sw_exe])` launches across workers with a 2.5s stagger so concurrent startups never collide on HKCU/OpenGL cache (`0xC0000005`)."""
  lock_path = r"C:\sw_pool\sw_spawn.excl"
  deadline_s = time.time() + 45.0
  acquired = False
  while time.time() < deadline_s:
    try:
      lfd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
      os.write(lfd, str(os.getpid()).encode("ascii"))
      os.close(lfd)
      acquired = True
      break
    except FileExistsError:
      try:
        if time.time() - os.path.getmtime(lock_path) > 8.0:
          os.remove(lock_path)
          continue
      except OSError:
        pass
      time.sleep(0.15)
  try:
    yield
    if acquired:
      time.sleep(2.5)
  finally:
    if acquired:
      try:
        os.remove(lock_path)
      except OSError:
        pass


def _discover_sw_exe_and_cos_dll(sw_app=None) -> tuple[str, str]:
  sw_exe = ""
  cos_dll = ""
  try:
    import sw_client_capabilities as _sw_cap

    inst = _sw_cap.discover_sw_installation(sw_app)
    sw_exe = str(inst.get("executable_path") or "")
    cos_dll = str(_sw_cap.discover_addin_dll("SldWorks.Simulation") or "")
  except Exception:
    pass
  if not sw_exe or not os.path.isfile(sw_exe):
    for cand in sorted(
        glob.glob(r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS\SLDWORKS.exe"),
        reverse=True,
    ):
      if os.path.isfile(cand):
        sw_exe = cand
        break
  if not sw_exe:
    sw_exe = r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe"
  if not cos_dll or not os.path.isfile(cos_dll):
    cand_c = os.path.join(os.path.dirname(sw_exe), "Simulation", "cosworks.dll")
    if os.path.isfile(cand_c):
      cos_dll = cand_c
  return sw_exe, cos_dll


def _ensure_sim_addin_loaded(sw_app) -> None:
  try:
    rev = str(_call_or_val(sw_app.RevisionNumber) or "")
    maj = int(rev.split(".")[0]) if rev and rev.split(".")[0].isdigit() else 0
  except Exception:
    maj = 0
  progids = ([f"SldWorks.Simulation.{maj - 15}"] if maj > 15 else []) + [
      "SldWorks.Simulation"
  ]
  for pid in progids:
    try:
      if sw_app.GetAddInObject(pid) is not None:
        return
    except Exception:
      pass
  _, cos_dll = _discover_sw_exe_and_cos_dll(sw_app)
  if cos_dll and os.path.exists(cos_dll):
    try:
      sw_app.CommandInProgress = False
      sw_app.LoadAddIn(cos_dll)
    except Exception:
      pass
    try:
      sw_app.CommandInProgress = True
    except Exception:
      pass


def _ensure_motion_addin_loaded(sw_app) -> None:
  try:
    if r"C:\sw_pool" not in sys.path:
      sys.path.insert(0, r"C:\sw_pool")
    import sw_client_capabilities as _sw_cap_m

    _sw_cap_m.probe_or_load_sw_addin(
        sw_app,
        title_keywords=("SOLIDWORKS Motion", "Motion"),
        dll_rel_candidates=(
            r"Motion\swmotionaddin.dll",
            r"Motion\cmotionsw_wrapper.dll",
            "swmotionaddin.dll",
        ),
        progid_candidates=("SolidWorks.Motion", "SldWorks.MotionStudy"),
        load_if_needed=True,
    )
  except Exception:
    pass


def _configure_bound_sw_app(
    sw_app, pid: int, hwnd: int, preserve_user_session: bool = False
) -> None:
  if not _is_active_com_gen():
    return
  ext_docs = _inspect_external_user_docs(sw_app)
  if not _is_active_com_gen():
    return
  has_user_doc = (
      bool(ext_docs)
      or bool(preserve_user_session)
      or bool(_STATE.get("attached_existing_sw", False))
      or _is_user_owned_pid(pid)
  )
  if has_user_doc:
    _record_user_owned_pid(pid)
    if not _update_state_if_active_com_gen(hosting_user_doc=True):
      return
  if not _is_active_com_gen():
    return
  try:
    sw_app.Visible = True
  except Exception:
    pass
  if not has_user_doc:
    if not _is_active_com_gen():
      return
    try:
      sw_app.CloseAllDocuments(True)
    except Exception:
      pass
  if not _is_active_com_gen():
    return
  _ensure_sim_addin_loaded(sw_app)
  if not has_user_doc and not BRIDGE_ONLY:
    _ensure_motion_addin_loaded(sw_app)
  try:
    sw_app.CommandInProgress = False
    sw_app.Visible = True
    sw_app.DocumentVisible(True, 1)
    sw_app.DocumentVisible(True, 2)
  except Exception:
    pass
  if not has_user_doc and not BRIDGE_ONLY:
    try:
      sw_app.SetUserPreferenceToggle(0, False)
      sw_app.SetUserPreferenceToggle(2, False)
    except Exception:
      pass
    try:
      sw_app.SetCurrentWorkingDirectory(WORK_DIR)
    except Exception:
      pass
  _ensure_window_unminimized(hwnd, preserve_window_layout=has_user_doc)
  try:
    rev_str = str(_call_or_val(sw_app.RevisionNumber))
  except Exception:
    rev_str = "32.5.0"
  if bool(preserve_user_session) or bool(
      _STATE.get("attached_existing_sw", False)
  ):
    eff_att_pid = pid
  else:
    eff_att_pid = 0
  _update_state_if_active_com_gen(
      bind_sys_sw=True,
      sw_app=sw_app,
      sw_pid=pid,
      attached_user_sw_pid=eff_att_pid,
      last_preserved_user_pid=0,
      sw_hwnd=hwnd,
      sw_revision=rev_str,
      warming_up=False,
      last_warmup_error="",
  )


def _init_or_get_sw_app(
    force_new: bool = False,
    bind_existing_if_open: bool = True,
):
  _gen_active_fn = globals().get("_is_active_com_gen")
  _gen_set_fn = globals().get("_update_state_if_active_com_gen")

  def _gen_active() -> bool:
    return bool(_gen_active_fn()) if callable(_gen_active_fn) else True

  def _set_gen_state(bind_sys_sw: bool = False, **updates: Any) -> bool:
    if callable(_gen_set_fn):
      return bool(_gen_set_fn(bind_sys_sw=bind_sys_sw, **updates))
    _STATE.update(updates)
    return True

  if not _gen_active():
    return None
  pythoncom.CoInitialize()
  pid_file = os.path.join(WORK_DIR, "sw_pid.txt")
  sw_app = _STATE.get("sw_app")
  if sw_app is not None and not force_new:
    try:
      pid = int(_call_or_val(sw_app.GetProcessID))
      if pid > 0:
        _inspect_external_user_docs(sw_app)
        if not _gen_active():
          return None
        return sw_app
    except Exception:
      _set_gen_state(sw_app=None)

  # Reattach to this worker's previously spawned isolated PID if still alive in ROT (with healthy sldProcMon.exe)
  if not force_new and os.path.exists(pid_file):
    if not _gen_active():
      return None
    try:
      with open(pid_file, "r", encoding="utf-8") as pf:
        saved_pid = int(pf.read().strip())
      if saved_pid > 0 and (
          not _has_child_procmon(saved_pid)
          or not os.path.exists(
              os.path.join(WORKER_TEMP_DIR, f"swx{saved_pid}")
          )
      ):
        if not _is_user_owned_pid(saved_pid) and not _pid_has_external_user_doc(
            saved_pid
        ):
          subprocess.run(
              ["taskkill", "/F", "/T", "/PID", str(saved_pid)],
              capture_output=True,
          )
        try:
          os.remove(pid_file)
        except Exception:
          pass
        saved_pid = 0
      rebound = _bind_rot_pid(saved_pid) if saved_pid > 0 else None
      if rebound is not None:
        if not _gen_active():
          return None
        hwnd = 0
        try:
          frame = _call_or_val(rebound.Frame)
          if frame is not None:
            hwnd = int(_call_or_val(frame.GetHWnd))
        except Exception:
          pass
        if not hwnd:
          hwnd = _find_hwnd_for_pid(saved_pid)
        if not _set_gen_state(
            attached_existing_sw=False, attached_user_sw_pid=0
        ):
          return None
        if not _is_user_owned_pid(saved_pid):
          _record_daemon_spawned_pid(saved_pid)
        _configure_bound_sw_app(rebound, saved_pid, hwnd)
        if not _gen_active():
          return None
        return rebound
    except Exception:
      pass

  # Before spawning a new SLDWORKS.exe, auto-bind to any already-open SLDWORKS.exe on the desktop!
  if (
      not force_new
      and bind_existing_if_open
      and (BRIDGE_ONLY or WORKER_ID == 0)
  ):
    if not _gen_active():
      return None
    existing_sw = _try_bind_existing_sw_app()
    if not _gen_active():
      return None
    if existing_sw is not None:
      return existing_sw

  preserved_pid = int(_STATE.get("last_preserved_user_pid") or 0)
  if not force_new and preserved_pid > 0:
    if not _gen_active():
      return None
    if _is_pid_alive(preserved_pid):
      rebound_preserved = (
          _bind_rot_pid(preserved_pid) if bind_existing_if_open else None
      )
      if rebound_preserved is not None:
        hwnd = 0
        try:
          frame = _call_or_val(rebound_preserved.Frame)
          if frame is not None:
            hwnd = int(_call_or_val(frame.GetHWnd))
        except Exception:
          pass
        if not hwnd:
          hwnd = _find_hwnd_for_pid(preserved_pid)
        if not _set_gen_state(
            last_preserved_user_pid=0,
            attached_existing_sw=True,
            attached_user_sw_pid=preserved_pid,
        ):
          return None
        _configure_bound_sw_app(
            rebound_preserved,
            preserved_pid,
            hwnd,
            preserve_user_session=True,
        )
        if not _gen_active():
          return None
        return rebound_preserved
      if not bind_existing_if_open:
        _busy_msg = (
            "SW_PRESERVED_SESSION_BUSY: Preserved user SolidWorks PID"
            f" {preserved_pid} from a prior timed-out COM call is still"
            " running; refusing to bind an isolated working_copy session to"
            " it or spawn a duplicate SLDWORKS.exe (call"
            " sw_attach_or_open_project(mode='detach') or close that"
            " SolidWorks window first)."
        )
        raise _SwPreservedSessionBusyError(
            _busy_msg,
            preserved_pid=preserved_pid,
            bind_existing_if_open=False,
        )
      _busy_msg = (
          "SW_PRESERVED_SESSION_BUSY: Preserved SolidWorks PID"
          f" {preserved_pid} from a prior timed-out COM call is still"
          " running/busy on the desktop; refusing to spawn a duplicate"
          " SLDWORKS.exe to prevent Desktop Heap exhaustion. Wait for it to"
          " finish, or save and close that SolidWorks window before retrying."
      )
      raise _SwPreservedSessionBusyError(
          _busy_msg,
          preserved_pid=preserved_pid,
          bind_existing_if_open=True,
      )
    _set_gen_state(last_preserved_user_pid=0)

  if force_new:
    _set_gen_state(last_preserved_user_pid=0)
  if force_new and os.path.exists(pid_file):
    try:
      with open(pid_file, "r", encoding="utf-8") as pf:
        stale_pid = int(pf.read().strip())
      if (
          stale_pid > 0
          and not _is_user_owned_pid(stale_pid)
          and not _pid_has_external_user_doc(stale_pid)
      ):
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(stale_pid)],
            capture_output=True,
        )
    except Exception:
      pass
    try:
      os.remove(pid_file)
    except Exception:
      pass

  # NEVER run `taskkill /F /IM sldProcMon.exe`! Each SLDWORKS.exe owns its own `sldProcMon.exe --ppid=<pid>`
  # which COSMOSWorks `study.CreateMesh()` uses for out-of-process meshing IPC. Killing sldProcMon.exe globally
  # breaks CreateMesh on all sibling workers! Always use `taskkill /F /T /PID <sw_pid>` for per-worker cleanup.

  flex_ok, flex_detail = _check_flexlm_fast()
  ext_fn = globals().get("_is_sw_external_mode")
  is_ext = bool(ext_fn()) if callable(ext_fn) else False
  detail_map = flex_detail if isinstance(flex_detail, dict) else {}
  if not flex_ok:
    checked_eps = list(
        detail_map.get("checked_endpoints")
        or detail_map.get("license_endpoints_checked")
        or []
    )
    elapsed_ms = float(detail_map.get("elapsed_ms") or 0.0)
    if is_ext:
      err_msg = str(
          detail_map.get("error")
          or "SOLIDWORKS network license server(s) unreachable via TCP."
      )
      rem_msg = str(
          detail_map.get("remediation")
          or (
              "Verify VPN / network connectivity to the SolidNetWork License"
              " Manager server (`SW_D_LICENSE_FILE` / `LM_LICENSE_FILE`)."
          )
      )
    else:
      win_host_label = _resolve_local_windows_hostname()
      ep_desc = (
          ", ".join(checked_eps)
          if checked_eps
          else (
              str(flex_detail).strip()
              if isinstance(flex_detail, str) and flex_detail.strip()
              else "25734@127.0.0.1 / license-server.local..6"
          )
      )
      rem_msg = (
          'Run `"C:\\Program Files\\VpnClient\\vpn_tunnel.exe" connect'
          " license-network` in an interactive"
          f" session on {win_host_label}."
      )
      err_msg = (
          "FLEXLM_VPN_TUNNEL_DISCONNECTED: SOLIDWORKS FlexLM server(s)"
          f" ({ep_desc}) unreachable from {win_host_label}."
          f" ({elapsed_ms:.0f}ms) {rem_msg}"
      )
    lp_mod = globals().get("license_preflight")
    if lp_mod is not None:
      err_payload = lp_mod.build_license_unreachable_payload(
          "solidworks",
          checked_eps,
          elapsed_ms=elapsed_ms,
          remediation=rem_msg,
          cache_hit=bool(detail_map.get("cache_hit", False)),
          probe_results=detail_map.get("probe_results"),
          timed_out=bool(detail_map.get("timed_out", False)),
      )
      err_payload["error"] = err_msg
      err_payload["worker_id"] = WORKER_ID
    else:
      err_payload = {
          "status": "error",
          "ok": False,
          "reachable": False,
          "error_code": "license_unreachable",
          "suite": "solidworks",
          "worker_id": WORKER_ID,
          "checked_endpoints": checked_eps,
          "license_endpoints_checked": list(checked_eps),
          "elapsed_ms": round(elapsed_ms, 2),
          "error": err_msg,
          "remediation": rem_msg,
      }
    err_cls = globals().get("_SwLicenseUnreachableError")
    if isinstance(err_cls, type) and issubclass(err_cls, BaseException):
      raise err_cls(err_msg, payload=err_payload)
    raise RuntimeError(err_msg)

  has_explicit_lic_source = bool(detail_map) and (
      not detail_map.get("used_defaults", True)
      or any(
          str(s).startswith(("env:", "registry:", "file:"))
          for s in detail_map.get("sources") or ()
      )
  )
  resolve_sw_eps = globals().get("_resolve_sw_default_license_endpoints")
  if (
      not is_ext
      and callable(resolve_sw_eps)
      and not os.environ.get("SW_D_LICENSE_FILE", "").strip()
      and not has_explicit_lic_source
  ):
    corp_sw_eps = resolve_sw_eps()
    if corp_sw_eps:
      os.environ["SW_D_LICENSE_FILE"] = ";".join(
          f"{port}@{host}" for host, port in corp_sw_eps[:3]
      )
  try:
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        r"Software\SolidWorks\Licenses\Settings",
        0,
        winreg.KEY_READ | winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY,
    ) as _lk_ord:
      try:
        _cur_ord = str(winreg.QueryValueEx(_lk_ord, "License Order")[0] or "")
      except OSError:
        _cur_ord = ""
      if "24," not in _cur_ord and not _cur_ord.startswith("24"):
        winreg.SetValueEx(
            _lk_ord,
            "License Order",
            0,
            winreg.REG_SZ,
            "24,136,137,40,39,20,141,139,140,38,17,4,16,3,135",
        )
  except Exception:
    pass
  sw_exe, _ = _discover_sw_exe_and_cos_dll(None)
  if not os.path.exists(sw_exe):
    raise RuntimeError(f"SOLIDWORKS executable not found at {sw_exe}")

  def _cleanup_aborted_spawn(
      spawn_pid: int, *, kill_process: bool = True
  ) -> None:
    user_owned_fn = globals().get("_is_user_owned_pid")
    is_user_owned = (
        bool(user_owned_fn(spawn_pid)) if callable(user_owned_fn) else False
    )
    if kill_process and spawn_pid > 0 and not is_user_owned:
      try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(spawn_pid)],
            capture_output=True,
        )
      except Exception:
        pass
    try:
      if os.path.exists(pid_file):
        with open(pid_file, "r", encoding="utf-8") as _pf:
          _pf_raw = _pf.read().strip()
        if _pf_raw.isdigit() and int(_pf_raw) == spawn_pid:
          os.remove(pid_file)
    except Exception:
      pass
    state_lock = globals().get("_STATE_LOCK")
    if state_lock is not None:
      with state_lock:
        if _STATE.get("spawning_pid") == spawn_pid:
          _STATE["spawning_pid"] = 0
        spawned = _STATE.get("daemon_spawned_pids")
        if isinstance(spawned, set):
          spawned.discard(spawn_pid)
    else:
      if _STATE.get("spawning_pid") == spawn_pid:
        _STATE["spawning_pid"] = 0
      spawned = _STATE.get("daemon_spawned_pids")
      if isinstance(spawned, set):
        spawned.discard(spawn_pid)

  # Explicitly spawn an independent out-of-process SLDWORKS.exe and bind its unique ROT moniker `SolidWorks_PID_<PID>`.
  # Record PID immediately in sw_pid.txt and _STATE["spawning_pid"] BEFORE waiting on ROT so a killed/restarted daemon
  # never leaks an orphan SLDWORKS.exe and _modal_dialog_killer_loop immediately dismisses startup popups!
  with _stagger_sw_spawn_lock():
    if not _gen_active():
      return None
    sw_env = os.environ.copy()
    sw_env["TEMP"] = WORKER_TEMP_DIR
    sw_env["TMP"] = WORKER_TEMP_DIR
    sw_env["TMPDIR"] = WORKER_TEMP_DIR
    proc = subprocess.Popen([sw_exe], cwd=WORK_DIR, env=sw_env)
    pid = int(proc.pid)
    _record_daemon_spawned_pid(pid)
    if not _set_gen_state(
        attached_existing_sw=False,
        attached_user_sw_pid=0,
        spawning_pid=pid,
    ):
      _cleanup_aborted_spawn(pid)
      return None
    try:
      with open(pid_file, "w", encoding="utf-8") as pf:
        pf.write(str(pid))
    except Exception:
      pass
  sw_app = None
  deadline = time.time() + 90.0
  while time.time() < deadline:
    if not _gen_active():
      _cleanup_aborted_spawn(pid)
      return None
    rc_poll = proc.poll()
    if rc_poll is not None:
      _cleanup_aborted_spawn(pid, kill_process=False)
      raise RuntimeError(
          f"Spawned SLDWORKS.exe (PID {pid}) exited prematurely with code"
          f" {rc_poll}"
      )
    sw_app = _bind_rot_pid(pid)
    if sw_app is not None:
      break
    time.sleep(1.0)

  if not _gen_active():
    _cleanup_aborted_spawn(pid)
    return None

  if sw_app is None:
    _cleanup_aborted_spawn(pid, kill_process=True)
    raise RuntimeError(
        f"Timed out after 90s waiting for SolidWorks_PID_{pid} moniker in"
        " Windows ROT"
    )

  sw_app.Visible = True
  hwnd = 0
  for _ in range(15):
    if not _gen_active():
      _cleanup_aborted_spawn(pid)
      return None
    try:
      frame = _call_or_val(sw_app.Frame)
      if frame is not None:
        hwnd = int(_call_or_val(frame.GetHWnd))
    except Exception:
      pass
    if not hwnd and pid:
      hwnd = _find_hwnd_for_pid(pid)
    if hwnd:
      break
    time.sleep(0.5)

  # Wait briefly after main Frame HWND appears before loading Simulation add-in (CommandInProgress must be False!)
  time.sleep(1.5)
  if not _gen_active():
    _cleanup_aborted_spawn(pid)
    return None
  _ensure_sim_addin_loaded(sw_app)
  if not BRIDGE_ONLY:
    _ensure_motion_addin_loaded(sw_app)
  try:
    sw_app.CommandInProgress = True
  except Exception:
    pass
  if not BRIDGE_ONLY:
    try:
      # Disable interactive sketch dimension popup & auto-recover popup prompts on isolated pool workers
      sw_app.SetUserPreferenceToggle(0, False)
      sw_app.SetUserPreferenceToggle(2, False)
    except Exception:
      pass
  try:
    sw_app.SetCurrentWorkingDirectory(WORK_DIR)
  except Exception:
    pass

  _ensure_window_unminimized(hwnd)
  try:
    rev_str = str(_call_or_val(sw_app.RevisionNumber))
  except Exception:
    rev_str = "32.5.0"
  if not _set_gen_state(
      bind_sys_sw=True,
      attached_existing_sw=False,
      attached_user_sw_pid=0,
      sw_app=sw_app,
      sw_pid=pid,
      spawning_pid=0,
      sw_hwnd=hwnd,
      sw_revision=rev_str,
      warming_up=False,
      last_warmup_error="",
  ):
    _cleanup_aborted_spawn(pid)
    return None
  return sw_app


def _collect_local_hw_probe() -> dict:
  """Collect hardware & process telemetry locally on the Windows host inside the worker daemon (zero SSH required)."""
  import csv, shutil, socket, winreg

  info = {
      "probed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
      "hostname": _resolve_local_windows_hostname(),
  }

  class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]

  mem = MEMORYSTATUSEX()
  mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
  kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
  info["ram_total_gib"] = round(mem.ullTotalPhys / (1024**3), 2)
  info["ram_avail_gib"] = round(mem.ullAvailPhys / (1024**3), 2)
  info["ram_used_pct"] = float(mem.dwMemoryLoad)

  total_b, used_b, free_b = shutil.disk_usage("C:\\")
  info["disk_c_total_gib"] = round(total_b / (1024**3), 2)
  info["disk_c_free_gib"] = round(free_b / (1024**3), 2)

  logical_cores = os.cpu_count() or 1
  info["cpu_logical_cores"] = logical_cores
  info["cpu_physical_cores"] = max(1, logical_cores // 2)
  try:
    k_cpu = winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE,
        r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
    )
    cpu_name, _ = winreg.QueryValueEx(k_cpu, "ProcessorNameString")
    info["cpu_model"] = str(cpu_name).strip()
  except Exception:
    info["cpu_model"] = "AMD EPYC 7B13"

  class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]

  def _get_sys_times():
    idle, kern, usr = FILETIME(), FILETIME(), FILETIME()
    kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(usr)
    )
    return (
        (idle.dwHighDateTime << 32) | idle.dwLowDateTime,
        (kern.dwHighDateTime << 32) | kern.dwLowDateTime,
        (usr.dwHighDateTime << 32) | usr.dwLowDateTime,
    )

  try:
    i1, k1, u1 = _get_sys_times()
    time.sleep(0.15)
    i2, k2, u2 = _get_sys_times()
    di = i2 - i1
    dt = (k2 - k1) + (u2 - u1)
    info["cpu_load_pct"] = (
        round(max(0.0, min(100.0, 100.0 * (dt - di) / dt)), 1)
        if dt > 0
        else 0.0
    )
  except Exception:
    info["cpu_load_pct"] = 0.0

  gpus = []
  try:
    k_vid = winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE,
        r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}",
    )
    idx = 0
    while True:
      try:
        sub_name = winreg.EnumKey(k_vid, idx)
        idx += 1
        if not sub_name.isdigit():
          continue
        sk = winreg.OpenKey(k_vid, sub_name)
        desc, _ = winreg.QueryValueEx(sk, "DriverDesc")
        vram_b = 0
        for vn in (
            "HardwareInformation.qwMemorySize",
            "HardwareInformation.MemorySize",
        ):
          try:
            val, _ = winreg.QueryValueEx(sk, vn)
            if isinstance(val, int):
              vram_b = val
              break
          except Exception:
            pass
        gpus.append(
            {"name": str(desc), "vram_gib": round(vram_b / (1024**3), 2)}
        )
      except OSError:
        break
  except Exception:
    pass
  info["gpus"] = gpus

  sw_procs = []
  total_gdi = 0
  total_user = 0
  max_proc_user = 0
  PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
  try:
    tl = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    for row in csv.reader(io.StringIO(tl.stdout)):
      if len(row) >= 5 and "SLDWORKS.exe" in row[0]:
        pid = int(row[1])
        mem_str = "".join(ch for ch in row[4] if ch.isdigit())
        ws_kb = int(mem_str) if mem_str else 0
        gdi_cnt = 0
        usr_cnt = 0
        try:
          hp = kernel32.OpenProcess(
              PROCESS_QUERY_LIMITED_INFORMATION, False, pid
          )
          if hp:
            try:
              gdi_cnt = int(user32.GetGuiResources(hp, 0))
              usr_cnt = int(user32.GetGuiResources(hp, 1))
            finally:
              kernel32.CloseHandle(hp)
        except Exception:
          pass
        total_gdi += gdi_cnt
        total_user += usr_cnt
        if usr_cnt > max_proc_user:
          max_proc_user = usr_cnt
        sw_procs.append({
            "pid": pid,
            "working_set_mib": round(ws_kb / 1024.0, 1),
            "gdi_objects": gdi_cnt,
            "user_objects": usr_cnt,
        })
  except Exception:
    pass
  info["active_sldworks_processes"] = sw_procs
  info["active_sldworks_count"] = len(sw_procs)
  info["total_sw_gdi_objects"] = total_gdi
  info["total_sw_user_objects"] = total_user
  info["max_proc_user_objects"] = max_proc_user
  flex_ok, flex_servers = _check_flexlm_fast()
  checked_spec = [
      str(ep)
      for ep in (
          flex_servers.get("checked_endpoints", [])
          if isinstance(flex_servers, dict)
          else []
      )
      if str(ep).strip()
  ]
  info["flexlm_license_spec"] = os.environ.get(
      "SW_D_LICENSE_FILE", ""
  ).strip() or ";".join(checked_spec)
  info["flexlm_any_reachable"] = flex_ok
  info["flexlm_servers"] = flex_servers
  if not _is_sw_external_mode() and os.path.exists(_SW_VPN_TUNNEL_EXE):
    try:
      ir = subprocess.run(
          [_SW_VPN_TUNNEL_EXE, "is-active"],
          capture_output=True,
          text=True,
          timeout=3,
      )
      info["vpn_tunnel_active"] = ir.returncode == 0
    except Exception:
      info["vpn_tunnel_active"] = False
  return info


_PRELOADED_SW_HELPERS_CACHE = {"mtime": 0.0, "code_obj": None}


def _get_preloaded_sw_helpers_code_obj():
  hlp_path = r"C:\sw_pool\sw_com_helpers_runtime.py"
  if not os.path.exists(hlp_path):
    return None
  try:
    st_m = float(os.path.getmtime(hlp_path))
    if (
        _PRELOADED_SW_HELPERS_CACHE["code_obj"] is None
        or st_m != _PRELOADED_SW_HELPERS_CACHE["mtime"]
    ):
      with open(hlp_path, "r", encoding="utf-8") as hf:
        src = hf.read()
      _PRELOADED_SW_HELPERS_CACHE["code_obj"] = compile(src, hlp_path, "exec")
      _PRELOADED_SW_HELPERS_CACHE["mtime"] = st_m
    return _PRELOADED_SW_HELPERS_CACHE["code_obj"]
  except Exception:
    return None


_COM_WORKER_ROTATE_LOCK = threading.RLock()


def _abort_detached_queue_item(q_item: Any) -> None:
  """Fail-fast a queued STA item with 409 `sw_session_detached` and set `done_evt`."""
  if isinstance(q_item, tuple):
    if len(q_item) >= 4 and isinstance(q_item[3], dict):
      q_item[3]["code"] = 409
      q_item[3]["result"] = {
          "status": "error",
          "worker_id": WORKER_ID,
          "error": "Session detached before SolidWorks execution started.",
          "error_code": "sw_session_detached",
      }
    if len(q_item) >= 3 and q_item[2] is not None:
      q_item[2].set()


def _start_new_com_worker_thread() -> queue.Queue:
  """Spawn a dedicated single-threaded STA COM worker loop owning `sw_app` for this queue generation."""
  q: queue.Queue = queue.Queue()
  gen_holder = [0]

  def _is_cur_gen() -> bool:
    with _STATE_LOCK:
      return int(_STATE.get("com_gen", 0)) == gen_holder[0]

  def _set_state_if_cur_gen(bind_sys_sw: bool = False, **updates: Any) -> bool:
    with _STATE_LOCK:
      if int(_STATE.get("com_gen", 0)) != gen_holder[0]:
        return False
      _STATE.update(updates)
      if bind_sys_sw:
        if "sw_app" in updates:
          sys._bound_worker_sw_app = updates["sw_app"]
        if "sw_pid" in updates:
          sys._bound_worker_sw_pid = updates["sw_pid"]
      return True

  def _loop():
    pythoncom.CoInitialize()
    cur_thr = threading.current_thread()
    cur_thr._gemcad_is_cur_gen = _is_cur_gen
    cur_thr._gemcad_set_state_if_cur_gen = _set_state_if_cur_gen
    local_sw = None
    my_gen = gen_holder[0]
    while True:
      item = q.get()
      if item is None:
        break
      if int(_STATE.get("com_gen", 0)) != my_gen:
        _abort_detached_queue_item(item)
        break
      op, payload, done_evt, box = item
      try:
        if int(_STATE.get("com_gen", 0)) != my_gen:
          box["code"] = 409
          box["result"] = {
              "status": "error",
              "worker_id": WORKER_ID,
              "error": "Session detached before SolidWorks execution started.",
              "error_code": "sw_session_detached",
          }
          break
        if op == "warmup":
          force_new = bool(payload.get("force_new", False))
          _set_state_if_cur_gen(warming_up=True)
          if force_new:
            local_sw = None
            _set_state_if_cur_gen(sw_app=None)
          local_sw = _init_or_get_sw_app(force_new=force_new)
          if not _is_cur_gen() or local_sw is None:
            box["code"] = 409
            box["result"] = {
                "status": "error",
                "worker_id": WORKER_ID,
                "error": "Session detached during SolidWorks warmup.",
                "error_code": "sw_session_detached",
            }
            break
          _set_state_if_cur_gen(warming_up=False, last_warmup_error="")
          box["result"] = {
              "status": "ok",
              "sw_pid": _STATE["sw_pid"],
              "sw_hwnd": _STATE["sw_hwnd"],
              "sw_revision": _STATE.get("sw_revision", "32.5.0"),
          }
        elif op == "capabilities":
          probe_st = bool(payload.get("probe_study_creation", False))
          launch_if_needed = bool(payload.get("launch_if_needed", False))
          if local_sw is None or (
              _is_cur_gen() and not _is_pid_alive(_STATE.get("sw_pid", 0))
          ):
            _set_state_if_cur_gen(sw_app=None)
            local_sw = _try_bind_existing_sw_app()
            if (
                _is_cur_gen()
                and local_sw is None
                and (probe_st or launch_if_needed or not BRIDGE_ONLY)
            ):
              local_sw = _init_or_get_sw_app(force_new=False)
          if not _is_cur_gen():
            box["code"] = 409
            box["result"] = {
                "status": "error",
                "worker_id": WORKER_ID,
                "error": "Session detached during capabilities probe.",
                "error_code": "sw_session_detached",
            }
            break
          auto_motion = (
              not bool(_STATE.get("hosting_user_doc", False))
              and not BRIDGE_ONLY
              and local_sw is not None
          )
          try:
            import sw_full_toolkit as _sw_ftk_mod

            caps = _sw_ftk_mod.sw_get_client_capabilities(
                sw_app=local_sw,
                probe_flexnet=True,
                auto_load_simulation=bool(local_sw is not None),
                auto_load_motion=auto_motion,
                probe_study_creation=probe_st and bool(local_sw is not None),
            )
          except Exception:
            import sw_client_capabilities as _sw_cap_mod

            caps = _sw_cap_mod.discover_client_capabilities(
                sw_app=local_sw,
                probe_flexnet=True,
                auto_load_simulation=bool(local_sw is not None),
                auto_load_motion=auto_motion,
            )
          if local_sw is not None:
            _set_state_if_cur_gen(
                cached_capabilities=caps,
                cached_capabilities_ts=time.time(),
            )
          box["code"] = 200
          box["result"] = {
              "status": "ok",
              "worker_id": WORKER_ID,
              "capabilities": caps,
          }
        elif op == "exec":
          code = payload.get("python_code", "")
          close_all_before = bool(payload.get("close_all_before", True))
          capture_png = bool(payload.get("capture_viewport_png", False))
          preload_sw_helpers = bool(payload.get("preload_sw_helpers", False))
          allow_no_sw = bool(payload.get("allow_no_sw", False))
          bind_existing_if_open = bool(
              payload.get("bind_existing_if_open", not allow_no_sw)
          )
          for _pid_key in ("target_sw_pid", "attached_sw_pid"):
            _record_user_owned_pid(payload.get(_pid_key))
          _preset_g = payload.get("preset_globals")
          if isinstance(_preset_g, dict):
            _record_user_owned_pid(_preset_g.get("_GEMCAD_ATTACHED_PID"))
          _payload_att_pid = _extract_req_attached_sw_pid(payload)
          if _payload_att_pid <= 0 and (
              bool(payload.get("attach_live", False))
              or bool(payload.get("protect_user_session", False))
          ):
            if _is_cur_gen():
              _cur_state_pid = _STATE.get("sw_pid")
              if not _is_daemon_spawned_pid(_cur_state_pid):
                _record_user_owned_pid(_cur_state_pid)
          t0 = time.time()
          stdout_buf = io.StringIO()
          stderr_buf = io.StringIO()
          old_out, old_err = sys.stdout, sys.stderr
          ns = {}
          try:
            with _STATE_LOCK:
              _gen_active_now = int(_STATE.get("com_gen", 0)) == my_gen
              _state_sw_app = _STATE.get("sw_app")
              _state_sw_pid = _safe_int(_STATE.get("sw_pid"), 0)
            if not _gen_active_now:
              box["code"] = 409
              box["result"] = {
                  "status": "error",
                  "worker_id": WORKER_ID,
                  "error": (
                      "Session detached before SolidWorks execution started."
                  ),
                  "error_code": "sw_session_detached",
              }
              break
            if _state_sw_app is None or _state_sw_pid <= 0:
              local_sw = None
            if local_sw is not None:
              try:
                if int(_call_or_val(local_sw.GetProcessID)) <= 0:
                  local_sw = None
                  _set_state_if_cur_gen(sw_app=None)
              except Exception:
                local_sw = None
                _set_state_if_cur_gen(sw_app=None)
            if local_sw is None or (
                _is_cur_gen() and not _is_pid_alive(_STATE.get("sw_pid", 0))
            ):
              _set_state_if_cur_gen(sw_app=None)
              local_sw = None
              if not allow_no_sw:
                local_sw = _init_or_get_sw_app(
                    force_new=False,
                    bind_existing_if_open=bind_existing_if_open,
                )
              elif bind_existing_if_open and (BRIDGE_ONLY or WORKER_ID == 0):
                local_sw = _try_bind_existing_sw_app()
            sw_app = local_sw
            if not _is_cur_gen():
              box["code"] = 409
              box["result"] = {
                  "status": "error",
                  "worker_id": WORKER_ID,
                  "error": (
                      "Session detached before SolidWorks execution started."
                  ),
                  "error_code": "sw_session_detached",
              }
              break
            if sw_app is not None and not allow_no_sw:
              has_user_doc = bool(_inspect_external_user_docs(sw_app)) or bool(
                  _STATE.get("attached_existing_sw", False)
              )
              with _STATE_LOCK:
                if int(_STATE.get("com_gen", 0)) != my_gen:
                  _detached_pre_bind = True
                  _exec_sw_hwnd = 0
                else:
                  _detached_pre_bind = False
                  sys._bound_worker_sw_app = sw_app
                  sys._bound_worker_sw_pid = _STATE["sw_pid"]
                  _exec_sw_hwnd = _STATE["sw_hwnd"]
              if _detached_pre_bind:
                box["code"] = 409
                box["result"] = {
                    "status": "error",
                    "worker_id": WORKER_ID,
                    "error": (
                        "Session detached before SolidWorks execution started."
                    ),
                    "error_code": "sw_session_detached",
                }
                break
              try:
                sw_app.CommandInProgress = False
                if not has_user_doc:
                  sw_app.Visible = True
                  sw_app.DocumentVisible(True, 1)
                  sw_app.DocumentVisible(True, 2)
              except Exception:
                pass
              _ensure_window_unminimized(
                  _exec_sw_hwnd, preserve_window_layout=has_user_doc
              )
              if close_all_before and not has_user_doc:
                if not _is_cur_gen():
                  box["code"] = 409
                  box["result"] = {
                      "status": "error",
                      "worker_id": WORKER_ID,
                      "error": (
                          "Session detached before closing workspace documents."
                      ),
                      "error_code": "sw_session_detached",
                  }
                  break
                try:
                  sw_app.CloseAllDocuments(True)
                except Exception:
                  pass
            ns = {
                "__name__": "__main__",
                "sw_app": sw_app,
                "swApp": sw_app,
                "WORKER_ID": WORKER_ID,
                "WORK_DIR": WORK_DIR,
                "SW_PID": _STATE.get("sw_pid", 0),
                "SW_HWND": _STATE.get("sw_hwnd", 0),
                "capture_window_png_bytes": capture_window_png_bytes,
                "sw_batch_rebuild_guard": sw_batch_rebuild_guard,
                "_safe_float": _safe_float,
                "_opt_float": _opt_float,
                "_safe_int": _safe_int,
            }
            if isinstance(payload.get("preset_globals"), dict):
              ns.update(payload["preset_globals"])
            try:
              if r"C:\sw_pool" not in sys.path:
                sys.path.insert(0, r"C:\sw_pool")
              import solidworks_sdk

              _sdk_f = getattr(solidworks_sdk, "__file__", "")
              if _sdk_f and os.path.isfile(_sdk_f):
                _sdk_mt = os.path.getmtime(_sdk_f)
                if getattr(solidworks_sdk, "__loaded_mtime__", 0.0) < _sdk_mt:
                  import importlib as _il_sdk

                  solidworks_sdk = _il_sdk.reload(solidworks_sdk)
                  solidworks_sdk.__loaded_mtime__ = _sdk_mt
              ns["solidworks_sdk"] = solidworks_sdk
              ns["SolidWorksSDK"] = solidworks_sdk.SolidWorksSDK
            except Exception:
              pass
            try:
              ns["sw_client_capabilities"] = _load_sw_client_capabilities()
            except Exception:
              pass
            try:
              if r"C:\sw_pool" not in sys.path:
                sys.path.insert(0, r"C:\sw_pool")
              import sw_full_toolkit

              _ftk_f = getattr(sw_full_toolkit, "__file__", "")
              if _ftk_f and os.path.isfile(_ftk_f):
                _ftk_mt = os.path.getmtime(_ftk_f)
                if getattr(sw_full_toolkit, "__loaded_mtime__", 0.0) < _ftk_mt:
                  import importlib as _il

                  sw_full_toolkit = _il.reload(sw_full_toolkit)
                  sw_full_toolkit.__loaded_mtime__ = _ftk_mt
              sw_full_toolkit.capture_window_png_bytes = (
                  capture_window_png_bytes
              )
              sw_full_toolkit.SW_HWND = _STATE.get("sw_hwnd", 0)
              ns["sw_full_toolkit"] = sw_full_toolkit
              for _k, _v in sw_full_toolkit.__dict__.items():
                if (
                    _k.startswith("sw_") and _k != "sw_batch_rebuild_guard"
                ) or _k == "SW_TOOL_CATALOG":
                  ns[_k] = _v
            except Exception:
              pass
            sys.stdout, sys.stderr = stdout_buf, stderr_buf
            _prev_host_flag = getattr(sys, "_gemcad_hosting_user_doc", False)
            sys._gemcad_hosting_user_doc = bool(
                _STATE.get("hosting_user_doc", False)
                or _STATE.get("attached_existing_sw", False)
                or ns.get("_GEMCAD_PROTECT_CLOSE", False)
            )
            _detached_abort = False
            try:
              if not _is_cur_gen():
                _detached_abort = True
              else:
                if preload_sw_helpers and (
                    sw_app is not None or not allow_no_sw
                ):
                  _hlp_co = _get_preloaded_sw_helpers_code_obj()
                  if _hlp_co is None:
                    raise RuntimeError(
                        "preload_sw_helpers requested, but"
                        " C:\\sw_pool\\sw_com_helpers_runtime.py is missing!"
                    )
                  # Execute helpers in an isolated globals dict so user variables
                  # (e.g., `for pref, val in ...:`) cannot clobber helper globals
                  # such as `val()` used internally by `save_doc()`.
                  _helpers_ns = dict(ns)
                  _before_helper_ids = {
                      _bk: id(_bv) for _bk, _bv in _helpers_ns.items()
                  }
                  exec(_hlp_co, _helpers_ns)
                  for _hk, _hv in _helpers_ns.items():
                    if _hk == "__builtins__":
                      continue
                    if (
                        _hk not in _before_helper_ids
                        or id(_hv) != _before_helper_ids[_hk]
                    ):
                      ns[_hk] = _hv
                  ns["_sw_helpers_ns"] = _helpers_ns
                  if (
                      ns.get("sw_app") is None
                      and _helpers_ns.get("sw_app") is not None
                  ):
                    ns["sw_app"] = _helpers_ns["sw_app"]
                    ns["swApp"] = _helpers_ns["sw_app"]
                  if "sw_full_toolkit" in ns:
                    for _k, _v in ns["sw_full_toolkit"].__dict__.items():
                      if (
                          _k.startswith("sw_")
                          and _k != "sw_batch_rebuild_guard"
                      ) or _k == "SW_TOOL_CATALOG":
                        ns[_k] = _v
                  ns["sw_batch_rebuild_guard"] = sw_batch_rebuild_guard
                if not _is_cur_gen():
                  _detached_abort = True
                else:
                  exec(compile(code, f"<worker_{WORKER_ID}_exec>", "exec"), ns)
            finally:
              _record_user_owned_pid(ns.get("_GEMCAD_ATTACHED_PID"))
              _restore_sw = ns.get("sw_app") or local_sw
              if _restore_sw is not None:
                for _vis_dt in (1, 2, 3):
                  try:
                    _restore_sw.DocumentVisible(True, _vis_dt)
                  except Exception:
                    pass
              sys._gemcad_hosting_user_doc = _prev_host_flag
            sys.stdout, sys.stderr = old_out, old_err
            if _detached_abort:
              box["code"] = 409
              box["result"] = {
                  "status": "error",
                  "worker_id": WORKER_ID,
                  "error": (
                      "Session detached before SolidWorks execution started."
                  ),
                  "error_code": "sw_session_detached",
              }
              break
            is_cur_gen = _is_cur_gen()
            if is_cur_gen and local_sw is not None:
              try:
                _inspect_external_user_docs(local_sw)
              except Exception:
                pass
            result_val = ns.get("result", None)
            png_b64 = None
            if capture_png and is_cur_gen:
              _cap_hwnd = int(_STATE.get("sw_hwnd", 0) or 0)
              _pres_layout = bool(_STATE.get("hosting_user_doc", False))
              _exec_sw = ns.get("sw_app")
              if _exec_sw is not None:
                try:
                  _exec_pid = int(_call_or_val(_exec_sw.GetProcessID))
                  if _exec_pid > 0 and _exec_pid != int(
                      _STATE.get("sw_pid", 0) or 0
                  ):
                    _pres_layout = True
                    _fr = _call_or_val(_exec_sw.Frame)
                    _cand_h = (
                        int(_call_or_val(_fr.GetHWnd)) if _fr is not None else 0
                    )
                    if _cand_h <= 0:
                      _cand_h = _find_hwnd_for_pid(_exec_pid)
                    if _cand_h > 0:
                      _cap_hwnd = _cand_h
                except Exception:
                  pass
              if _cap_hwnd > 0:
                png_b64 = base64.b64encode(
                    capture_window_png_bytes(
                        _cap_hwnd, preserve_window_layout=_pres_layout
                    )
                ).decode("ascii")
            if is_cur_gen:
              _STATE["jobs_completed"] += 1
            resp_sw_pid = _effective_target_sw_pid(payload) if is_cur_gen else 0
            box["code"] = 200
            box["result"] = {
                "status": "ok",
                "worker_id": WORKER_ID,
                "sw_pid": resp_sw_pid,
                "sw_hwnd": _STATE["sw_hwnd"] if is_cur_gen else 0,
                "wall_time_s": round(time.time() - t0, 3),
                "stdout": stdout_buf.getvalue(),
                "stderr": stderr_buf.getvalue(),
                "result": result_val,
                "viewport_png_b64": png_b64,
            }
          except Exception as e:
            sys.stdout, sys.stderr = old_out, old_err
            is_cur_gen = _is_cur_gen()
            lic_err_cls = globals().get("_SwLicenseUnreachableError")
            if isinstance(lic_err_cls, type) and isinstance(e, lic_err_cls):
              if is_cur_gen:
                _STATE["jobs_failed"] += 1
              lic_res = dict(e.payload)
              lic_res.setdefault("status", "error")
              lic_res["ok"] = False
              lic_res["reachable"] = False
              lic_res["error_code"] = "license_unreachable"
              lic_res.setdefault("suite", "solidworks")
              lic_res["worker_id"] = WORKER_ID
              lic_res["wall_time_s"] = round(time.time() - t0, 3)
              lic_res["stdout"] = stdout_buf.getvalue()
              lic_res["stderr"] = stderr_buf.getvalue()
              lic_res.setdefault("error", str(e))
              box["code"] = 200
              box["result"] = lic_res
              continue
            if isinstance(e, _SwPreservedSessionBusyError) or str(e).startswith(
                "SW_PRESERVED_SESSION_BUSY:"
            ):
              busy_pid = _safe_int(
                  getattr(e, "preserved_pid", 0), 0
              ) or _safe_int(_STATE.get("last_preserved_user_pid"), 0)
              busy_dialog_req = (
                  {"attached_sw_pid": busy_pid} if busy_pid > 0 else payload
              )
              obs_dlgs = _get_observed_blocking_dialogs(busy_dialog_req)
              if busy_pid <= 0:
                for _d in obs_dlgs:
                  _dpid = _safe_int(_d.get("pid"), 0)
                  if _dpid > 0:
                    busy_pid = _dpid
                    break
              cur_sw_pid = (
                  _effective_target_sw_pid(payload) if is_cur_gen else 0
              )
              preserved_target = (
                  f"Preserved SOLIDWORKS PID {busy_pid}"
                  if busy_pid > 0
                  else "The preserved SOLIDWORKS session"
              )
              if not getattr(e, "bind_existing_if_open", True):
                busy_rem = (
                    f"{preserved_target} is still running from"
                    " a prior timed-out COM call. Call"
                    " `sw_attach_or_open_project(mode='detach')` or close that"
                    " window before opening an isolated working copy."
                )
              elif obs_dlgs:
                busy_rem = (
                    f"{preserved_target} has open modal dialog(s) blocking COM."
                    " Ask the engineer to dismiss any open prompt in that"
                    " window before continuing, or call"
                    " `sw_attach_or_open_project(mode='detach')`."
                )
              else:
                busy_rem = (
                    f"{preserved_target} is still busy from a"
                    " prior COM call. Wait a few seconds and retry, or if it"
                    " stays unresponsive ask the engineer to check SOLIDWORKS"
                    " or call `sw_attach_or_open_project(mode='detach')`."
                )
              box["code"] = 200
              box["result"] = {
                  "status": "session_busy",
                  "ok": True,
                  "busy": True,
                  "busy_reason": (
                      "modal_dialog_open"
                      if obs_dlgs
                      else "sw_preserved_session_busy"
                  ),
                  "wait_for_user": bool(obs_dlgs),
                  "recommended_poll_after_s": None if obs_dlgs else 5,
                  "error_code": "sw_preserved_session_busy",
                  "worker_id": WORKER_ID,
                  "sw_pid": cur_sw_pid,
                  "preserved_user_pid": busy_pid,
                  "user_session_preserved": True,
                  "non_destructive_timeout": True,
                  "wall_time_s": round(time.time() - t0, 3),
                  "stdout": stdout_buf.getvalue(),
                  "stderr": stderr_buf.getvalue(),
                  "blocking_dialogs": obs_dlgs,
                  "stop_retrying_ask_user": bool(obs_dlgs),
                  "error": str(e),
                  "remediation": busy_rem,
              }
              continue
            if is_cur_gen:
              _STATE["jobs_failed"] += 1
            tb_str = traceback.format_exc()
            native_com_err = None
            unavail_caps = []
            try:
              if r"C:\sw_pool" not in sys.path:
                sys.path.insert(0, r"C:\sw_pool")
              import sw_client_capabilities as _sw_cap_err

              native_com_err = _sw_cap_err.extract_native_com_error(e)
              unavail_caps = (
                  _sw_cap_err.match_unavailable_capability_from_context(
                      f"{code}\n{tb_str}",
                      capabilities=_STATE.get("cached_capabilities"),
                  )
              )
            except Exception:
              pass
            if is_cur_gen and not _is_pid_alive(_STATE.get("sw_pid", 0)):
              local_sw = None
              _set_state_if_cur_gen(sw_app=None)
            err_sw_pid = _effective_target_sw_pid(payload) if is_cur_gen else 0
            rt_introspect = _run_sw_runtime_introspection(
                e,
                ns,
                code,
                native_com_err,
                int(err_sw_pid or 0),
                str(
                    _STATE.get("sw_revision", "")
                    or _STATE.get("sw_version", "")
                    or ""
                ),
            )
            err_res = {
                "status": "error",
                "worker_id": WORKER_ID,
                "sw_pid": err_sw_pid,
                "sw_hwnd": _STATE["sw_hwnd"] if is_cur_gen else 0,
                "wall_time_s": round(time.time() - t0, 3),
                "stdout": stdout_buf.getvalue(),
                "stderr": stderr_buf.getvalue(),
                "error": str(e),
                "traceback": tb_str,
            }
            if native_com_err is not None:
              err_res["native_com_error"] = native_com_err
            if rt_introspect:
              err_res["runtime_introspection"] = rt_introspect
            if unavail_caps:
              err_res["unavailable_capabilities"] = unavail_caps
            _comb_err = f"{e}\n{tb_str}"
            _comb_low = _comb_err.lower()
            _hr_hex = str(
                (native_com_err or {}).get("hresult_hex") or ""
            ).upper()
            _hr_val = (native_com_err or {}).get("hresult")
            if (
                _hr_hex == "0X8002000D"
                or _hr_val == -2147352563
                or "-2147352563" in _comb_err
                or "0x8002000d" in _comb_low
                or "disp_e_arrayislocked" in _comb_low
                or "memory is locked" in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "DISP_E_ARRAYISLOCKED",
                  "hresult": -2147352563,
                  "hresult_hex": "0x8002000D",
                  "cause": (
                      "SolidWorks COM returned 0x8002000D (DISP_E_ARRAYISLOCKED"
                      " / 'Memory is locked.') on a SAFEARRAY/VARIANT argument,"
                      " typically when calling IModeler array methods (e.g."
                      " CreateBodyFromBox3) with a raw Python list or a"
                      " VT_BYREF VARIANT."
                  ),
                  "remediation": (
                      "Pass a by-value double SAFEARRAY VARIANT:"
                      " `win32com.client.VARIANT(pythoncom.VT_ARRAY |"
                      " pythoncom.VT_R8, [float(x) for x in vals])` (never"
                      " VT_BYREF). For multi-body or multi-feature solid"
                      " creation (e.g. stacked dies, TIM, hotspots), prefer"
                      " sketch+extrude (`sw_extrude_boss` /"
                      " `extrude_band_on_plane` with `merge=False`) wrapped in"
                      " `with sw_batch_rebuild_guard(doc):`."
                  ),
              }
            elif "'bool' object is not callable" in _comb_low:
              err_res["error_remediation"] = {
                  "error_code": "COM_BOOL_PROPERTY_CALLED_AS_METHOD",
                  "cause": (
                      "A SolidWorks COM boolean property was invoked as a"
                      " method (`obj.Prop(...)`) under win32com late binding."
                  ),
                  "remediation": (
                      "In SolidWorks win32com late binding, flags such as"
                      " `FeatureManager.EnableFeatureTree`,"
                      " `FeatureManager.EnableFeatureTreeWindow`,"
                      " `ModelView.EnableGraphicsUpdate`,"
                      " `SketchManager.AddToDB`,"
                      " `SketchManager.DisplayWhenAdded`, and"
                      " `SldWorks.Visible` are properties, NOT methods. Assign"
                      " them with `= False` / `= True` (or use `with"
                      " sw_batch_rebuild_guard(doc):`) instead of calling them"
                      " with `(...)`. For ambiguous getters, use `val(obj,"
                      " 'Attr')`."
                  ),
              }
            elif (
                "'tuple' object has no attribute 'queryinterface'" in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "COM_BYREF_TUPLE_QUERYINTERFACE",
                  "cause": (
                      "A pywin32 COM call returned a tuple `(retval, out1,"
                      " ...)` for a method with ByRef `[out]` parameters (e.g."
                      " `OpenDoc6`, `SaveAs3`, `CreateNewStudy3`,"
                      " `GetMaterialPropertyName2`), OR a Python tuple was"
                      " passed directly where a single COM `IDispatch` object"
                      " was expected."
                  ),
                  "remediation": (
                      "Unwrap ByRef tuple returns before using or passing them"
                      " to COM: `obj = res[0] if isinstance(res, tuple) else"
                      " res` (or unpack `doc, err, warn = ...`). When passing a"
                      " collection of COM objects to an array parameter, wrap"
                      " it as `win32com.client.VARIANT(pythoncom.VT_ARRAY |"
                      " pythoncom.VT_DISPATCH, list(objs))` instead of a bare"
                      " tuple."
                  ),
              }
            elif (
                "'tuple' object has no attribute 'getspecificfeature2'"
                in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "COM_BYREF_TUPLE_UNPACK_REQUIRED",
                  "cause": (
                      "A pywin32 COM call with ByRef `[out]` parameters"
                      " returned a tuple `(obj, out_val, ...)` instead of a"
                      " single COM object, so calling `.GetSpecificFeature2()`"
                      " directly on the tuple failed."
                  ),
                  "remediation": (
                      "Unpack ByRef tuple return values before calling COM"
                      " methods: `obj = res[0] if isinstance(res, tuple) else"
                      " res` (e.g. `feat = res[0] if isinstance(res, tuple)"
                      " else res`, then `feat.GetSpecificFeature2()`)."
                  ),
              }
            elif (
                _hr_hex == "0X8002000E"
                or _hr_val == -2147352562
                or "-2147352562" in _comb_err
                or "0x8002000e" in _comb_low
                or "disp_e_badparamcount" in _comb_low
                or "invalid number of parameters" in _comb_low
                or "invalid param count" in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "DISP_E_BADPARAMCOUNT",
                  "hresult": -2147352562,
                  "hresult_hex": "0x8002000E",
                  "cause": (
                      "SolidWorks COM returned 0x8002000E (DISP_E_BADPARAMCOUNT"
                      " / 'Invalid number of parameters.') because the argument"
                      " count did not match the invoked versioned COM overload"
                      " suffix."
                  ),
                  "remediation": (
                      "Match the exact argument count to the SolidWorks COM"
                      " overload suffix (`FeatureCircularPattern4` = 7 args,"
                      " `FeatureLinearPattern4` = 20 args,"
                      " `InsertMirrorFeature2` = 5 args, `FeatureExtrusion2` ="
                      " 23 args, `FeatureCut4` = 27 args), or use the"
                      " pre-loaded `sw_full_toolkit` helpers."
                  ),
              }
            elif (
                _hr_hex == "0X8002000F"
                or _hr_val == -2147352561
                or "-2147352561" in _comb_err
                or "0x8002000f" in _comb_low
                or "disp_e_paramnotoptional" in _comb_low
                or "parameter not optional" in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "DISP_E_PARAMNOTOPTIONAL",
                  "hresult": -2147352561,
                  "hresult_hex": "0x8002000F",
                  "cause": (
                      "SolidWorks COM returned 0x8002000F"
                      " (DISP_E_PARAMNOTOPTIONAL / 'Parameter not optional.')"
                      " because a COM method was invoked with fewer positional"
                      " arguments than its IDL signature requires."
                  ),
                  "remediation": (
                      "SolidWorks COM methods (e.g. `OpenDoc6`,"
                      " `FeatureExtrusion2`, `FeatureCut4`, `SelectByID2`,"
                      " `SaveAs3`) require ALL positional arguments explicitly"
                      " — do not omit trailing defaults. Pass explicit values"
                      " (such as `0`, `False`, `''`, or `VARIANT(VT_BYREF |"
                      " VT_I4, 0)` for out-params) or use the pre-loaded"
                      " `sw_full_toolkit` helpers."
                  ),
              }
            elif "createutility.findfiles" in _comb_low or (
                "property '" in _comb_low
                and (
                    "can not be set" in _comb_low
                    or "cannot be set" in _comb_low
                )
            ):
              err_res["error_remediation"] = {
                  "error_code": "COM_PROPERTY_CANNOT_BE_SET",
                  "cause": (
                      "win32com late binding treated a SolidWorks COM method or"
                      " read-only property (such as `CreateUtility.FindFiles`)"
                      " as a property setter (`Property '...' can not be"
                      " set.`)."
                  ),
                  "remediation": (
                      "In win32com late binding, assigning to a read-only COM"
                      " property or invoking a method with an ambiguous"
                      " signature triggers `Property '...' can not be set.`."
                      " Call the COM method with its full explicit positional"
                      " arguments (or `val(obj, 'Attr')` for getters) instead"
                      " of assigning; for local file discovery, use Python"
                      " `os.walk` / `glob.glob` instead of"
                      " `CreateUtility.FindFiles`."
                  ),
              }
            elif (
                "opendoc7 returned none" in _comb_low
                or "opendoc6 returned none" in _comb_low
                or "error=2097152" in _comb_low
                or ("opendoc" in _comb_low and "2097152" in _comb_err)
                or "large design review" in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "COM_OPENDOC_FAILED_LARGE_ASSEMBLY",
                  "cause": (
                      "SolidWorks `OpenDoc7`/`OpenDoc6` returned `None` (e.g."
                      " `Error=2097152` / `0x200000`), commonly triggered on"
                      " large assemblies by a modal Large Design Review prompt,"
                      " unresolved references, or non-silent open options."
                  ),
                  "remediation": (
                      "Dismiss any pending 'Large Design Review' modal dialog"
                      " (click OK) and open the assembly in resolved/silent"
                      " mode using `OpenDoc6(path, 2, 1, '', err, warn)`"
                      " (`swOpenDocOptions_Silent=1`, or"
                      " `swOpenDocOptions_Silent | swOpenDocOptions_LoadModel ="
                      " 17` without Large Design Review), or use"
                      " `sw_attach_or_open_project` /"
                      " `sw_new_or_open_document`."
                  ),
              }
            elif (
                _hr_hex == "0X80020005"
                or _hr_val == -2147352571
                or "-2147352571" in _comb_err
                or "0x80020005" in _comb_low
                or "disp_e_typemismatch" in _comb_low
                or "type mismatch" in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "DISP_E_TYPEMISMATCH",
                  "hresult": -2147352571,
                  "hresult_hex": "0x80020005",
                  "cause": (
                      "SolidWorks COM returned 0x80020005 (DISP_E_TYPEMISMATCH"
                      " / 'Type mismatch.'; the trailing integer in `com_error`"
                      " is the mismatched parameter index). Common causes:"
                      " passing a bare Python list/tuple instead of a typed"
                      " SAFEARRAY VARIANT, passing a plain int/str instead of a"
                      " `VT_BYREF` out-param VARIANT, or passing `None` where"
                      " `VT_DISPATCH` null is required."
                  ),
                  "remediation": (
                      "Wrap ByRef out-params as"
                      " `win32com.client.VARIANT(pythoncom.VT_BYREF |"
                      " pythoncom.VT_I4, 0)` (or `VT_R8`/`VT_BSTR`), double"
                      " arrays as `win32com.client.VARIANT(pythoncom.VT_ARRAY |"
                      " pythoncom.VT_R8, [float(x) for x in vals])`, object"
                      " arrays as `win32com.client.VARIANT(pythoncom.VT_ARRAY |"
                      " pythoncom.VT_DISPATCH, list(objs))`, and null COM"
                      " objects as"
                      " `win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)`"
                      " — or call pre-loaded `sw_full_toolkit` helpers (e.g."
                      " `sw_set_material`, `sw_get_material_properties`,"
                      " `sw_inspect_mass_and_inertia`)."
                  ),
              }
            elif "not 'variant'" in _comb_low:
              err_res["error_remediation"] = {
                  "error_code": "COM_VARIANT_UNWRAPPED_CAST",
                  "cause": (
                      "A `win32com.client.VARIANT` out-parameter wrapper was"
                      " passed directly to `int(...)` / `float(...)` instead of"
                      " reading its `.value` attribute."
                  ),
                  "remediation": (
                      "Extract the underlying Python scalar from a `VARIANT`"
                      " via `.value` before casting: `int(err.value)` or"
                      " `getattr(v, 'value', v)`."
                  ),
              }
            elif (
                "'nonetype' object has no attribute 'gettitle'" in _comb_low
                or "'nonetype' object has no attribute 'getpathname'"
                in _comb_low
            ):
              err_res["error_remediation"] = {
                  "error_code": "COM_ACTIVE_DOC_NONE",
                  "cause": (
                      "`sw_app.ActiveDoc` (or `OpenDoc6` / `NewDocument` /"
                      " `GetFirstDocument`) returned `None` because no document"
                      " is currently active or the open/create call failed."
                  ),
                  "remediation": (
                      "Always guard `doc = val(sw_app, 'ActiveDoc')` with `if"
                      " doc is None:` before calling `doc.GetTitle`. If `None`,"
                      " call `sw_list_windows_sessions_and_projects()` or"
                      " open/create a document via `sw_new_or_open_document` /"
                      " `sw_attach_or_open_project` (or inspect `err.value` /"
                      " `warn.value` from `OpenDoc6`)."
                  ),
              }
            box["code"] = 200
            box["result"] = err_res
      except Exception as outer_e:
        _set_state_if_cur_gen(warming_up=False, last_warmup_error=str(outer_e))
        lic_err_cls = globals().get("_SwLicenseUnreachableError")
        if isinstance(lic_err_cls, type) and isinstance(outer_e, lic_err_cls):
          lic_res = dict(outer_e.payload)
          lic_res.setdefault("status", "error")
          lic_res["ok"] = False
          lic_res["reachable"] = False
          lic_res["error_code"] = "license_unreachable"
          lic_res.setdefault("suite", "solidworks")
          lic_res["worker_id"] = WORKER_ID
          lic_res.setdefault("error", str(outer_e))
          box["code"] = 503
          box["result"] = lic_res
        else:
          box["code"] = 500
          box["result"] = {
              "status": "error",
              "worker_id": WORKER_ID,
              "error": str(outer_e),
          }
      finally:
        try:
          _flk = r"C:\sw_pool\cosmos_fea.excl"
          if os.path.exists(_flk):
            with open(_flk, "r", encoding="utf-8", errors="ignore") as _ff:
              if _ff.read().strip().startswith(f"{WORKER_ID}:"):
                os.remove(_flk)
        except Exception:
          pass
        if done_evt is not None:
          done_evt.set()
    while True:
      try:
        rem_item = q.get_nowait()
      except queue.Empty:
        break
      if rem_item is not None:
        _abort_detached_queue_item(rem_item)

  t = threading.Thread(
      target=_loop, name=f"sw_com_sta_{WORKER_ID}", daemon=True
  )
  with _STATE_LOCK:
    my_gen = int(_STATE.get("com_gen", 0)) + 1
    _STATE["com_gen"] = my_gen
    gen_holder[0] = my_gen
    _STATE["com_queue"] = q
    _STATE["com_thread"] = t
    _STATE["com_wedged_event"] = None
    _STATE["com_wedged_since"] = 0.0
    _STATE["com_wedged_pid"] = 0
  t.start()
  return q


def _force_kill_and_recycle_com_worker(wait_warmup_s: float = 95.0) -> dict:
  """Kill current/stale non-user SLDWORKS PID immediately (aborting any hung RPC) and respawn on a clean STA queue.

  Hard invariant: NEVER kill any PID in `_USER_OWNED_PIDS` (or hosting external
  user documents). If the bound `sw_pid` is user-owned, release the COM
  reference cleanly and return a non-destructive timeout/detached status.
  """
  if not _RECYCLE_LOCK.acquire(blocking=False):
    return {
        "status": "warming_up",
        "worker_id": WORKER_ID,
        "sw_pid": _STATE.get("sw_pid", 0),
        "error": "recycle_already_in_progress",
    }
  try:
    old_pid = _safe_int(_STATE.get("sw_pid"), 0)
    if old_pid > 0 and (
        _is_user_owned_pid(old_pid) or _pid_has_external_user_doc(old_pid)
    ):
      _record_user_owned_pid(old_pid)
      try:
        _flk = r"C:\sw_pool\cosmos_fea.excl"
        if os.path.exists(_flk):
          with open(_flk, "r", encoding="utf-8", errors="ignore") as _ff:
            if _ff.read().strip().startswith(f"{WORKER_ID}:"):
              os.remove(_flk)
      except Exception:
        pass
      pid_file = os.path.join(WORK_DIR, "sw_pid.txt")
      if os.path.exists(pid_file):
        try:
          sp = _safe_int(
              open(pid_file, "r", encoding="utf-8").read().strip(), 0
          )
          if sp == old_pid:
            os.remove(pid_file)
        except Exception:
          pass
      rotate_lock = globals().get("_COM_WORKER_ROTATE_LOCK")
      if rotate_lock is not None:
        rotate_lock.acquire()
      try:
        with _STATE_LOCK:
          old_q = _STATE.get("com_queue")
          _STATE["com_gen"] = int(_STATE.get("com_gen", 0)) + 1
          _STATE["sw_app"] = None
          _STATE["sw_pid"] = 0
          _STATE["spawning_pid"] = 0
          _STATE["last_preserved_user_pid"] = old_pid
          _STATE["sw_hwnd"] = 0
          _STATE["attached_existing_sw"] = False
          _STATE["attached_user_sw_pid"] = 0
          _STATE["hosting_user_doc"] = False
          _STATE["hosted_user_doc_paths"] = []
          _STATE["busy"] = False
          _STATE["warming_up"] = False
          try:
            sys._bound_worker_sw_app = None
            sys._bound_worker_sw_pid = 0
          except Exception:
            pass
        _start_new_com_worker_thread()
        if old_q is not None:
          try:
            old_q.put_nowait(None)
          except Exception:
            pass
      finally:
        if rotate_lock is not None:
          rotate_lock.release()
      return {
          "status": "detached_user_session",
          "worker_id": WORKER_ID,
          "old_pid": old_pid,
          "sw_pid": 0,
          "sw_hwnd": 0,
          "non_destructive_timeout": True,
          "preserved_user_pid": old_pid,
          "error": (
              f"Preserved user-owned SLDWORKS PID {old_pid} without killing;"
              " released COM reference cleanly."
          ),
      }
    active_preserved = _safe_int(_STATE.get("last_preserved_user_pid"), 0)
    if old_pid <= 0 and active_preserved > 0:
      if _is_pid_alive(active_preserved):
        return {
            "status": "detached_user_session",
            "worker_id": WORKER_ID,
            "old_pid": old_pid,
            "sw_pid": 0,
            "sw_hwnd": 0,
            "non_destructive_timeout": True,
            "preserved_user_pid": active_preserved,
            "error": (
                f"Preserved user-owned SLDWORKS PID {active_preserved} is"
                " still running; skipping duplicate recycle/warmup."
            ),
        }
      with _STATE_LOCK:
        if (
            _safe_int(_STATE.get("last_preserved_user_pid"), 0)
            == active_preserved
        ):
          _STATE["last_preserved_user_pid"] = 0
    now_r = time.time()
    if (
        bool(_STATE.get("warming_up", False))
        and (now_r - float(_STATE.get("last_recycle_at") or 0.0)) < 75.0
    ):
      return {
          "status": "warming_up",
          "worker_id": WORKER_ID,
          "sw_pid": _STATE.get("sw_pid", 0),
          "error": "warming_up",
      }
    _STATE["last_recycle_at"] = now_r
    _STATE["warming_up"] = True
    try:
      _flk = r"C:\sw_pool\cosmos_fea.excl"
      if os.path.exists(_flk):
        with open(_flk, "r", encoding="utf-8", errors="ignore") as _ff:
          if _ff.read().strip().startswith(f"{WORKER_ID}:"):
            os.remove(_flk)
    except Exception:
      pass
    spawning_pid = _safe_int(_STATE.get("spawning_pid"), 0)
    pid_file = os.path.join(WORK_DIR, "sw_pid.txt")
    pids_to_kill = set()
    if old_pid > 0:
      pids_to_kill.add(old_pid)
    if spawning_pid > 0:
      pids_to_kill.add(spawning_pid)
    if os.path.exists(pid_file):
      try:
        sp = _safe_int(open(pid_file, "r", encoding="utf-8").read().strip(), 0)
        if sp > 0:
          pids_to_kill.add(sp)
      except Exception:
        pass
      try:
        os.remove(pid_file)
      except Exception:
        pass
    preserved_pids = []
    killed_pids = set()
    for kp in list(pids_to_kill):
      if _is_user_owned_pid(int(kp)) or _pid_has_external_user_doc(int(kp)):
        _record_user_owned_pid(int(kp))
        pids_to_kill.discard(kp)
        preserved_pids.append(int(kp))
        continue
      try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(int(kp))],
            capture_output=True,
            timeout=6,
        )
      except Exception:
        try:
          os.kill(int(kp), 9)
        except Exception:
          pass
      killed_pids.add(int(kp))
    rotate_lock = globals().get("_COM_WORKER_ROTATE_LOCK")
    if rotate_lock is not None:
      rotate_lock.acquire()
    try:
      with _STATE_LOCK:
        old_q = _STATE.get("com_queue")
        _STATE["com_gen"] = int(_STATE.get("com_gen", 0)) + 1
        _STATE["sw_app"] = None
        _STATE["sw_pid"] = 0
        _STATE["spawning_pid"] = 0
        _STATE["sw_hwnd"] = 0
        _STATE["attached_existing_sw"] = False
        _STATE["attached_user_sw_pid"] = 0
        _STATE["hosting_user_doc"] = False
        _STATE["hosted_user_doc_paths"] = []
        _STATE["busy"] = False
        _STATE["warming_up"] = True
        spawned = _STATE.get("daemon_spawned_pids")
        if isinstance(spawned, set):
          spawned.difference_update(killed_pids)
        try:
          sys._bound_worker_sw_app = None
          sys._bound_worker_sw_pid = 0
        except Exception:
          pass
      new_q = _start_new_com_worker_thread()
      if old_q is not None:
        try:
          old_q.put_nowait(None)
        except Exception:
          pass
      evt = threading.Event()
      box: dict = {}
      new_q.put(("warmup", {"force_new": True}, evt, box))
    finally:
      if rotate_lock is not None:
        rotate_lock.release()
  finally:
    _RECYCLE_LOCK.release()
  if wait_warmup_s > 0:
    evt.wait(timeout=wait_warmup_s)
  return {
      "status": "restarted" if _STATE.get("sw_pid", 0) > 0 else "warming_up",
      "worker_id": WORKER_ID,
      "old_pid": old_pid,
      "sw_pid": _STATE.get("sw_pid", 0),
      "sw_hwnd": _STATE.get("sw_hwnd", 0),
      "preserved_user_pids": sorted(preserved_pids),
      "error": _STATE.get("last_warmup_error", ""),
  }


def _collect_win32_sessions_and_files(
    scan_directory: str = "",
) -> dict[str, Any]:
  """Lists SolidWorks sessions, storage roots, and files without COM/ROT locks.

  Safe to execute on the HTTP handler thread while the worker's COM STA thread
  is busy executing a long job or respawning SolidWorks.
  """
  pool_pids: dict[int, int] = {}
  for pfile in glob.glob(r"C:\sw_pool\worker_*\sw_pid.txt"):
    try:
      wslot = int(os.path.basename(os.path.dirname(pfile)).split("_")[-1])
      with open(pfile, "r", encoding="utf-8") as pf:
        wpid = int(pf.read().strip())
      if wpid > 0:
        pool_pids[wpid] = wslot
    except Exception:
      pass

  real_sw_pids: set[int] = set()
  try:
    tl_out = subprocess.check_output(
        ["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=3.0,
    )
    for ln in tl_out.splitlines():
      cols = [c.strip().strip('"') for c in ln.split('","')]
      if len(cols) >= 2 and cols[1].isdigit():
        real_sw_pids.add(int(cols[1]))
  except Exception:
    pass

  fg_hwnd = 0
  win_meta_by_pid: dict[int, dict[str, Any]] = {}
  if win32gui is not None and win32process is not None:
    try:
      fg_hwnd = int(win32gui.GetForegroundWindow() or 0)
    except Exception:
      fg_hwnd = 0
    z_counter = [0]

    def _enum_sw_cb(hwnd, _):
      try:
        if not win32gui.IsWindowVisible(hwnd):
          return True
        _, wpid = win32process.GetWindowThreadProcessId(hwnd)
        wpid = int(wpid or 0)
        if wpid <= 0:
          return True
        wcls = str(win32gui.GetClassName(hwnd) or "")
        wtitle = str(win32gui.GetWindowText(hwnd) or "").strip()
        if real_sw_pids:
          if (
              wpid not in real_sw_pids
              or not wcls.startswith("Afx:")
              or not wtitle
          ):
            return True
        elif "SOLIDWORKS" not in wtitle.upper() or not wcls.startswith("Afx:"):
          return True
        z_idx = z_counter[0]
        z_counter[0] += 1
        prev = win_meta_by_pid.get(wpid)
        if prev is None or len(wtitle) > len(prev["window_title"]):
          win_meta_by_pid[wpid] = {
              "window_title": wtitle,
              "hwnd": int(hwnd),
              "is_foreground_window": bool(fg_hwnd and int(hwnd) == fg_hwnd),
              "z_order_rank": (
                  prev["z_order_rank"] if prev is not None else z_idx
              ),
          }
      except Exception:
        pass
      return True

    try:
      win32gui.EnumWindows(_enum_sw_cb, None)
    except Exception:
      pass

  user_sessions: list[dict[str, Any]] = []
  worker_sessions: list[dict[str, Any]] = []
  seen_pids: set[int] = set()
  for u_pid, wm in sorted(
      win_meta_by_pid.items(), key=lambda kv: kv[1]["z_order_rank"]
  ):
    seen_pids.add(u_pid)
    w_title = wm["window_title"]
    m_br = re.search(r"\[([^\]]+)\]", w_title)
    if m_br:
      parsed_title = m_br.group(1).replace("*", "").strip()
    elif "SOLIDWORKS" not in w_title.upper():
      parsed_title = w_title.replace("*", "").strip()
    else:
      parsed_title = ""
    entry: dict[str, Any] = {
        "sw_pid": u_pid,
        "window_title": w_title,
        "hwnd": wm["hwnd"],
        "is_foreground_window": wm["is_foreground_window"],
        "z_order_rank": wm["z_order_rank"],
        "active_doc_title": parsed_title,
        "open_documents": (
            [{"title": parsed_title, "path": "", "is_active_tab": True}]
            if parsed_title
            else []
        ),
        "rot_registered": False,
        "discovered_via": "win32_non_com_fallback",
    }
    if u_pid in pool_pids and not parsed_title:
      entry["worker_slot"] = pool_pids[u_pid]
      worker_sessions.append(entry)
    else:
      if u_pid in pool_pids:
        entry["worker_slot"] = pool_pids[u_pid]
        entry["hosted_in_worker_slot"] = True
      user_sessions.append(entry)

  for pid_val in sorted(real_sw_pids):
    if pid_val in seen_pids:
      continue
    entry_headless: dict[str, Any] = {
        "sw_pid": pid_val,
        "window_title": "",
        "active_doc_title": "",
        "open_documents": [],
        "rot_registered": False,
        "discovered_via": "tasklist_non_com_fallback",
    }
    if pid_val in pool_pids:
      entry_headless["worker_slot"] = pool_pids[pid_val]
      worker_sessions.append(entry_headless)
    else:
      user_sessions.append(entry_headless)

  storage_roots: list[dict[str, str]] = []
  user_home = os.path.expanduser("~")
  if os.path.isdir(r"C:\SWPDM"):
    try:
      for vname in sorted(os.listdir(r"C:\SWPDM")):
        vpath = os.path.join(r"C:\SWPDM", vname)
        if os.path.isdir(vpath):
          storage_roots.append({
              "tier": "swpdm_vault",
              "path": vpath,
              "vault_name": vname,
          })
    except OSError:
      pass

  net_roots_out: list[dict[str, str]] = []

  def _probe_net_roots() -> None:
    for gd in (r"G:\Shared drives", r"G:\My Drive"):
      try:
        if os.path.isdir(gd):
          net_roots_out.append({
              "tier": "google_drive_desktop",
              "path": gd,
              "doc": (
                  "Google Drive for Desktop (use working_copy mode to avoid"
                  " binary sync conflicts)"
              ),
          })
      except Exception:
        pass

  net_thr = threading.Thread(target=_probe_net_roots, daemon=True)
  net_thr.start()
  net_thr.join(timeout=2.0)
  storage_roots.extend(net_roots_out)
  for sub in ("Documents", "Desktop", "Downloads"):
    cand = os.path.join(user_home, sub)
    if os.path.isdir(cand):
      storage_roots.append({"tier": "local_user_folder", "path": cand})

  scanned_files: list[dict[str, Any]] = []
  scan_dir = str(scan_directory or "").strip()
  if scan_dir and os.path.isdir(scan_dir):
    exts = (
        ".sldprt",
        ".sldasm",
        ".slddrw",
        ".step",
        ".stp",
        ".iges",
        ".igs",
        ".stl",
    )
    scan_root_abs = os.path.abspath(scan_dir)
    for r_dir, d_names, f_names in os.walk(scan_root_abs):
      rel_d = os.path.relpath(r_dir, scan_root_abs)
      depth = 0 if rel_d == "." else (rel_d.count(os.sep) + 1)
      if depth >= 3:
        d_names[:] = []
      else:
        d_names[:] = [
            d
            for d in sorted(d_names)
            if not d.startswith(".")
            and d.lower() not in ("__pycache__", "$recycle.bin")
        ]
      for fn in sorted(f_names):
        if fn.startswith("~$") or not fn.lower().endswith(exts):
          continue
        fp = os.path.join(r_dir, fn)
        if os.path.isfile(fp):
          try:
            st = os.stat(fp)
            ro = not bool(st.st_mode & stat.S_IWRITE)
            lock_f = os.path.join(r_dir, "~$" + fn)
            scanned_files.append({
                "name": fn,
                "relative_path": os.path.relpath(fp, scan_root_abs),
                "path": fp,
                "size_bytes": st.st_size,
                "read_only_checked_in": ro,
                "has_sw_lock_file": os.path.exists(lock_f),
            })
          except OSError:
            pass

  busy_flag = bool(_STATE.get("busy", False))
  busy_started = _safe_float(_STATE.get("job_started_at"), 0.0)
  job_elapsed = (
      round(max(0.0, time.time() - busy_started), 3)
      if (busy_flag and busy_started > 0.0)
      else 0.0
  )
  return {
      "user_interactive_sessions": user_sessions,
      "background_worker_sessions": worker_sessions,
      "on_screen_context": None,
      "storage_roots": storage_roots,
      "scan_directory": scan_dir,
      "scanned_files": scanned_files,
      "project_assembly_tree": (
          {"skipped_reason": "worker_com_busy"}
          if (scan_dir and scanned_files)
          else None
      ),
      "worker_id": WORKER_ID,
      "worker_busy": busy_flag,
      "warming_up": bool(_STATE.get("warming_up", False)),
      "job_elapsed_s": job_elapsed,
      "blocking_dialogs": list(_STATE.get("blocking_dialogs") or []),
  }


class _PoolHTTPServer(daemon_http_core.ReusableThreadingHTTPServer):
  request_queue_size = 64


class PoolRequestHandler(BaseHTTPRequestHandler):

  MAX_POST_BODY_BYTES = 24 * 1024 * 1024

  def log_message(self, format: str, *args: Any) -> None:
    return

  def _send_json(self, code: int, payload: dict) -> None:
    daemon_http_core.send_json(self, code, payload)

  def _rejected(self, *, is_post: bool) -> bool:
    err = daemon_http_core.validate_request(
        self.headers,
        self.path,
        auth_token=AUTH_TOKEN,
        is_post=is_post,
        bind_host="127.0.0.1",
        bind_all_error_hint="--auth_token / GEMCAD_SW_DAEMON_TOKEN",
    )
    if err is None:
      return False
    self._send_json(err[0], {"status": "error", "error": err[1]})
    return True

  @staticmethod
  def _sw_jobs_map() -> dict:
    jobs = _STATE.get("_active_sw_jobs")
    if not isinstance(jobs, dict):
      jobs = {}
      _STATE["_active_sw_jobs"] = jobs
    return jobs

  @classmethod
  def _prune_sw_jobs_unlocked(cls, now_t: float) -> None:
    jobs = cls._sw_jobs_map()
    expired = []
    for jid, rec in list(jobs.items()):
      done_at = rec.get("done_at")
      if done_at is not None and (now_t - float(done_at)) >= 300.0:
        expired.append(jid)
    for jid in expired:
      jobs.pop(jid, None)
    while len(jobs) > 16:
      done_recs = sorted(
          (r for r in jobs.values() if r.get("done_at") is not None),
          key=lambda r: float(r.get("done_at") or 0.0),
      )
      if not done_recs:
        break
      jobs.pop(done_recs[0]["job_id"], None)

  @staticmethod
  def _clear_sw_exec_state() -> None:
    with _STATE_LOCK:
      _STATE["busy"] = False
      _STATE["job_started_at"] = 0.0
      _STATE["job_timeout_s"] = None
      _STATE["protect_user_session"] = False
      _STATE["exec_attached_sw_pid"] = 0
      _STATE["exec_main_hwnd"] = 0
      _STATE["exec_monitored_pids"] = []
      _STATE["exec_baseline_dialog_hwnds"] = set()
      _STATE["blocking_dialogs"] = []
      _STATE["active_job_liveness"] = {}
    reset_liveness = globals().get("_reset_sw_liveness_tracker")
    if callable(reset_liveness):
      reset_liveness()

  @staticmethod
  def _enqueue_sw_com_work(
      op: str, payload: dict, done_evt: threading.Event, box: dict
  ) -> Any:
    """Atomically reads `_STATE['com_queue']` and enqueues COM work under `_COM_WORKER_ROTATE_LOCK` + `_STATE_LOCK`."""
    rotate_lock = globals().get("_COM_WORKER_ROTATE_LOCK")
    while True:
      if rotate_lock is not None:
        rotate_lock.acquire()
      try:
        with _STATE_LOCK:
          q = _STATE.get("com_queue")
          if q is not None:
            q.put((op, payload, done_evt, box))
            return q
        _start_new_com_worker_thread()
      finally:
        if rotate_lock is not None:
          rotate_lock.release()

  def _maybe_send_capabilities_busy_fallback(
      self, *, probe_st: bool, cached_c: Any
  ) -> bool:
    """Handles `/capabilities` requests cleanly when COM is busy or wedged."""
    with _STATE_LOCK:
      is_busy = bool(_STATE.get("busy", False))
      wedged_evt = _STATE.get("com_wedged_event")
      if wedged_evt is not None and wedged_evt.is_set():
        _STATE["com_wedged_event"] = None
        _STATE["com_wedged_since"] = 0.0
        _STATE["com_wedged_pid"] = 0
        is_wedged = False
      else:
        is_wedged = wedged_evt is not None
    if is_wedged and probe_st:
      busy_resp = self._check_sw_wedged_com_busy_response({})
      if busy_resp is not None:
        self._send_json(200, busy_resp)
        return True
    if not (is_busy or is_wedged) or probe_st:
      return False
    if cached_c:
      self._send_json(
          200,
          {
              "status": "ok",
              "worker_id": WORKER_ID,
              "cached": True,
              "busy_fallback": True,
              "capabilities": cached_c,
          },
      )
      return True
    try:
      _sw_cap_mod = _load_sw_client_capabilities()
      static_caps = _sw_cap_mod.discover_client_capabilities(
          sw_app=None, probe_flexnet=True, auto_load_simulation=False
      )
      self._send_json(
          200,
          {
              "status": "ok",
              "worker_id": WORKER_ID,
              "cached": False,
              "busy_fallback": True,
              "capabilities": static_caps,
          },
      )
    except Exception as cap_err:
      self._send_json(
          500,
          {
              "status": "error",
              "worker_id": WORKER_ID,
              "error": str(cap_err),
          },
      )
    return True

  @classmethod
  def _resolve_live_pid(cls, req: dict | None = None) -> int:
    del cls
    return _safe_int(_effective_target_sw_pid(req), 0)

  _WEDGED_ASK_USER_ELAPSED_S = 300.0

  @classmethod
  def _record_sw_wedged_com_wait(
      cls,
      q: Any,
      done_evt: threading.Event | None,
      req: dict | None = None,
  ) -> None:
    if done_evt is None or done_evt.is_set():
      return
    resolved_pid = cls._resolve_live_pid(req)
    with _STATE_LOCK:
      if _STATE.get("com_queue") is q:
        wedged_pid = resolved_pid
        if wedged_pid <= 0:
          wedged_pid = _safe_int(_STATE.get("last_preserved_user_pid"), 0)
        if wedged_pid <= 0:
          pos_mon_pids = [
              _safe_int(_mpid, 0)
              for _mpid in _STATE.get("exec_monitored_pids") or ()
          ]
          pos_mon_pids = [
              _cand_pid for _cand_pid in pos_mon_pids if _cand_pid > 0
          ]
          if len(pos_mon_pids) == 1:
            wedged_pid = pos_mon_pids[0]
        _STATE["com_wedged_event"] = done_evt
        _STATE["com_wedged_since"] = time.time()
        _STATE["com_wedged_pid"] = wedged_pid

  @classmethod
  def _check_sw_wedged_com_busy_response(cls, req: dict) -> dict | None:
    """Returns a fast `session_busy` payload if a prior COM call is still wedged.

    Args:
      req: Incoming `/exec` request payload used to inspect blocking dialogs.

    Returns:
      A `session_busy` dict when the tracked COM `done_evt` is still unset, or
      `None` if no wedged COM wait is active or the prior call has finished.
    """
    with _STATE_LOCK:
      wedged_evt = _STATE.get("com_wedged_event")
      wedged_since = _safe_float(_STATE.get("com_wedged_since"), 0.0)
      wedged_pid = _safe_int(_STATE.get("com_wedged_pid"), 0)
      preserved_pid_state = _safe_int(_STATE.get("last_preserved_user_pid"), 0)
      mon_state_pids = tuple(_STATE.get("exec_monitored_pids") or ())
      live_pid = _safe_int(
          _STATE.get("exec_attached_sw_pid")
          or (
              _STATE.get("attached_user_sw_pid")
              if bool(_STATE.get("attached_existing_sw", False))
              else 0
          )
          or _STATE.get("sw_pid"),
          0,
      )
      base_hwnds = set(_STATE.get("exec_baseline_dialog_hwnds") or ())
      main_h = _safe_int(_STATE.get("sw_hwnd"), 0)
      if wedged_evt is None:
        return None
      if wedged_evt.is_set():
        _STATE["com_wedged_event"] = None
        _STATE["com_wedged_since"] = 0.0
        _STATE["com_wedged_pid"] = 0
        return None
    req_live_pid = cls._resolve_live_pid(req)
    if req_live_pid > 0:
      live_pid = req_live_pid
    eff_pid = wedged_pid or live_pid or preserved_pid_state
    obs_dialogs: list[dict] = []
    mon_pids: set[int] = set()
    resolve_pids = globals().get("_resolve_monitored_sw_pids")
    collect_modals = globals().get("_collect_new_modal_dialogs")
    has_win32 = (
        globals().get("win32gui") is not None
        and globals().get("win32process") is not None
    )
    if has_win32 and callable(resolve_pids) and callable(collect_modals):
      mon_pids = set(resolve_pids(req) or ())
      if eff_pid > 0:
        mon_pids.add(eff_pid)
      if mon_pids:
        try:
          obs_dialogs = list(
              collect_modals(
                  mon_pids, baseline_hwnds=base_hwnds, main_hwnd=main_h
              )
              or []
          )
        except Exception:  # pylint: disable=broad-exception-caught
          obs_dialogs = []
    if eff_pid <= 0:
      for _d in obs_dialogs:
        _dpid = _safe_int(_d.get("pid"), 0)
        if _dpid > 0:
          eff_pid = _dpid
          break
    if eff_pid <= 0:
      pos_state_pids = [_safe_int(_p, 0) for _p in mon_state_pids]
      pos_state_pids = [_p for _p in pos_state_pids if _p > 0]
      if len(pos_state_pids) == 1:
        eff_pid = pos_state_pids[0]
      elif len(mon_pids) == 1:
        _only_pid = _safe_int(next(iter(mon_pids)), 0)
        if _only_pid > 0:
          eff_pid = _only_pid
    wedged_elapsed_s = (
        round(max(0.0, time.time() - wedged_since), 3)
        if wedged_since > 0.0
        else 0.0
    )
    dlg_suffix = ""
    if obs_dialogs:
      dlg_titles = ", ".join(
          repr(d.get("title") or "(untitled)") for d in obs_dialogs[:3]
      )
      dlg_suffix = f" Blocking SOLIDWORKS modal dialog(s): {dlg_titles}."
    ask_user_timeout = (
        not obs_dialogs
    ) and wedged_elapsed_s >= cls._WEDGED_ASK_USER_ELAPSED_S
    stop_and_ask = bool(obs_dialogs) or ask_user_timeout
    recommended_poll = None if stop_and_ask else 5
    sldworks_desc = (
        f"preserved SLDWORKS PID {eff_pid}"
        if eff_pid > 0
        else "the preserved SLDWORKS session"
    )
    sw_win_desc = (
        f"SOLIDWORKS PID {eff_pid}"
        if eff_pid > 0
        else "the preserved SOLIDWORKS session"
    )
    if obs_dialogs:
      remediation = (
          f"Ask the engineer to dismiss any save/open prompt in {sw_win_desc}"
          " before continuing, or call"
          " `sw_attach_or_open_project(mode='detach')` to release the"
          " preserved desktop session."
      )
    elif ask_user_timeout:
      remediation = (
          f"No modal dialogs are visible, and {sw_win_desc} has remained"
          f" unresponsive for {wedged_elapsed_s}s. Stop polling; ask the"
          " engineer to check or close SOLIDWORKS, or call"
          " `sw_attach_or_open_project(mode='detach')` to release the"
          " preserved desktop session."
      )
    else:
      remediation = (
          f"No modal dialogs are visible; {sw_win_desc} is still completing"
          " the prior COM call. Wait a few seconds and retry, or call"
          " `sw_attach_or_open_project(mode='detach')` to release the"
          " preserved desktop session."
      )
    resp = {
        "status": "session_busy",
        "ok": True,
        "busy": True,
        "busy_reason": (
            "modal_dialog_open" if obs_dialogs else "sw_preserved_session_busy"
        ),
        "wait_for_user": stop_and_ask,
        "retryable": not stop_and_ask,
        "recommended_poll_after_s": recommended_poll,
        "error_code": (
            "sw_modal_dialog_blocked"
            if obs_dialogs
            else "sw_preserved_session_busy"
        ),
        "worker_id": WORKER_ID,
        "sw_pid": live_pid,
        "preserved_user_pid": eff_pid,
        "wedged_elapsed_s": wedged_elapsed_s,
        "wall_time_s": 0.0,
        "stdout": "",
        "stderr": "",
        "non_destructive_timeout": True,
        "blocking_dialogs": obs_dialogs,
        "stop_retrying_ask_user": stop_and_ask,
        "error": (
            f"Worker {WORKER_ID} STA COM queue is still busy inside"
            f" {sldworks_desc} from a prior timed-out call"
            f" ({wedged_elapsed_s}s since timeout); failing fast instead of"
            f" queueing another blocking timeout.{dlg_suffix}"
        ),
        "remediation": remediation,
    }
    return resp

  @staticmethod
  def _build_sw_in_progress_response(
      *,
      job_id: str,
      live_pid: int,
      started_at: float,
      exec_timeout_s: float,
      obs_dialogs: list,
      liveness: dict | None = None,
      poll_tool: str = "sw_execute_cad_python",
  ) -> dict:
    elapsed_s = round(max(0.0, time.time() - started_at), 3)
    eff_liveness = dict(liveness) if isinstance(liveness, dict) else {}
    if not eff_liveness:
      with _STATE_LOCK:
        cached = _STATE.get("active_job_liveness")
        if isinstance(cached, dict):
          eff_liveness = dict(cached)
    if not eff_liveness and live_pid > 0:
      sampler = globals().get("_sample_sw_process_tree_activity")
      if callable(sampler):
        eff_liveness = dict(sampler({live_pid}) or {})
    proc_working = bool(eff_liveness.get("actively_working"))
    eff_timeout_s = round(
        _safe_float(exec_timeout_s, DEFAULT_COM_EXEC_TIMEOUT_S), 3
    )
    remaining_s = round(max(0.0, eff_timeout_s - elapsed_s), 2)
    activity_note = (
        " SOLIDWORKS is actively computing (CPU/I/O advancing); continue"
        " polling without cancelling or recycling."
        if proc_working
        else ""
    )
    budget_note = (
        f" Watchdog budget: {remaining_s:.1f}s remaining of"
        f" {eff_timeout_s:.1f}s (`timeout_s`); increase `timeout_s` on the next"
        " call if this loop needs longer."
        if remaining_s <= 30.0
        else ""
    )
    eff_poll_tool = str(poll_tool or "sw_execute_cad_python").strip()
    if eff_poll_tool == "sw_new_or_open_document":
      poll_call_hint = f"sw_new_or_open_document(job_id={job_id!r})"
    else:
      poll_call_hint = (
          f"sw_execute_cad_python(python_code='', job_id={job_id!r})"
      )
    return {
        "status": "in_progress",
        "ok": True,
        "running": True,
        "job_id": job_id,
        "poll_tool": eff_poll_tool,
        "worker_id": WORKER_ID,
        "sw_pid": live_pid,
        "elapsed_s": elapsed_s,
        "exec_timeout_s": eff_timeout_s,
        "timeout_s": eff_timeout_s,
        "remaining_s": remaining_s,
        "remaining_timeout_s": remaining_s,
        "recommended_poll_after_s": 5,
        "blocking_dialogs": list(obs_dialogs or []),
        "process_working": proc_working,
        "liveness": eff_liveness,
        "poll_hint": (
            f"Call `{poll_call_hint}`"
            " in ~5s to collect the completed SolidWorks COM result without"
            f" interrupting SLDWORKS.{activity_note}{budget_note}"
        ),
    }

  @classmethod
  def _build_sw_modal_stall_response(
      cls,
      *,
      modal_stalled_dialogs: list,
      preexisting_modal_stalled: bool,
      modal_stall_timeout_s,
      preexisting_modal_timeout_s,
      started_at: float,
      req: dict | None = None,
  ) -> dict:
    _STATE["jobs_failed"] += 1
    live_pid = cls._resolve_live_pid(req)
    elapsed_s = round(max(0.0, time.time() - started_at), 3)
    dhc_mod = globals().get("daemon_http_core")
    fmt_dlgs = (
        getattr(dhc_mod, "format_blocking_dialog_summaries", None)
        if dhc_mod is not None
        else None
    )
    dlg_titles = (
        fmt_dlgs(modal_stalled_dialogs)
        if callable(fmt_dlgs)
        else ", ".join(
            repr(d.get("title") or "(untitled)")
            for d in modal_stalled_dialogs[:3]
        )
    ) or "'(untitled)'"
    stall_threshold_s = (
        preexisting_modal_timeout_s
        if preexisting_modal_stalled and preexisting_modal_timeout_s is not None
        else modal_stall_timeout_s
    )
    modal_prefix = (
        "pre-existing blocking SOLIDWORKS modal dialog(s)"
        if preexisting_modal_stalled
        else "blocking SOLIDWORKS modal dialog(s)"
    )
    is_daemon_spawned = _is_daemon_spawned_pid(live_pid)
    is_user_owned = _is_user_owned_pid(live_pid)
    req_att_pid = _extract_req_attached_sw_pid(req)
    is_user_protected = live_pid > 0 and (
        is_user_owned
        or req_att_pid > 0
        or bool(_STATE.get("hosting_user_doc", False))
        or bool(_STATE.get("attached_existing_sw", False))
        or bool(_STATE.get("protect_user_session", False))
        or not is_daemon_spawned
    )
    stall_resp = {
        "status": "session_busy",
        "ok": True,
        "busy": True,
        "busy_reason": "modal_dialog_open",
        "error_code": "sw_modal_dialog_blocked",
        "wait_for_user": True,
        "retryable": False,
        "recommended_poll_after_s": None,
        "stop_retrying_ask_user": True,
        "worker_id": WORKER_ID,
        "sw_pid": live_pid,
        "wall_time_s": elapsed_s,
        "stdout": "",
        "stderr": "",
        "non_destructive_timeout": True,
        "user_session_preserved": bool(is_user_protected),
        "preexisting_modal_blocked": preexisting_modal_stalled,
        "blocking_dialogs": modal_stalled_dialogs,
        "remediation": (
            "Stop issuing SOLIDWORKS COM retries; ask the engineer to dismiss"
            f" the blocking modal dialog ({dlg_titles}) in SOLIDWORKS before"
            " continuing."
        ),
        "error": (
            f"Worker {WORKER_ID} detected {modal_prefix} ({dlg_titles}) open"
            f" for >={stall_threshold_s}s; reporting without clicking or"
            f" killing live SLDWORKS PID {live_pid}."
        ),
    }
    if is_user_protected:
      stall_resp["preserved_user_pid"] = live_pid
    elif live_pid > 0 and is_daemon_spawned:
      stall_resp["daemon_spawned_pid"] = live_pid
    return stall_resp

  @classmethod
  def _finalize_sw_exec_timeout_response(
      cls, req: dict, exec_timeout_s: float
  ) -> dict:
    _STATE["jobs_failed"] += 1
    live_pid = cls._resolve_live_pid(req)
    obs_dialogs = _get_observed_blocking_dialogs(req)
    dlg_suffix = ""
    if obs_dialogs:
      dhc_mod = globals().get("daemon_http_core")
      fmt_dlgs = (
          getattr(dhc_mod, "format_blocking_dialog_summaries", None)
          if dhc_mod is not None
          else None
      )
      dlg_titles = (
          fmt_dlgs(obs_dialogs)
          if callable(fmt_dlgs)
          else ", ".join(
              repr(d.get("title") or "(untitled)") for d in obs_dialogs[:3]
          )
      ) or "'(untitled)'"
      dlg_suffix = (
          f" Blocking SOLIDWORKS modal dialog(s) detected: {dlg_titles}."
      )
    if bool(req.get("no_kill_on_timeout", False)):
      if obs_dialogs:
        pres_remediation = (
            "Ask the engineer to dismiss the blocking modal dialog in"
            f" SOLIDWORKS PID {live_pid} before retrying, or call"
            " `sw_attach_or_open_project(mode='detach')` to release the"
            " preserved session."
        )
      else:
        pres_remediation = (
            f"Preserved SolidWorks PID {live_pid} without killing; the"
            " timed-out COM call may still be running in that window. Wait for"
            " it to finish, pass a higher `timeout_s` (or extend `timeout_s`"
            " when polling `job_id`), or call"
            " `sw_attach_or_open_project(mode='detach')`."
        )
      timeout_resp = {
          "status": "error",
          "error_code": "sw_preserved_session_timeout",
          "worker_id": WORKER_ID,
          "sw_pid": live_pid,
          "wall_time_s": round(
              _safe_float(exec_timeout_s, DEFAULT_COM_EXEC_TIMEOUT_S), 3
          ),
          "stdout": "",
          "stderr": "",
          "non_destructive_timeout": True,
          "user_session_preserved": bool(live_pid > 0),
          "blocking_dialogs": obs_dialogs,
          "remediation": pres_remediation,
          "error": (
              f"Worker {WORKER_ID} protected-session call exceeded"
              f" {exec_timeout_s}s watchdog; preserved live SLDWORKS PID"
              f" {live_pid} without killing.{dlg_suffix}"
          ),
      }
      if live_pid > 0:
        timeout_resp["preserved_user_pid"] = live_pid
      return timeout_resp
    if live_pid <= 0:
      return {
          "status": "error",
          "error_code": "sw_worker_respawning",
          "worker_id": WORKER_ID,
          "sw_pid": 0,
          "spawning_pid": _safe_int(_STATE.get("spawning_pid"), 0),
          "warming_up": bool(_STATE.get("warming_up", False)),
          "wall_time_s": round(
              _safe_float(exec_timeout_s, DEFAULT_COM_EXEC_TIMEOUT_S), 3
          ),
          "stdout": "",
          "stderr": "",
          "blocking_dialogs": obs_dialogs,
          "error": (
              f"Worker {WORKER_ID} COM execution exceeded {exec_timeout_s}s"
              " watchdog while SOLIDWORKS is respawning/unbound (sw_pid=0);"
              f" retry after warmup completes.{dlg_suffix}"
          ),
      }
    rec = _force_kill_and_recycle_com_worker(wait_warmup_s=0.0)
    if bool(rec.get("non_destructive_timeout", False)):
      preserved_pid = _safe_int(rec.get("preserved_user_pid"), live_pid)
      return {
          "status": "error",
          "error_code": "sw_preserved_session_timeout",
          "worker_id": WORKER_ID,
          "sw_pid": 0,
          "wall_time_s": round(
              _safe_float(exec_timeout_s, DEFAULT_COM_EXEC_TIMEOUT_S), 3
          ),
          "stdout": "",
          "stderr": "",
          "non_destructive_timeout": True,
          "user_session_preserved": True,
          "preserved_user_pid": preserved_pid,
          "blocking_dialogs": obs_dialogs,
          "remediation": (
              f"Preserved SolidWorks PID {preserved_pid} without killing; its"
              " timed-out COM call may still be running inside that window."
              " Wait before retrying, use a larger `timeout_s`, or save and"
              " close that SolidWorks window rather than spawning extra"
              " instances."
          ),
          "error": (
              f"Worker {WORKER_ID} COM execution exceeded {exec_timeout_s}s"
              f" watchdog; preserved user-owned SLDWORKS PID {preserved_pid}"
              " without killing and detached COM reference cleanly."
              f"{dlg_suffix}"
          ),
      }
    rec_old_pid = _safe_int(rec.get("old_pid"), 0)
    if rec_old_pid <= 0 or (
        rec.get("status") == "warming_up"
        and rec.get("error") in ("warming_up", "recycle_already_in_progress")
    ):
      return {
          "status": "error",
          "error_code": "sw_worker_respawning",
          "worker_id": WORKER_ID,
          "sw_pid": 0,
          "spawning_pid": _safe_int(_STATE.get("spawning_pid"), 0),
          "warming_up": True,
          "wall_time_s": round(
              _safe_float(exec_timeout_s, DEFAULT_COM_EXEC_TIMEOUT_S), 3
          ),
          "stdout": "",
          "stderr": "",
          "blocking_dialogs": obs_dialogs,
          "error": (
              f"Worker {WORKER_ID} COM execution exceeded {exec_timeout_s}s"
              " watchdog while SOLIDWORKS is respawning/unbound (sw_pid=0);"
              f" retry after warmup completes.{dlg_suffix}"
          ),
      }
    return {
        "status": "error",
        "error_code": "sw_com_exec_timeout",
        "worker_id": WORKER_ID,
        "sw_pid": rec.get("sw_pid", 0),
        "wall_time_s": round(
            _safe_float(exec_timeout_s, DEFAULT_COM_EXEC_TIMEOUT_S), 3
        ),
        "stdout": "",
        "stderr": "",
        "user_session_preserved": False,
        "blocking_dialogs": obs_dialogs,
        "remediation": (
            "The wedged background SolidWorks worker was recycled and is"
            " respawning. Wait ~5-10s and retry with a larger `timeout_s` if"
            " the CAD operation is heavy."
        ),
        "error": (
            f"Worker {WORKER_ID} COM execution exceeded {exec_timeout_s}s"
            f" watchdog; wedged PID {rec_old_pid} killed and auto-respawning."
            f"{dlg_suffix}"
        ),
    }

  @classmethod
  def _unbiased_working_clock_s(cls) -> float:
    """Returns monotonic seconds excluding Windows sleep/hibernate time."""
    if getattr(os, "name", "") == "nt":
      try:
        ticks = ctypes.c_uint64(0)
        if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(  # type: ignore[attr-defined]
            ctypes.byref(ticks)
        ):
          return float(ticks.value) / 10_000_000.0
      except (AttributeError, OSError):
        pass
    return time.monotonic()

  @classmethod
  def _wait_sw_exec_window(
      cls,
      *,
      req: dict,
      done_evt: threading.Event,
      exec_started_t: float,
      window_deadline: float,
      is_live_protected_req: bool,
      modal_stall_timeout_s,
      preexisting_modal_timeout_s,
      baseline_hwnds: set,
      modal_first_seen: dict,
      deadline_fn: Any = None,
      exec_started_work_t: float | None = None,
  ) -> tuple[bool, list, bool]:
    del is_live_protected_req
    resolve_pids = globals().get("_resolve_monitored_sw_pids")
    collect_modals = globals().get("_collect_new_modal_dialogs")
    snap_modals = globals().get("_snapshot_sw_modal_dialogs")
    sampler = globals().get("_sample_sw_process_tree_activity")
    check_modals = (
        modal_stall_timeout_s is not None
        and callable(resolve_pids)
        and callable(collect_modals)
    )
    sample_liveness = callable(sampler) and callable(resolve_pids)
    now_work_init = cls._unbiased_working_clock_s()
    work_anchor = (
        float(exec_started_work_t)
        if exec_started_work_t is not None
        else (now_work_init - max(0.0, time.time() - exec_started_t))
    )
    if check_modals or sample_liveness or callable(deadline_fn):
      last_liveness_t = 0.0
      while True:
        cur_deadline = (
            float(deadline_fn()) if callable(deadline_fn) else window_deadline
        )
        budget_s = max(0.0, cur_deadline - exec_started_t)
        rem_s = (work_anchor + budget_s) - cls._unbiased_working_clock_s()
        if rem_s <= 0.0:
          return False, [], False
        if done_evt.wait(timeout=min(0.25, rem_s)):
          return True, [], False
        now_t = cls._unbiased_working_clock_s()
        cur_pids = resolve_pids(req) if callable(resolve_pids) else set()
        if sample_liveness and (now_t - last_liveness_t) >= 1.0:
          last_liveness_t = now_t
          snap_live = sampler(cur_pids) if callable(sampler) else {}
          if isinstance(snap_live, dict):
            with _STATE_LOCK:
              _STATE["active_job_liveness"] = snap_live
        if not check_modals:
          continue
        cur_main_h = (
            _safe_int(_STATE.get("exec_main_hwnd"), 0)
            if _safe_int(_STATE.get("exec_attached_sw_pid"), 0) > 0
            else _safe_int(_STATE.get("sw_hwnd"), 0)
        )
        new_dlgs = collect_modals(
            cur_pids,
            baseline_hwnds=baseline_hwnds,
            main_hwnd=cur_main_h,
            first_seen_map=modal_first_seen,
            now_t=now_t,
        )
        with _STATE_LOCK:
          _STATE["blocking_dialogs"] = new_dlgs
        if any(
            _safe_float(d.get("age_s"), 0.0) >= modal_stall_timeout_s
            for d in new_dlgs
        ):
          return False, new_dlgs, False
        if (
            baseline_hwnds
            and preexisting_modal_timeout_s is not None
            and callable(snap_modals)
            and (now_t - work_anchor) >= preexisting_modal_timeout_s
        ):
          cur_all = snap_modals(cur_pids, main_hwnd=cur_main_h)
          still_open = [
              dict(
                  info,
                  age_s=round(max(0.0, now_t - work_anchor), 3),
                  preexisting=True,
              )
              for h, info in cur_all.items()
              if h in baseline_hwnds
          ]
          if still_open:
            with _STATE_LOCK:
              _STATE["blocking_dialogs"] = still_open
            return False, still_open, True
    budget_s = max(0.0, window_deadline - exec_started_t)
    while True:
      rem_s = (work_anchor + budget_s) - cls._unbiased_working_clock_s()
      if rem_s <= 0.0:
        return False, [], False
      if done_evt.wait(timeout=min(0.25, rem_s)):
        return True, [], False

  @classmethod
  def _watch_sw_async_job(
      cls,
      *,
      job_rec: dict,
      req: dict,
      done_evt: threading.Event,
      com_queue: Any = None,
      box: dict,
      exec_started_t: float,
      exec_timeout_s: float,
      is_live_protected_req: bool,
      modal_stall_timeout_s,
      preexisting_modal_timeout_s,
      baseline_hwnds: set,
      modal_first_seen: dict,
      exec_started_work_t: float | None = None,
  ) -> None:
    def _current_exec_timeout_s() -> float:
      with _STATE_LOCK:
        return _safe_float(job_rec.get("exec_timeout_s"), exec_timeout_s)

    try:
      finished, modal_stalled, pre_stalled = cls._wait_sw_exec_window(
          req=req,
          done_evt=done_evt,
          exec_started_t=exec_started_t,
          window_deadline=exec_started_t + exec_timeout_s,
          is_live_protected_req=is_live_protected_req,
          modal_stall_timeout_s=modal_stall_timeout_s,
          preexisting_modal_timeout_s=preexisting_modal_timeout_s,
          baseline_hwnds=baseline_hwnds,
          modal_first_seen=modal_first_seen,
          deadline_fn=lambda: exec_started_t + _current_exec_timeout_s(),
          exec_started_work_t=exec_started_work_t,
      )
      if modal_stalled:
        final_code = 200
        final_res = cls._build_sw_modal_stall_response(
            modal_stalled_dialogs=modal_stalled,
            preexisting_modal_stalled=pre_stalled,
            modal_stall_timeout_s=modal_stall_timeout_s,
            preexisting_modal_timeout_s=preexisting_modal_timeout_s,
            started_at=exec_started_t,
            req=req,
        )
        cls._record_sw_wedged_com_wait(com_queue, done_evt, req=req)
      elif not finished:
        final_code = 200
        eff_timeout_now = _current_exec_timeout_s()
        final_res = cls._finalize_sw_exec_timeout_response(req, eff_timeout_now)
        cls._record_sw_wedged_com_wait(com_queue, done_evt, req=req)
      else:
        final_code = int(box.get("code", 200) or 200)
        final_res = box.get("result", {"status": "error", "error": "empty_box"})
      with _STATE_LOCK:
        job_rec["final_code"] = final_code
        job_rec["final_result"] = final_res
        job_rec["done_at"] = time.time()
      job_rec["ready_evt"].set()
    finally:
      cls._clear_sw_exec_state()
      _EXEC_LOCK.release()

  def do_GET(self):
    try:
      if self._rejected(is_post=False):
        return
      if self.path.startswith("/capabilities"):
        refresh = (
            "refresh=1" in self.path or "refresh=true" in self.path.lower()
        )
        probe_st = "probe_studies=1" in self.path
        cached_c = _STATE.get("cached_capabilities")
        cached_ts = float(_STATE.get("cached_capabilities_ts") or 0.0)
        if (
            cached_c
            and not refresh
            and not probe_st
            and (time.time() - cached_ts) < 300.0
        ):
          self._send_json(
              200,
              {
                  "status": "ok",
                  "worker_id": WORKER_ID,
                  "cached": True,
                  "capabilities": cached_c,
              },
          )
          return
        if self._maybe_send_capabilities_busy_fallback(
            probe_st=probe_st, cached_c=cached_c
        ):
          return
        done_evt = threading.Event()
        box = {
            "code": 500,
            "result": {
                "status": "error",
                "error": "capabilities probe timed out",
            },
        }
        cap_q = self._enqueue_sw_com_work(
            "capabilities", {"probe_study_creation": probe_st}, done_evt, box
        )
        if not done_evt.wait(timeout=30.0):
          self._record_sw_wedged_com_wait(cap_q, done_evt)
        self._send_json(int(box.get("code", 200)), box.get("result", {}))
        return
      if self.path.startswith("/probe_hw"):
        try:
          self._send_json(
              200, {"status": "ok", "probe": _collect_local_hw_probe()}
          )
        except Exception as e:
          self._send_json(500, {"status": "error", "error": str(e)})
        return
      if self.path.startswith("/health") or self.path.startswith("/status"):
        pid = int(_STATE.get("sw_pid", 0) or 0)
        alive = _is_pid_alive(pid)
        busy = bool(_STATE.get("busy", False))
        warming = bool(_STATE.get("warming_up", False))
        health_authenticated = (
            not AUTH_TOKEN
            or daemon_http_core.validate_request(
                self.headers,
                self.path,
                auth_token=AUTH_TOKEN,
                is_post=False,
                bind_host="127.0.0.1",
                token_exempt_get_paths=(),
                bind_all_error_hint="--auth_token / GEMCAD_SW_DAEMON_TOKEN",
            )
            is None
        )
        if not health_authenticated:
          # Unauthenticated /health and /status return minimal liveness only
          # and never trigger COM worker recycle or expose host paths/PIDs.
          if warming and not alive:
            self._send_json(
                503,
                {
                    "status": "warming_up",
                    "daemon_version": DAEMON_VERSION,
                    "worker_id": WORKER_ID,
                },
            )
            return
          preserved_pid = _safe_int(_STATE.get("last_preserved_user_pid"), 0)
          preserved_alive = preserved_pid > 0 and _is_pid_alive(preserved_pid)
          is_bridge_ready = not alive and bool(_STATE.get("bridge_only", False))
          if alive or is_bridge_ready or preserved_alive:
            self._send_json(
                200,
                {
                    "status": "ok",
                    "daemon_version": DAEMON_VERSION,
                    "worker_id": WORKER_ID,
                    "bridge_only": bool(_STATE.get("bridge_only", False)),
                    "busy": busy,
                },
            )
            return
          self._send_json(
              503,
              {
                  "status": "unhealthy",
                  "daemon_version": DAEMON_VERSION,
                  "worker_id": WORKER_ID,
                  "busy": busy,
              },
          )
          return
        job_age = (
            round(
                time.time()
                - float(_STATE.get("job_started_at") or time.time()),
                2,
            )
            if busy
            else 0.0
        )
        if warming and not alive:
          err_msg = _STATE.get("last_warmup_error") or ""
          self._send_json(
              503,
              {
                  "status": "warming_up",
                  "daemon_version": DAEMON_VERSION,
                  "worker_id": WORKER_ID,
                  "port": LISTEN_PORT,
                  "error": err_msg,
              },
          )
          return
        preserved_pid = _safe_int(_STATE.get("last_preserved_user_pid"), 0)
        preserved_alive = preserved_pid > 0 and _is_pid_alive(preserved_pid)
        if preserved_pid > 0 and not preserved_alive:
          with _STATE_LOCK:
            if (
                _safe_int(_STATE.get("last_preserved_user_pid"), 0)
                == preserved_pid
            ):
              _STATE["last_preserved_user_pid"] = 0
        if (
            not alive
            and (bool(_STATE.get("bridge_only", False)) or preserved_alive)
            and not warming
        ):
          sess_info = _get_windows_session_info()
          self._send_json(
              200,
              {
                  "status": "ok",
                  "daemon_version": DAEMON_VERSION,
                  "bridge_only": bool(_STATE.get("bridge_only", False)),
                  "worker_id": WORKER_ID,
                  "port": LISTEN_PORT,
                  "work_dir": WORK_DIR,
                  "sw_pid": 0,
                  "sw_hwnd": 0,
                  "sw_alive": False,
                  "preserved_user_pid": preserved_pid if preserved_alive else 0,
                  "non_destructive_timeout": bool(preserved_alive),
                  "hosting_user_doc": False,
                  "hosted_user_doc_paths": [],
                  "busy": busy,
                  "job_elapsed_s": job_age,
                  "blocking_dialogs": list(
                      _STATE.get("blocking_dialogs") or []
                  ),
                  "sw_revision": _STATE.get("sw_revision", "32.5.0"),
                  "jobs_completed": _STATE["jobs_completed"],
                  "jobs_failed": _STATE["jobs_failed"],
                  **sess_info,
              },
          )
          return
        if not alive and not busy and not warming:
          if (
              time.time() - float(_STATE.get("last_recycle_at") or 0.0)
          ) >= 60.0:
            threading.Thread(
                target=_force_kill_and_recycle_com_worker,
                kwargs={"wait_warmup_s": 0.0},
                daemon=True,
            ).start()
          self._send_json(
              503,
              {
                  "status": "respawning",
                  "daemon_version": DAEMON_VERSION,
                  "worker_id": WORKER_ID,
                  "port": LISTEN_PORT,
                  "error": _STATE.get("last_warmup_error") or "",
              },
          )
          return
        job_timeout_s = _STATE.get("job_timeout_s")
        timed_out_job = (
            job_timeout_s is not None
            and job_age > (float(job_timeout_s) + 30.0)
        ) or (
            job_timeout_s is None
            and job_age > float(
                os.environ.get("SW_POOL_UNBOUNDED_JOB_STALE_S", "7200.0")
            )
        )
        if not alive or (busy and timed_out_job):
          self._send_json(
              503,
              {
                  "status": "unhealthy",
                  "daemon_version": DAEMON_VERSION,
                  "worker_id": WORKER_ID,
                  "sw_pid": pid,
                  "sw_alive": alive,
                  "busy": busy,
                  "job_elapsed_s": job_age,
              },
          )
          return
        sess_info = _get_windows_session_info()
        self._send_json(
            200,
            {
                "status": "ok",
                "daemon_version": DAEMON_VERSION,
                "worker_id": WORKER_ID,
                "port": LISTEN_PORT,
                "work_dir": WORK_DIR,
                "sw_pid": pid,
                "sw_hwnd": _STATE["sw_hwnd"],
                "sw_alive": alive,
                "hosting_user_doc": bool(_STATE.get("hosting_user_doc", False)),
                "hosted_user_doc_paths": list(
                    _STATE.get("hosted_user_doc_paths") or []
                ),
                "busy": busy,
                "job_elapsed_s": job_age,
                "blocking_dialogs": list(_STATE.get("blocking_dialogs") or []),
                "sw_revision": _STATE.get("sw_revision", "32.5.0"),
                "jobs_completed": _STATE["jobs_completed"],
                "jobs_failed": _STATE["jobs_failed"],
                **sess_info,
            },
        )
        return
      self._send_json(404, {"error": "not_found"})
    except (
        BrokenPipeError,
        ConnectionAbortedError,
        ConnectionResetError,
        OSError,
    ):
      pass

  def do_POST(self):
    try:
      if self._rejected(is_post=True):
        return
      try:
        core_module = daemon_http_core
      except NameError:
        import importlib as _dhc_importlib

        core_module = _dhc_importlib.import_module(
            "google3.learning.gemini.infotasks.physical_engineering"
            ".tool_harness.daemon_http_core"
        )
      req, body_err = core_module.read_json_post_body(
          self, max_body_bytes=self.MAX_POST_BODY_BYTES
      )
      if body_err is not None:
        self._send_json(body_err[0], {"status": "error", "error": body_err[1]})
        return
      if req is None:
        return

      if self.path.startswith("/capabilities"):
        refresh = bool(req.get("refresh", False)) or ("refresh=1" in self.path)
        probe_st = bool(req.get("probe_study_creation", False)) or (
            "probe_studies=1" in self.path
        )
        cached_c = _STATE.get("cached_capabilities")
        cached_ts = float(_STATE.get("cached_capabilities_ts") or 0.0)
        if (
            cached_c
            and not refresh
            and not probe_st
            and (time.time() - cached_ts) < 300.0
        ):
          self._send_json(
              200,
              {
                  "status": "ok",
                  "worker_id": WORKER_ID,
                  "cached": True,
                  "capabilities": cached_c,
              },
          )
          return
        if self._maybe_send_capabilities_busy_fallback(
            probe_st=probe_st, cached_c=cached_c
        ):
          return
        done_evt = threading.Event()
        box = {
            "code": 500,
            "result": {
                "status": "error",
                "error": "capabilities probe timed out",
            },
        }
        cap_q = self._enqueue_sw_com_work(
            "capabilities", {"probe_study_creation": probe_st}, done_evt, box
        )
        if not done_evt.wait(timeout=30.0):
          self._record_sw_wedged_com_wait(cap_q, done_evt)
        self._send_json(int(box.get("code", 200)), box.get("result", {}))
        return

      if self.path.startswith("/list_sessions"):
        try:
          scan_dir_arg = str(req.get("scan_directory") or "")
          listing = _collect_win32_sessions_and_files(
              scan_directory=scan_dir_arg
          )
          self._send_json(200, {"status": "ok", **listing})
        except Exception as list_err:
          self._send_json(
              500,
              {
                  "status": "error",
                  "worker_id": WORKER_ID,
                  "error": str(list_err),
              },
          )
        return

      if self.path.startswith("/detach"):
        req_pid = _safe_int(
            req.get("prev_pid")
            or req.get("detached_pid")
            or req.get("sw_pid")
            or req.get("pid"),
            0,
        )
        rotate_lock = globals().get("_COM_WORKER_ROTATE_LOCK")
        if rotate_lock is not None:
          rotate_lock.acquire()
        try:
          with _STATE_LOCK:
            cur_pid = _safe_int(_STATE.get("sw_pid"), 0)
            prev_preserved = _safe_int(_STATE.get("last_preserved_user_pid"), 0)
            if cur_pid > 0:
              _USER_OWNED_PIDS.add(cur_pid)
              _DETACHED_USER_PIDS.add(cur_pid)
            if prev_preserved > 0:
              _USER_OWNED_PIDS.add(prev_preserved)
              _DETACHED_USER_PIDS.add(prev_preserved)
            if req_pid > 0:
              _USER_OWNED_PIDS.add(req_pid)
              _DETACHED_USER_PIDS.add(req_pid)
            _STATE["sw_app"] = None
            _STATE["sw_pid"] = 0
            _STATE["attached_user_sw_pid"] = 0
            _STATE["exec_attached_sw_pid"] = 0
            _STATE["exec_main_hwnd"] = 0
            _STATE["last_preserved_user_pid"] = 0
            _STATE["sw_hwnd"] = 0
            _STATE["attached_existing_sw"] = False
            _STATE["hosting_user_doc"] = False
            _STATE["hosted_user_doc_paths"] = []
            _STATE["warming_up"] = False
            old_q = _STATE.get("com_queue")
            _STATE["com_gen"] = int(_STATE.get("com_gen", 0)) + 1
            _STATE["com_wedged_event"] = None
            _STATE["com_wedged_since"] = 0.0
            _STATE["com_wedged_pid"] = 0
            owned_snapshot = sorted(_USER_OWNED_PIDS)
            try:
              sys._bound_worker_sw_app = None
              sys._bound_worker_sw_pid = 0
            except Exception:
              pass
          if old_q is not None:
            _start_new_com_worker_thread()
            try:
              old_q.put_nowait(None)
            except queue.Full:
              pass
        finally:
          if rotate_lock is not None:
            rotate_lock.release()
        pid_file = os.path.join(WORK_DIR, "sw_pid.txt")
        if os.path.exists(pid_file):
          try:
            sp = _safe_int(
                open(pid_file, "r", encoding="utf-8").read().strip(), 0
            )
            if sp > 0 and sp in owned_snapshot:
              os.remove(pid_file)
          except Exception:
            pass
        detached_pid = req_pid or cur_pid or prev_preserved
        active_sw_cnt = 0
        if daemon_http_core is not None and hasattr(
            daemon_http_core, "iter_win32_processes"
        ):
          try:
            active_sw_cnt = len(
                list(
                    daemon_http_core.iter_win32_processes(
                        ("sldworks.exe",), query_image_path=False
                    )
                )
            )
          except Exception:
            active_sw_cnt = 0
        detach_payload = {
            "status": "ok",
            "worker_id": WORKER_ID,
            "detached_pid": detached_pid,
            "user_owned_pids": owned_snapshot,
        }
        if active_sw_cnt > 0:
          detach_payload["active_sldworks_count"] = active_sw_cnt
        self._send_json(200, detach_payload)
        return

      if self.path.startswith("/shutdown"):
        preserve_sw_pid = bool(req.get("preserve_sw_pid", False))
        old_pid = int(_STATE.get("sw_pid", 0) or 0)
        pid_file = os.path.join(WORK_DIR, "sw_pid.txt")
        if preserve_sw_pid:
          if old_pid > 0:
            try:
              os.makedirs(WORK_DIR, exist_ok=True)
              with open(pid_file, "w", encoding="utf-8") as _pf:
                _pf.write(str(old_pid))
            except Exception:
              pass
          self._send_json(
              200,
              {
                  "status": "shutdown",
                  "worker_id": WORKER_ID,
                  "killed_pids": [],
                  "preserved_user_pids": [old_pid] if old_pid > 0 else [],
                  "preserved_sw_pid": old_pid,
              },
          )
          threading.Timer(0.15, lambda: os._exit(0)).start()
          return
        kill_set = set()
        if old_pid > 0:
          kill_set.add(old_pid)
        if os.path.exists(pid_file):
          try:
            sp = int(open(pid_file, "r", encoding="utf-8").read().strip())
            if sp > 0:
              kill_set.add(sp)
          except Exception:
            pass
          try:
            os.remove(pid_file)
          except Exception:
            pass
        preserved_pids = []
        for kp in list(kill_set):
          if _is_user_owned_pid(int(kp)) or _pid_has_external_user_doc(int(kp)):
            _record_user_owned_pid(int(kp))
            kill_set.discard(kp)
            preserved_pids.append(int(kp))
            continue
          try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(int(kp))],
                capture_output=True,
                timeout=6,
            )
          except Exception:
            pass
        self._send_json(
            200,
            {
                "status": "shutdown",
                "worker_id": WORKER_ID,
                "killed_pids": sorted(kill_set),
                "preserved_user_pids": sorted(preserved_pids),
            },
        )
        threading.Timer(0.15, lambda: os._exit(0)).start()
        return

      if self.path.startswith("/restart"):
        info = _force_kill_and_recycle_com_worker(wait_warmup_s=95.0)
        self._send_json(
            200
            if (
                info.get("sw_pid", 0) > 0 or info.get("non_destructive_timeout")
            )
            else 500,
            info,
        )
        return

      if self.path.startswith("/read_file"):
        fpath = req.get("path", "")
        if not fpath or not os.path.exists(fpath):
          self._send_json(
              404, {"status": "error", "error": f"File not found: {fpath}"}
          )
          return
        with open(fpath, "rb") as rf:
          raw_bytes = rf.read()
        self._send_json(
            200,
            {
                "status": "ok",
                "path": fpath,
                "size_bytes": len(raw_bytes),
                "magic_hex": raw_bytes[:8].hex(),
                "data_b64": base64.b64encode(raw_bytes).decode("ascii"),
            },
        )
        return

      if self.path.startswith("/write_file"):
        fpath = req.get("path", "")
        data_b64 = req.get("data_b64", "")
        if not fpath:
          self._send_json(400, {"status": "error", "error": "Missing path"})
          return
        os.makedirs(os.path.dirname(os.path.abspath(fpath)), exist_ok=True)
        raw_bytes = base64.b64decode(data_b64)
        with open(fpath, "wb") as wf:
          wf.write(raw_bytes)
        self._send_json(
            200, {"status": "ok", "path": fpath, "size_bytes": len(raw_bytes)}
        )
        return

      if self.path.startswith("/list_dir"):
        dpath = req.get("path", WORK_DIR)
        if not os.path.isdir(dpath):
          self._send_json(
              404, {"status": "error", "error": f"Directory not found: {dpath}"}
          )
          return
        entries = []
        _flow_sub_exts = (
            ".fld",
            ".cpt",
            ".json",
            ".xml",
            ".html",
            ".png",
            ".dat",
        )
        for name in sorted(os.listdir(dpath)):
          full = os.path.join(dpath, name)
          if os.path.isfile(full):
            with open(full, "rb") as fhead:
              head8 = fhead.read(8)
            entries.append({
                "name": name,
                "path": full,
                "size_bytes": os.path.getsize(full),
                "magic_hex": head8.hex(),
            })
          elif os.path.isdir(full) and (
              name.isdigit() or name.lower() == "$rpr_data" or len(name) <= 24
          ):
            try:
              for root_sub, _, files_sub in os.walk(full):
                rel_dir = os.path.relpath(root_sub, dpath)
                if rel_dir.count(os.sep) > 2:
                  continue
                for sfn in sorted(files_sub):
                  sfull = os.path.join(root_sub, sfn)
                  if not os.path.isfile(sfull):
                    continue
                  sz_b = os.path.getsize(sfull)
                  if sz_b <= 40 * 1024 * 1024 and (
                      name.lower() == "$rpr_data"
                      or sfn.lower().endswith(_flow_sub_exts)
                  ):
                    entries.append({
                        "name": f"{rel_dir}\\{sfn}".replace("/", "\\"),
                        "path": sfull,
                        "size_bytes": sz_b,
                        "magic_hex": "",
                    })
            except Exception:
              pass
        self._send_json(200, {"status": "ok", "path": dpath, "files": entries})
        return

      if self.path.startswith("/job_status"):
        job_id = str(req.get("job_id") or "").strip()
        poll_wait_s = min(
            15.0, max(0.0, _safe_float(req.get("poll_wait_s"), 10.0))
        )
        req_ext_timeout_s = _opt_float(req.get("extend_timeout_s"), None)
        with _STATE_LOCK:
          self._prune_sw_jobs_unlocked(time.time())
          job_rec = self._sw_jobs_map().get(job_id) if job_id else None
          if (
              job_rec is not None
              and not job_rec["ready_evt"].is_set()
              and req_ext_timeout_s is not None
              and req_ext_timeout_s > float(job_rec["exec_timeout_s"])
          ):
            new_exec_timeout = min(
                float(MAX_COM_EXEC_TIMEOUT_S), req_ext_timeout_s
            )
            job_rec["exec_timeout_s"] = new_exec_timeout
            if _STATE.get("busy"):
              _STATE["job_timeout_s"] = new_exec_timeout
        if job_rec is None:
          self._send_json(
              200,
              {
                  "status": "error",
                  "error_code": "sw_job_not_found",
                  "worker_id": WORKER_ID,
                  "job_id": job_id,
                  "error": (
                      f"SolidWorks async job {job_id!r} was not found or has"
                      " expired."
                  ),
              },
          )
          return
        ready_evt = job_rec["ready_evt"]
        if not ready_evt.is_set() and poll_wait_s > 0.0:
          ready_evt.wait(timeout=poll_wait_s)
        if ready_evt.is_set():
          with _STATE_LOCK:
            self._sw_jobs_map().pop(job_id, None)
            final_code = int(job_rec.get("final_code", 200) or 200)
            final_res = job_rec.get(
                "final_result", {"status": "error", "error": "empty_result"}
            )
          self._send_json(final_code, final_res)
          return
        with _STATE_LOCK:
          cur_dlgs = list(_STATE.get("blocking_dialogs") or [])
          cur_timeout_s = float(job_rec["exec_timeout_s"])
        cur_pid = self._resolve_live_pid(job_rec.get("req"))
        self._send_json(
            200,
            self._build_sw_in_progress_response(
                job_id=job_id,
                live_pid=cur_pid,
                started_at=float(job_rec["started_at"]),
                exec_timeout_s=cur_timeout_s,
                obs_dialogs=cur_dlgs,
                poll_tool=str(
                    job_rec.get("poll_tool") or "sw_execute_cad_python"
                ),
            ),
        )
        return

      if self.path.startswith("/exec"):
        if (
            bool(req.get("bypass_com_queue", False))
            and bool(req.get("allow_no_sw", False))
            and not bool(req.get("preload_sw_helpers", False))
        ):
          bypass_code, bypass_res = _exec_host_script_without_sw(req)
          self._send_json(bypass_code, bypass_res)
          return
        exec_timeout_s = _resolve_com_exec_timeout_s(
            req.get("timeout_s"), default_s=DEFAULT_COM_EXEC_TIMEOUT_S
        )
        for _pid_key in ("target_sw_pid", "attached_sw_pid"):
          _record_user_owned_pid(req.get(_pid_key))
        _req_preset_g = req.get("preset_globals")
        if isinstance(_req_preset_g, dict):
          _record_user_owned_pid(_req_preset_g.get("_GEMCAD_ATTACHED_PID"))
        req_att_pid = _extract_req_attached_sw_pid(req)
        if req_att_pid <= 0 and (
            bool(req.get("attach_live", False))
            or bool(req.get("protect_user_session", False))
        ):
          cur_state_pid = _STATE.get("sw_pid")
          if not _is_daemon_spawned_pid(cur_state_pid):
            _record_user_owned_pid(cur_state_pid)
        if (
            bool(_STATE.get("warming_up", False))
            and _safe_int(_STATE.get("sw_pid"), 0) <= 0
        ):
          self._send_json(
              200,
              {
                  "status": "session_busy",
                  "ok": True,
                  "busy": True,
                  "busy_reason": "sw_worker_respawning",
                  "wait_for_user": False,
                  "recommended_poll_after_s": 5,
                  "error_code": "sw_worker_respawning",
                  "worker_id": WORKER_ID,
                  "sw_pid": 0,
                  "spawning_pid": _safe_int(_STATE.get("spawning_pid"), 0),
                  "warming_up": True,
                  "wall_time_s": 0.0,
                  "stdout": "",
                  "stderr": "",
                  "error": (
                      f"Worker {WORKER_ID} is currently respawning SOLIDWORKS"
                      " (sw_pid=0); returning fast session_busy instead of"
                      " blocking on watchdog."
                  ),
              },
          )
          return
        acquired = _EXEC_LOCK.acquire(blocking=True, timeout=0.05)
        if not acquired:
          busy_started = _safe_float(_STATE.get("job_started_at"), 0.0)
          busy_elapsed_s = (
              round(max(0.0, time.time() - busy_started), 3)
              if busy_started > 0.0
              else 0.0
          )
          live_pid = self._resolve_live_pid(req)
          obs_dialogs = _get_observed_blocking_dialogs(req)
          busy_err = (
              f"Worker {WORKER_ID} is busy executing an in-flight SOLIDWORKS"
              f" job ({busy_elapsed_s}s elapsed); failing fast instead of"
              " blocking until HTTP timeout."
          )
          if obs_dialogs:
            dlg_titles = ", ".join(
                repr(d.get("title") or "(untitled)") for d in obs_dialogs[:3]
            )
            busy_err += (
                f" Blocking SOLIDWORKS modal dialog(s) detected: {dlg_titles}."
            )
          busy_resp = {
              "status": "session_busy",
              "ok": True,
              "busy": True,
              "busy_reason": (
                  "modal_dialog_open" if obs_dialogs else "sw_worker_busy"
              ),
              "wait_for_user": bool(obs_dialogs),
              "recommended_poll_after_s": None if obs_dialogs else 5,
              "error_code": "sw_worker_busy",
              "worker_id": WORKER_ID,
              "sw_pid": live_pid,
              "job_elapsed_s": busy_elapsed_s,
              "wall_time_s": 0.0,
              "stdout": "",
              "stderr": "",
              "blocking_dialogs": obs_dialogs,
              "error": busy_err,
          }
          if obs_dialogs:
            busy_resp["stop_retrying_ask_user"] = True
            busy_resp["remediation"] = (
                "Stop issuing SOLIDWORKS COM retries while a blocking modal"
                " dialog is open; ask the engineer to dismiss the SOLIDWORKS"
                " dialog before continuing."
            )
          self._send_json(200, busy_resp)
          return
        handed_off_async = False
        try:
          if (
              bool(_STATE.get("warming_up", False))
              and _safe_int(_STATE.get("sw_pid"), 0) <= 0
          ):
            self._send_json(
                200,
                {
                    "status": "session_busy",
                    "ok": True,
                    "busy": True,
                    "busy_reason": "sw_worker_respawning",
                    "wait_for_user": False,
                    "recommended_poll_after_s": 5,
                    "error_code": "sw_worker_respawning",
                    "worker_id": WORKER_ID,
                    "sw_pid": 0,
                    "spawning_pid": _safe_int(_STATE.get("spawning_pid"), 0),
                    "warming_up": True,
                    "wall_time_s": 0.0,
                    "stdout": "",
                    "stderr": "",
                    "error": (
                        f"Worker {WORKER_ID} is currently respawning SOLIDWORKS"
                        " (sw_pid=0); returning fast session_busy instead of"
                        " blocking on watchdog."
                    ),
                },
            )
            return
          wedged_busy = self._check_sw_wedged_com_busy_response(req)
          if wedged_busy is not None:
            self._send_json(200, wedged_busy)
            return
          if req_att_pid > 0:
            req_main_h = _find_hwnd_for_pid(req_att_pid)
          else:
            if (
                req.get("bind_existing_if_open") is not None
                and not req.get("bind_existing_if_open")
                and not bool(req.get("protect_user_session", False))
            ):
              with _STATE_LOCK:
                if (
                    _STATE.get("sw_app") is None
                    or _safe_int(_STATE.get("sw_pid"), 0) <= 0
                ):
                  _STATE["attached_existing_sw"] = False
                  _STATE["attached_user_sw_pid"] = 0
            req_main_h = _safe_int(_STATE.get("sw_hwnd"), 0)
          mon_pids = _resolve_monitored_sw_pids(req)
          main_h = req_main_h
          baseline_dialogs = _snapshot_sw_modal_dialogs(
              mon_pids, main_hwnd=main_h
          )
          baseline_hwnds = set(baseline_dialogs.keys())
          is_live_protected_req = (
              bool(req.get("protect_user_session", False))
              or req_att_pid > 0
              or bool(_STATE.get("hosting_user_doc", False))
              or bool(_STATE.get("attached_existing_sw", False))
          )
          if "modal_stall_timeout_s" in req:
            modal_stall_timeout_s = _opt_float(
                req.get("modal_stall_timeout_s"), None
            )
          elif os.environ.get("SW_MODAL_STALL_TIMEOUT_S"):
            modal_stall_timeout_s = _opt_float(
                os.environ.get("SW_MODAL_STALL_TIMEOUT_S"), None
            )
          else:
            modal_stall_timeout_s = DEFAULT_SW_MODAL_STALL_TIMEOUT_S
          if modal_stall_timeout_s is not None and modal_stall_timeout_s <= 0.0:
            modal_stall_timeout_s = None
          if "pre_existing_modal_stall_s" in req:
            preexisting_modal_timeout_s = _opt_float(
                req.get("pre_existing_modal_stall_s"), None
            )
          elif os.environ.get("SW_PREEXISTING_MODAL_STALL_TIMEOUT_S"):
            preexisting_modal_timeout_s = _opt_float(
                os.environ.get("SW_PREEXISTING_MODAL_STALL_TIMEOUT_S"), None
            )
          elif modal_stall_timeout_s is not None:
            preexisting_modal_timeout_s = min(
                DEFAULT_SW_PREEXISTING_MODAL_STALL_TIMEOUT_S,
                exec_timeout_s,
            )
          else:
            preexisting_modal_timeout_s = None
          if (
              preexisting_modal_timeout_s is not None
              and preexisting_modal_timeout_s <= 0.0
          ):
            preexisting_modal_timeout_s = None
          exec_started_t = time.time()
          exec_started_work_t = self._unbiased_working_clock_s()
          sync_wait_s = _opt_float(req.get("sync_wait_s"), None)
          use_async_handoff = (
              sync_wait_s is not None
              and sync_wait_s > 0.0
              and sync_wait_s < exec_timeout_s
          )
          first_wait_s = sync_wait_s if use_async_handoff else exec_timeout_s
          reset_liveness = globals().get("_reset_sw_liveness_tracker")
          if callable(reset_liveness):
            reset_liveness()
          with _STATE_LOCK:
            _STATE["job_timeout_s"] = exec_timeout_s
            _STATE["busy"] = True
            _STATE["job_started_at"] = exec_started_t
            _STATE["protect_user_session"] = is_live_protected_req
            _STATE["exec_attached_sw_pid"] = req_att_pid
            _STATE["exec_main_hwnd"] = main_h
            _STATE["exec_monitored_pids"] = sorted(mon_pids)
            _STATE["exec_baseline_dialog_hwnds"] = baseline_hwnds
            _STATE["blocking_dialogs"] = []
            _STATE["active_job_liveness"] = {}
          try:
            done_evt = threading.Event()
            box: dict = {}
            q = self._enqueue_sw_com_work("exec", req, done_evt, box)
            modal_first_seen: dict = {}
            if not use_async_handoff and modal_stall_timeout_s is None:
              if exec_timeout_s is None or getattr(os, "name", "") != "nt":
                finished = done_evt.wait(timeout=exec_timeout_s)
                modal_stalled_dialogs = []
                preexisting_modal_stalled = False
              else:
                finished, modal_stalled_dialogs, preexisting_modal_stalled = (
                    self._wait_sw_exec_window(
                        req=req,
                        done_evt=done_evt,
                        exec_started_t=exec_started_t,
                        window_deadline=exec_started_t + exec_timeout_s,
                        is_live_protected_req=is_live_protected_req,
                        modal_stall_timeout_s=None,
                        preexisting_modal_timeout_s=None,
                        baseline_hwnds=baseline_hwnds,
                        modal_first_seen=modal_first_seen,
                        exec_started_work_t=exec_started_work_t,
                    )
                )
            else:
              finished, modal_stalled_dialogs, preexisting_modal_stalled = (
                  self._wait_sw_exec_window(
                      req=req,
                      done_evt=done_evt,
                      exec_started_t=exec_started_t,
                      window_deadline=exec_started_t + first_wait_s,
                      is_live_protected_req=is_live_protected_req,
                      modal_stall_timeout_s=modal_stall_timeout_s,
                      preexisting_modal_timeout_s=preexisting_modal_timeout_s,
                      baseline_hwnds=baseline_hwnds,
                      modal_first_seen=modal_first_seen,
                      exec_started_work_t=exec_started_work_t,
                  )
              )
            if modal_stalled_dialogs:
              stall_resp = self._build_sw_modal_stall_response(
                  modal_stalled_dialogs=modal_stalled_dialogs,
                  preexisting_modal_stalled=preexisting_modal_stalled,
                  modal_stall_timeout_s=modal_stall_timeout_s,
                  preexisting_modal_timeout_s=preexisting_modal_timeout_s,
                  started_at=exec_started_t,
                  req=req,
              )
              self._record_sw_wedged_com_wait(q, done_evt, req=req)
              self._send_json(200, stall_resp)
              return
            if not finished and use_async_handoff:
              live_pid = self._resolve_live_pid(req)
              obs_dialogs = _get_observed_blocking_dialogs(req)
              poll_tool = str(
                  req.get("poll_tool") or "sw_execute_cad_python"
              ).strip()
              job_id = (
                  f"sw-{int(exec_started_t)}"
                  f"-{_safe_int(_STATE.get('jobs_completed'), 0) + 1}"
                  f"-{os.urandom(3).hex()}"
              )
              job_rec = {
                  "job_id": job_id,
                  "req": req,
                  "poll_tool": poll_tool,
                  "started_at": exec_started_t,
                  "exec_timeout_s": exec_timeout_s,
                  "ready_evt": threading.Event(),
                  "final_code": 200,
                  "final_result": {},
                  "done_at": None,
              }
              with _STATE_LOCK:
                self._prune_sw_jobs_unlocked(time.time())
                self._sw_jobs_map()[job_id] = job_rec
              watcher = threading.Thread(
                  target=self._watch_sw_async_job,
                  kwargs={
                      "job_rec": job_rec,
                      "req": req,
                      "com_queue": q,
                      "done_evt": done_evt,
                      "box": box,
                      "exec_started_t": exec_started_t,
                      "exec_timeout_s": exec_timeout_s,
                      "is_live_protected_req": is_live_protected_req,
                      "modal_stall_timeout_s": modal_stall_timeout_s,
                      "preexisting_modal_timeout_s": (
                          preexisting_modal_timeout_s
                      ),
                      "baseline_hwnds": baseline_hwnds,
                      "modal_first_seen": modal_first_seen,
                      "exec_started_work_t": exec_started_work_t,
                  },
                  name=f"sw-async-{job_id}",
                  daemon=True,
              )
              watcher.start()
              handed_off_async = True
              self._send_json(
                  200,
                  self._build_sw_in_progress_response(
                      job_id=job_id,
                      live_pid=live_pid,
                      started_at=exec_started_t,
                      exec_timeout_s=exec_timeout_s,
                      obs_dialogs=obs_dialogs,
                      poll_tool=poll_tool,
                  ),
              )
              return
            if not finished:
              timeout_resp = self._finalize_sw_exec_timeout_response(
                  req, exec_timeout_s
              )
              self._record_sw_wedged_com_wait(q, done_evt, req=req)
              self._send_json(200, timeout_resp)
              return
            self._send_json(
                int(box.get("code", 200) or 200),
                box.get("result", {"status": "error", "error": "empty_box"}),
            )
          finally:
            if not handed_off_async:
              self._clear_sw_exec_state()
        finally:
          if not handed_off_async:
            _EXEC_LOCK.release()
        return

      self._send_json(404, {"error": "unknown_endpoint"})
    except (
        BrokenPipeError,
        ConnectionAbortedError,
        ConnectionResetError,
        OSError,
    ):
      pass
    except Exception as e:
      self._send_json(
          500,
          {
              "status": "error",
              "error": str(e),
              "traceback": traceback.format_exc(),
          },
      )


def _exec_host_script_without_sw(req: dict) -> tuple[int, dict]:
  """Runs a non-COM host probe script on the handler thread without COM lock."""
  t0 = time.time()
  code = str(req.get("python_code") or "")
  com_inited = False
  try:
    if "pythoncom" in globals() and hasattr(pythoncom, "CoInitialize"):
      pythoncom.CoInitialize()
      com_inited = True
  except Exception:  # pylint: disable=broad-exception-caught
    com_inited = False
  ns: dict[str, Any] = {}
  try:
    ns.update({
        "__name__": "__main__",
        "sw_app": None,
        "swApp": None,
        "WORKER_ID": WORKER_ID,
        "WORK_DIR": WORK_DIR,
        "SW_PID": _safe_int(_STATE.get("sw_pid"), 0),
        "SW_HWND": _safe_int(_STATE.get("sw_hwnd"), 0),
        "_safe_float": _safe_float,
        "_opt_float": _opt_float,
        "_safe_int": _safe_int,
    })
    if isinstance(req.get("preset_globals"), dict):
      ns.update(req["preset_globals"])
    try:
      ns["sw_client_capabilities"] = _load_sw_client_capabilities()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    exec(code, ns)  # pylint: disable=exec-used
    return (
        200,
        {
            "status": "ok",
            "worker_id": WORKER_ID,
            "sw_pid": _safe_int(_STATE.get("sw_pid"), 0),
            "wall_time_s": round(time.time() - t0, 3),
            "stdout": "",
            "stderr": "",
            "result": ns.get("result"),
            "bypassed_com_queue": True,
        },
    )
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return (
        200,
        {
            "status": "error",
            "worker_id": WORKER_ID,
            "sw_pid": _safe_int(_STATE.get("sw_pid"), 0),
            "wall_time_s": round(time.time() - t0, 3),
            "stdout": "",
            "stderr": "",
            "error": str(exc),
            "traceback": traceback.format_exc(),
            "bypassed_com_queue": True,
        },
    )
  finally:
    ns.clear()
    if com_inited:
      try:
        pythoncom.CoUninitialize()
      except Exception:  # pylint: disable=broad-exception-caught
        pass


def main():
  daemon_http_core.scrub_process_daemon_token_env()
  log_path = os.path.join(WORK_DIR, "daemon.log")
  try:
    log_f = open(log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = log_f
    sys.stderr = log_f
  except Exception:
    pass
  try:
    kernel32.SetThreadExecutionState(0x80000003)
  except Exception:
    pass
  try:
    # Ignore console close/ctrl-c signals (0xC000013A) so interactive desktop window closures never terminate the daemon
    _CTRL_HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def _ignore_ctrl(ctrl_type):
      return True

    _PINNED_CTRL_HANDLER = _CTRL_HANDLER(_ignore_ctrl)
    globals()["_PINNED_CTRL_HANDLER"] = _PINNED_CTRL_HANDLER
    kernel32.SetConsoleCtrlHandler(_PINNED_CTRL_HANDLER, True)
  except Exception:
    pass
  t = threading.Thread(target=_modal_dialog_killer_loop, daemon=True)
  t.start()
  q = _start_new_com_worker_thread()
  if not BRIDGE_ONLY:
    q.put(("warmup", {"force_new": False}, threading.Event(), {}))
  srv = _PoolHTTPServer(("127.0.0.1", LISTEN_PORT), PoolRequestHandler)
  print(
      f"[sw_pool_daemon {DAEMON_VERSION}] Worker"
      f" {WORKER_ID} ThreadingHTTPServer bound on 127.0.0.1:{LISTEN_PORT}"
      f" (bridge_only={BRIDGE_ONLY})...",
      flush=True,
  )
  srv.serve_forever()


if __name__ == "__main__":
  main()
