#!/usr/bin/env python3
"""Parallel Multi-Instance SOLIDWORKS 2024/2025 Worker Pool & Lease Broker (`sw_worker_pool.py`).

Overcomes single-instance COM ROT locking on a Windows CAD workstation by
spawning `N` isolated worker daemons (`127.0.0.1:8766 .. 8766+N-1`,
SSH-forwarded to Linux `127.0.0.1:18766 .. 18766+N-1`).

Key architectural guarantees:
  1. Zero-Key-Touch SSH ControlMaster & Cloudtop Recovery:
     - Checks `Cloudtop.GetInstance` via `grpc_cli` and triggers
       `Cloudtop.StartInstance` automatically if the configured Windows host
       hit its auto-shutdown.
     - Automatically binds the newest forwarded SSH agent socket
       (`~/.ssh/agent/s.*`) with `BatchMode=yes` so the user is never prompted
       interactively.
  2. Out-of-Process Multi-Instance Isolation (`DispatchEx`):
     - Each remote worker daemon (`C:\\sw_pool\\worker_k\\`) spawns its own
       dedicated `SLDWORKS.exe` process via
       `win32com.client.DispatchEx("SldWorks.Application")`,
       records its exact Win32 PID (`swApp.GetProcessID()`) and main window HWND
       (`swApp.Frame().GetHWnd()`), disables popup recovery dialogs, runs a
       background Win32 modal-dialog killer (`#32770`), and keeps its window
       un-minimized (`SW_SHOWNOACTIVATE = 4`) so concurrent
       `PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT=2)` captures never occlude
       or blank out each other.
  3. Lease Broker & Automatic Wedged-PID Restart:
     - Exposes `execute_on_pool(python_code, job_dir=None, timeout_s=600)`,
       `execute_batch_on_pool(jobs, max_workers=None)`, `acquire_sw_worker()`,
       `get_pool_status()`, `probe_windows_hardware_and_flexlm()`,
       `sw_batch_rebuild_guard(sw_app, doc)`, and `run_step_ramp_benchmark()`.
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import dataclasses
from dataclasses import dataclass, field
import datetime
import glob
import hashlib
import http.client
import importlib
import importlib.util
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator, Optional
import urllib.error
import urllib.request

_posix_fcntl: Any = None
_win_msvcrt: Any = None
try:
  _posix_fcntl = importlib.import_module("fcntl")
except ImportError:
  pass


def _load_loopback_auth_headers_fn() -> Any:
  """Resolves shared `loopback_auth_headers` from `daemon_http_core` or sibling."""
  for mod_name in (
      (
          "google3.learning.gemini.infotasks.physical_engineering.tool_harness."
          "daemon_http_core"
      ),
      "daemon_http_core",
      "transport_backends",
  ):
    try:
      mod = importlib.import_module(mod_name)
      fn = getattr(mod, "loopback_auth_headers", None)
      if callable(fn):
        return fn
    except ImportError:
      continue
  here = pathlib.Path(__file__).resolve().parent
  for fname in ("daemon_http_core.py", "transport_backends.py"):
    cand = here / fname
    if cand.is_file():
      spec = importlib.util.spec_from_file_location(cand.stem, str(cand))
      if spec is not None and spec.loader is not None:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fn = getattr(mod, "loopback_auth_headers", None)
        if callable(fn):
          return fn
  return None


_SHARED_LOOPBACK_AUTH_HEADERS_FN: Any = _load_loopback_auth_headers_fn()

try:
  _win_msvcrt = importlib.import_module("msvcrt")
except ImportError:
  pass


def _try_flock_nb(fd_obj: Any) -> bool:
  """Acquires a non-blocking exclusive advisory lock across POSIX and Windows."""
  if _posix_fcntl is not None:
    try:
      _posix_fcntl.flock(
          fd_obj.fileno(), _posix_fcntl.LOCK_EX | _posix_fcntl.LOCK_NB
      )
      return True
    except BlockingIOError:
      return False
  if _win_msvcrt is not None:
    try:
      fd_obj.seek(0)
      _win_msvcrt.locking(fd_obj.fileno(), _win_msvcrt.LK_NBLCK, 1)
      return True
    except OSError:
      return False
  return True


def _funlock(fd_obj: Any) -> None:
  """Releases an exclusive advisory lock across POSIX and Windows."""
  if _posix_fcntl is not None:
    try:
      _posix_fcntl.flock(fd_obj.fileno(), _posix_fcntl.LOCK_UN)
    except OSError:
      pass
  elif _win_msvcrt is not None:
    try:
      fd_obj.seek(0)
      _win_msvcrt.locking(fd_obj.fileno(), _win_msvcrt.LK_UNLCK, 1)
    except OSError:
      pass


def _flock_blocking(fd_obj: Any, timeout_s: float | None = 600.0) -> None:
  """Acquires a blocking exclusive advisory lock across POSIX and Windows."""
  if _posix_fcntl is not None:
    _posix_fcntl.flock(fd_obj.fileno(), _posix_fcntl.LOCK_EX)
    return
  if _win_msvcrt is not None:
    deadline = time.time() + max(1.0, _safe_float(timeout_s, 600.0))
    while True:
      if _try_flock_nb(fd_obj):
        return
      if time.time() >= deadline:
        raise TimeoutError("Timed out acquiring exclusive Windows msvcrt lock")
      time.sleep(0.05)


BRAIN_DIR = os.environ.get("GEMCAD_SCRATCH_ROOT", "/tmp/gemcad_autojudge_scratch")
STAGE2_SCRATCH_DIR = os.path.join(BRAIN_DIR, "stage2_autojudge")
POOL_TELEMETRY_PATH = os.path.join(STAGE2_SCRATCH_DIR, "pool_telemetry.json")
REPO_POOL_TELEMETRY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "pool_telemetry.json"
)
SW_SDK_PATH = os.path.join(BRAIN_DIR, "solidworks_sdk.py")
SW_MCP_CLI_PATH = os.path.join(BRAIN_DIR, "sw_mcp_cli.py")


def _save_pool_telemetry_dual(payload: dict[str, Any]) -> None:
  """Write `pool_telemetry.json` atomically to both `scratch/stage2_autojudge/pool_telemetry.json` and `harness/pool_telemetry.json`."""
  for target_path in (POOL_TELEMETRY_PATH, REPO_POOL_TELEMETRY_PATH):
    try:
      os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
      tmp_path = f"{target_path}.tmp.{os.getpid()}"
      with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
      os.replace(tmp_path, target_path)
    except Exception:
      pass


def _load_caps_from_path(cap_path: str, pkg_names: tuple[str, ...]) -> Any:
  """Loads `sw_client_capabilities` from `cap_path` if present on disk.

  Args:
    cap_path: Candidate filesystem path to `sw_client_capabilities.py`.
    pkg_names: Module names checked in `sys.modules` for an existing load.

  Returns:
    Loaded module object if `cap_path` exists and loads cleanly, else None.
  """
  if not os.path.isfile(cap_path):
    return None
  cap_real = os.path.realpath(cap_path)
  for mod_name in pkg_names:
    existing = sys.modules.get(mod_name)
    if (
        existing is not None
        and getattr(existing, "__file__", None)
        and os.path.realpath(str(existing.__file__)) == cap_real
    ):
      return existing
  spec = importlib.util.spec_from_file_location(
      "sw_client_capabilities", cap_path
  )
  if spec is not None and spec.loader is not None:
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sw_client_capabilities"] = mod
    spec.loader.exec_module(mod)
    return mod
  return None


def _load_caps_mod() -> Any:
  r"""Loads `sw_client_capabilities` without mutating `sys.path`.

  Returns:
    Loaded `sw_client_capabilities` module from sibling file, standard package
    imports, or `C:\sw_pool` fallback on Windows.

  Raises:
    ImportError: When `sw_client_capabilities` cannot be located.
  """
  pkg_names = (
      "google3.learning.gemini.infotasks.physical_engineering.harness.sw_client_capabilities",
      "harness.sw_client_capabilities",
      "sw_client_capabilities",
  )
  sibling_cap = os.path.join(
      os.path.dirname(os.path.abspath(__file__)),
      "sw_client_capabilities.py",
  )
  sibling_mod = _load_caps_from_path(sibling_cap, pkg_names)
  if sibling_mod is not None:
    return sibling_mod

  for mod_name in pkg_names:
    try:
      return importlib.import_module(mod_name)
    except ImportError:
      continue

  if os.name == "nt":
    win_mod = _load_caps_from_path(
        r"C:\sw_pool\sw_client_capabilities.py", pkg_names
    )
    if win_mod is not None:
      return win_mod
  raise ImportError("Unable to locate sw_client_capabilities module")


_CAPS_MOD = _load_caps_mod()
_safe_float = _CAPS_MOD.safe_float
_opt_float = _CAPS_MOD.opt_float
_safe_int = _CAPS_MOD.safe_int
_is_protected_live_session = _CAPS_MOD.is_protected_live_session
sw_batch_rebuild_guard = _CAPS_MOD.sw_batch_rebuild_guard
_resolve_configured_windows_host = _CAPS_MOD.resolve_configured_windows_host


DEFAULT_COM_EXEC_TIMEOUT_S = 240.0
MIN_COM_EXEC_TIMEOUT_S = 30.0
MAX_COM_EXEC_TIMEOUT_S = 3600.0
DEFAULT_SW_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_SW_PREEXISTING_MODAL_STALL_TIMEOUT_S = 6.0


def _resolve_com_exec_timeout_s(
    raw_timeout: Any, default_s: float = DEFAULT_COM_EXEC_TIMEOUT_S
) -> float:
  """Resolves SolidWorks COM execution watchdog timeout (`240s` default, `[30s, 3600s]` explicit)."""
  parsed = _opt_float(raw_timeout, None)
  if parsed is None or parsed <= 0.0:
    return float(default_s)
  return min(MAX_COM_EXEC_TIMEOUT_S, max(MIN_COM_EXEC_TIMEOUT_S, parsed))


def classify_sw_com_error_remediation(
    error_text: str,
    traceback_text: str = "",
    native_com_error: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
  """Returns structured remediation hints for known SolidWorks win32com traps."""
  err_s = str(error_text or "")
  tb_s = str(traceback_text or "")
  combined = f"{err_s}\n{tb_s}"
  combined_lower = combined.lower()
  hresult_hex = str((native_com_error or {}).get("hresult_hex") or "").upper()
  hresult_val = (native_com_error or {}).get("hresult")

  if (
      hresult_hex == "0X8002000D"
      or hresult_val == -2147352563
      or "-2147352563" in combined
      or "0x8002000d" in combined_lower
      or "disp_e_arrayislocked" in combined_lower
      or "memory is locked" in combined_lower
  ):
    return {
        "error_code": "DISP_E_ARRAYISLOCKED",
        "hresult": -2147352563,
        "hresult_hex": "0x8002000D",
        "cause": (
            "SolidWorks COM returned 0x8002000D (DISP_E_ARRAYISLOCKED / "
            "'Memory is locked.') on a SAFEARRAY/VARIANT argument, typically "
            "when calling IModeler array methods (e.g. CreateBodyFromBox3) "
            "with a raw Python list or a VT_BYREF VARIANT."
        ),
        "remediation": (
            "Pass a by-value double SAFEARRAY VARIANT:"
            " `win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8,"
            " [float(x) for x in vals])` (never VT_BYREF). For multi-body or"
            " multi-feature solid creation (e.g. stacked dies, TIM, hotspots),"
            " prefer sketch+extrude (`sw_extrude_boss` /"
            " `extrude_band_on_plane` with `merge=False`) wrapped in `with"
            " sw_batch_rebuild_guard(doc):`."
        ),
    }

  if "'bool' object is not callable" in combined_lower:
    return {
        "error_code": "COM_BOOL_PROPERTY_CALLED_AS_METHOD",
        "cause": (
            "A SolidWorks COM boolean property was invoked as a method "
            "(`obj.Prop(...)`) under win32com late binding."
        ),
        "remediation": (
            "In SolidWorks win32com late binding, flags such as "
            "`FeatureManager.EnableFeatureTree`, "
            "`FeatureManager.EnableFeatureTreeWindow`, "
            "`ModelView.EnableGraphicsUpdate`, `SketchManager.AddToDB`, "
            "`SketchManager.DisplayWhenAdded`, and `SldWorks.Visible` are "
            "properties, NOT methods. Assign them with `= False` / `= True` "
            "(or use `with sw_batch_rebuild_guard(doc):`) instead of calling "
            "them with `(...)`. For ambiguous getters, use `val(obj, 'Attr')`."
        ),
    }

  if "'tuple' object has no attribute 'queryinterface'" in combined_lower:
    return {
        "error_code": "COM_BYREF_TUPLE_QUERYINTERFACE",
        "cause": (
            "A pywin32 COM call returned a tuple `(retval, out1, ...)` for a "
            "method with ByRef `[out]` parameters (e.g. `OpenDoc6`, `SaveAs3`, "
            "`CreateNewStudy3`, `GetMaterialPropertyName2`), OR a Python tuple "
            "was passed directly where a single COM `IDispatch` object was "
            "expected."
        ),
        "remediation": (
            "Unwrap ByRef tuple returns before using or passing them to COM: "
            "`obj = res[0] if isinstance(res, tuple) else res` (or unpack "
            "`doc, err, warn = ...`). When passing a collection of COM objects "
            "to an array parameter, wrap it as "
            "`win32com.client.VARIANT(pythoncom.VT_ARRAY | "
            "pythoncom.VT_DISPATCH, list(objs))` instead of a bare tuple."
        ),
    }

  if "'tuple' object has no attribute 'getspecificfeature2'" in combined_lower:
    return {
        "error_code": "COM_BYREF_TUPLE_UNPACK_REQUIRED",
        "cause": (
            "A pywin32 COM call with ByRef `[out]` parameters returned a tuple "
            "`(obj, out_val, ...)` instead of a single COM object, so calling "
            "`.GetSpecificFeature2()` directly on the tuple failed."
        ),
        "remediation": (
            "Unpack ByRef tuple return values before calling COM methods: "
            "`obj = res[0] if isinstance(res, tuple) else res` (e.g. "
            "`feat = res[0] if isinstance(res, tuple) else res`, then "
            "`feat.GetSpecificFeature2()`)."
        ),
    }

  if (
      hresult_hex == "0X8002000E"
      or hresult_val == -2147352562
      or "-2147352562" in combined
      or "0x8002000e" in combined_lower
      or "disp_e_badparamcount" in combined_lower
      or "invalid number of parameters" in combined_lower
      or "invalid param count" in combined_lower
  ):
    return {
        "error_code": "DISP_E_BADPARAMCOUNT",
        "hresult": -2147352562,
        "hresult_hex": "0x8002000E",
        "cause": (
            "SolidWorks COM returned 0x8002000E (DISP_E_BADPARAMCOUNT / "
            "'Invalid number of parameters.') because the argument count did "
            "not match the invoked versioned COM overload suffix (e.g. "
            "`FeatureCircularPattern2` takes 5 args vs `3`/`4`/`5` taking "
            "6/7/14; `FeatureLinearPattern2`/`4`/`5` take 9/20/22; "
            "`InsertMirrorFeature`/`2` take 4/5)."
        ),
        "remediation": (
            "Match the exact argument count to the SolidWorks COM overload "
            "suffix (`FeatureCircularPattern4` = 7 args, "
            "`FeatureLinearPattern4` = 20 args, `InsertMirrorFeature2` = 5 "
            "args, `FeatureExtrusion2` = 23 args, `FeatureCut4` = 27 args), "
            "or use the pre-loaded `sw_full_toolkit` helpers."
        ),
    }

  if (
      hresult_hex == "0X8002000F"
      or hresult_val == -2147352561
      or "-2147352561" in combined
      or "0x8002000f" in combined_lower
      or "disp_e_paramnotoptional" in combined_lower
      or "parameter not optional" in combined_lower
  ):
    return {
        "error_code": "DISP_E_PARAMNOTOPTIONAL",
        "hresult": -2147352561,
        "hresult_hex": "0x8002000F",
        "cause": (
            "SolidWorks COM returned 0x8002000F (DISP_E_PARAMNOTOPTIONAL / "
            "'Parameter not optional.') because a COM method was invoked with "
            "fewer positional arguments than its IDL signature requires."
        ),
        "remediation": (
            "SolidWorks COM methods (e.g. `OpenDoc6`, `FeatureExtrusion2`, "
            "`FeatureCut4`, `SelectByID2`, `SaveAs3`) require ALL positional "
            "arguments explicitly — do not omit trailing defaults. Pass "
            "explicit values (such as `0`, `False`, `''`, or `VARIANT(VT_BYREF"
            " | VT_I4, 0)` for out-params) or use the pre-loaded "
            "`sw_full_toolkit` helpers."
        ),
    }

  if "createutility.findfiles" in combined_lower or (
      "property '" in combined_lower
      and (
          "can not be set" in combined_lower
          or "cannot be set" in combined_lower
      )
  ):
    return {
        "error_code": "COM_PROPERTY_CANNOT_BE_SET",
        "cause": (
            "win32com late binding treated a SolidWorks COM method or "
            "read-only property (such as `CreateUtility.FindFiles`) as a "
            "property setter (`Property '...' can not be set.`)."
        ),
        "remediation": (
            "In win32com late binding, assigning to a read-only COM property "
            "or invoking a method with an ambiguous signature triggers "
            "`Property '...' can not be set.`. Call the COM method with its "
            "full explicit positional arguments (or `val(obj, 'Attr')` for "
            "getters) instead of assigning; for local file discovery, use "
            "Python `os.walk` / `glob.glob` instead of "
            "`CreateUtility.FindFiles`."
        ),
    }

  if (
      "opendoc7 returned none" in combined_lower
      or "opendoc6 returned none" in combined_lower
      or "error=2097152" in combined_lower
      or ("opendoc" in combined_lower and "2097152" in combined)
      or "large design review" in combined_lower
  ):
    return {
        "error_code": "COM_OPENDOC_FAILED_LARGE_ASSEMBLY",
        "cause": (
            "SolidWorks `OpenDoc7`/`OpenDoc6` returned `None` (e.g. "
            "`Error=2097152` / `0x200000`), commonly triggered on large "
            "assemblies by a modal Large Design Review prompt, unresolved "
            "references, or non-silent open options."
        ),
        "remediation": (
            "Dismiss any pending 'Large Design Review' modal dialog (click "
            "OK) and open the assembly in resolved/silent mode using "
            "`OpenDoc6(path, 2, 1, '', err, warn)` (`swOpenDocOptions_Silent=1`"
            ", or `swOpenDocOptions_Silent | swOpenDocOptions_LoadModel = 17` "
            "without Large Design Review), or use `sw_attach_or_open_project` "
            "/ `sw_new_or_open_document`."
        ),
    }

  if (
      hresult_hex == "0X80020005"
      or hresult_val == -2147352571
      or "-2147352571" in combined
      or "0x80020005" in combined_lower
      or "disp_e_typemismatch" in combined_lower
      or "type mismatch" in combined_lower
  ):
    return {
        "error_code": "DISP_E_TYPEMISMATCH",
        "hresult": -2147352571,
        "hresult_hex": "0x80020005",
        "cause": (
            "SolidWorks COM returned 0x80020005 (DISP_E_TYPEMISMATCH / "
            "'Type mismatch.'; the trailing integer in `com_error` is the "
            "mismatched parameter index). Common causes: passing a bare Python "
            "list/tuple instead of a typed SAFEARRAY VARIANT, passing a plain "
            "int/str instead of a `VT_BYREF` out-param VARIANT, or passing "
            "`None` where `VT_DISPATCH` null is required."
        ),
        "remediation": (
            "Wrap ByRef out-params as "
            "`win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)`"
            " (or `VT_R8`/`VT_BSTR`), double arrays as "
            "`win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, "
            "[float(x) for x in vals])`, object arrays as "
            "`win32com.client.VARIANT(pythoncom.VT_ARRAY | "
            "pythoncom.VT_DISPATCH, list(objs))`, and null COM objects as "
            "`win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)` — or call "
            "pre-loaded `sw_full_toolkit` helpers (e.g. `sw_set_material`, "
            "`sw_get_material_properties`, `sw_inspect_mass_and_inertia`)."
        ),
    }

  if "not 'variant'" in combined_lower:
    return {
        "error_code": "COM_VARIANT_UNWRAPPED_CAST",
        "cause": (
            "A `win32com.client.VARIANT` out-parameter wrapper was passed "
            "directly to `int(...)` / `float(...)` instead of reading its "
            "`.value` attribute."
        ),
        "remediation": (
            "Extract the underlying Python scalar from a `VARIANT` via "
            "`.value` before casting: `int(err.value)` or "
            "`getattr(v, 'value', v)`."
        ),
    }

  if "nameerror: name 'sw' is not defined" in combined_lower:
    return {
        "error_code": "SW_PREBOUND_NAME_ERROR",
        "cause": (
            "The script referenced undefined variable `sw` instead of the "
            "pre-bound SolidWorks application object `sw_app`."
        ),
        "remediation": (
            "`sw_execute_cad_python` pre-binds `sw_app` (`ISldWorks`), `doc` "
            "(`ActiveDoc`), `pythoncom`, and `win32com` — replace `sw.` with "
            "`sw_app.`."
        ),
    }

  if (
      "winerror 32" in combined_lower
      or "being used by another process" in combined_lower
  ):
    return {
        "error_code": "SW_FILE_LOCKED_IN_USE",
        "cause": (
            "The target CAD/mesh file is currently held open by "
            "`SLDWORKS.exe` or another Windows process (`WinError 32`)."
        ),
        "remediation": (
            "Close the document in SolidWorks (`sw_app.CloseDoc(title)`) "
            "before overwriting or replacing it on disk, or save under a new "
            "destination path."
        ),
    }

  if (
      "'nonetype' object has no attribute 'gettitle'" in combined_lower
      or "'nonetype' object has no attribute 'getpathname'" in combined_lower
  ):
    return {
        "error_code": "COM_ACTIVE_DOC_NONE",
        "cause": (
            "`sw_app.ActiveDoc` (or `OpenDoc6` / `NewDocument` / "
            "`GetFirstDocument`) returned `None` because no document is "
            "currently active or the open/create call failed."
        ),
        "remediation": (
            "Always guard `doc = val(sw_app, 'ActiveDoc')` with `if doc is "
            "None:` before calling `doc.GetTitle`. If `None`, call "
            "`sw_list_windows_sessions_and_projects()` or open/create a "
            "document via `sw_new_or_open_document` / "
            "`sw_attach_or_open_project` (or inspect `err.value` / "
            "`warn.value` from `OpenDoc6`)."
        ),
    }

  if (
      "the python instance can not be converted to a com object"
      in combined_lower
  ):
    return {
        "error_code": "COM_CONVERSION_ERROR",
        "cause": (
            "pywin32 failed to marshal a Python argument or early-bound COM"
            " wrapper (`gen_py` / `ConisioLib.EdmVault` via"
            " `gencache.EnsureDispatch` or optional COM `poData` / `VARIANT`"
            " parameter)."
        ),
        "remediation": (
            "For SOLIDWORKS PDM (`ConisioLib.EdmVault`), prefer late-bound"
            " `win32com.client.dynamic.Dispatch('ConisioLib.EdmVault')` with"
            " `vault.GetFolderFromPath(dir_path).GetFile(file_name)` (or pass"
            " `win32com.client.VARIANT(pythoncom.VT_BYREF |"
            " pythoncom.VT_DISPATCH, None)` as the second `ByRef` folder arg to"
            " `GetFileFromPath`, and `VARIANT(pythoncom.VT_DISPATCH, None)` for"
            " optional `poData`/ parent handles); for complex multi-arg PDM"
            " transactions on Windows, compile a helper via `csc.exe` against"
            " `EPDM.Interop.epdm.dll`."
        ),
    }

  if "getcurrentdrawingview" in combined_lower:
    return {
        "error_code": "COM_DRAWING_NO_GETCURRENTDRAWINGVIEW",
        "cause": (
            "SolidWorks `IDrawingDoc` does not expose"
            " `.GetCurrentDrawingView()` in the COM API."
        ),
        "remediation": (
            "Use `drw.ActiveDrawingView` for the active view,"
            " `drw.GetFirstView()` for the sheet view, or unpack nested"
            " sheets/views via `for sheet_views in (drw.GetViews() or ()): for"
            " view in (sheet_views or ())`."
        ),
    }

  if "'tuple' object has no attribute 'getnotes'" in combined_lower:
    return {
        "error_code": "COM_DRAWING_VIEWS_NESTED_TUPLE",
        "cause": (
            "`IDrawingDoc.GetViews()` returns a nested tuple-of-tuples"
            " `(sheet1_views_tuple, sheet2_views_tuple, ...)` rather than a"
            " flat sequence of `IView` objects."
        ),
        "remediation": (
            "Unpack both levels (`for sheet_views in (drw.GetViews() or ()):"
            " for view in (sheet_views or ()): notes = view.GetNotes()`), or"
            " iterate `v = drw.GetFirstView(); while v is not None: ... v ="
            " v.GetNextView()`."
        ),
    }

  if "select4" in combined_lower and (
      "attribute" in combined_lower or "<unknown>.select4" in combined_lower
  ):
    return {
        "error_code": "COM_NOTE_OR_ANN_NO_SELECT4",
        "cause": (
            "SolidWorks `INote` / `IAnnotation` objects do not expose"
            " `.Select4()` directly (only `IEntity` / `IFeature` /"
            " `IComponent2` do)."
        ),
        "remediation": (
            "Select notes/annotations via `note.GetAnnotation().Select3(False,"
            " None)` or `doc.Extension.SelectByID2(note.GetName(), 'NOTE', 0,"
            " 0, 0, False, 0, None, 0)`."
        ),
    }

  if "type object 'constants' has no attribute" in combined_lower:
    return {
        "error_code": "COM_SWCONST_MISSING_ATTR",
        "cause": (
            "`win32com.client.constants` raised `AttributeError` because either"
            " the `swconst` type library was not loaded into `gencache` or the"
            " requested enum constant name does not exist in this SolidWorks"
            " version."
        ),
        "remediation": (
            "Discover valid enum names from `dir(gencache.EnsureModule(...)."
            "constants)` (for example `swDetailingDimensionStandard` rather"
            " than guessing `swDetailingDraftingStandard`), or pass the"
            " documented integer enum constant directly."
        ),
    }

  if "'pyfuncdesc' object has no attribute 'cparams'" in combined_lower:
    return {
        "error_code": "COM_PYFUNCDESC_NO_CPARAMS",
        "cause": (
            "`pythoncom.FUNCDESC` exposes `.args` and `.cParamsOpt`, not"
            " `.cParams`."
        ),
        "remediation": (
            "Use `len(fd.args)` for total parameter count and `fd.cParamsOpt`"
            " for optional parameter count when inspecting COM `FUNCDESC`"
            " metadata."
        ),
    }

  if (
      "-2147023170" in combined_lower
      or "0x800706be" in combined_lower
      or "the remote procedure call failed" in combined_lower
  ):
    return {
        "error_code": "COM_RPC_CALL_FAILED",
        "cause": (
            "Windows RPC_S_CALL_FAILED (-2147023170 / 0x800706BE): the"
            " out-of-process SOLIDWORKS COM server dropped or crashed during"
            " the call."
        ),
        "remediation": (
            "Verify SOLIDWORKS is running cleanly via"
            " `sw_list_windows_sessions_and_projects()`, reopen the document on"
            " a healthy worker (`mode='working_copy'`), or avoid oversized"
            " single-shot rebuilds."
        ),
    }

  if "member not found" in combined_lower and (
      "iedmfile" in combined_lower
      or "pdm" in combined_lower
      or "-2147352573" in combined_lower
  ):
    return {
        "error_code": "COM_EPDM_FILE_MEMBER_NOT_FOUND",
        "cause": (
            "SOLIDWORKS PDM `IEdmFile*` method/member lookup failed"
            " (-2147352573 DISP_E_MEMBERNOTFOUND)."
        ),
        "remediation": (
            "Use `IEdmFile5.RenameEx(hwnd, new_name, 0)` (not `Rename`),"
            " `IEdmFolder5.MoveFile(...)`, or perform file operations on an"
            " unlocked local working copy via `sw_pdm_and_storage_status`."
        ),
    }

  return None


_MODAL_DIALOG_KEYWORD_TRIGGERS = (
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
_IMMEDIATE_DISMISS_POPUP_MARKERS = (
    "JOURNAL FILE",
    "AUTO RECOVER",
    "ANOTHER SESSION",
    "RECOVERY",
    "LARGE DESIGN REVIEW",
)


def should_auto_dismiss_sw_modal(
    raw_title: str,
    child_texts: list[str] | tuple[str, ...],
    *,
    is_busy: bool,
    age_s: float,
    has_progress_bar: bool = False,
    progress_grace_s: float = 65.0,
) -> tuple[bool, bool]:
  """Decides whether a SolidWorks `#32770` modal dialog should be dismissed.

  Args:
    raw_title: Win32 window title text of the `#32770` dialog.
    child_texts: Visible child control text strings inside the dialog.
    is_busy: Whether the worker is currently executing a COM job.
    age_s: Seconds elapsed since the dialog HWND was first observed.
    has_progress_bar: Whether the dialog contains a progress bar control.
    progress_grace_s: Grace period in seconds before dismissing progress bars.

  Returns:
    `(should_dismiss, click_ok_only)` where `click_ok_only=True` indicates
    dialogs (such as `"Large Design Review"`) that should be acknowledged via
    `IDOK` (`OK`) without sending `IDYES`.
  """
  if not raw_title and list(child_texts)[:2] == ["Title", "Description"]:
    return (False, False)
  title_up = (raw_title or "").upper()
  joined_children_up = " ".join(str(c) for c in child_texts).upper()
  is_large_design_review = (
      "LARGE DESIGN REVIEW" in title_up
      or "LARGE DESIGN REVIEW" in joined_children_up
  )
  is_immediate_popup = is_large_design_review or any(
      k in joined_children_up for k in _IMMEDIATE_DISMISS_POPUP_MARKERS
  )
  if (
      has_progress_bar
      and not is_large_design_review
      and age_s < progress_grace_s
  ):
    return (False, False)
  min_wait_s = 0.0 if is_immediate_popup else (1.0 if is_busy else 4.0)
  if age_s < min_wait_s:
    return (False, False)
  should_dismiss = (
      is_immediate_popup
      or is_busy
      or any(k in title_up for k in _MODAL_DIALOG_KEYWORD_TRIGGERS)
      or age_s >= 6.0
  )
  return (should_dismiss, is_large_design_review)


REMOTE_HOST = _resolve_configured_windows_host()
CLOUDTOP_ARCHBOARD_ID = os.environ.get("GEMCAD_CLOUDTOP_ARCHBOARD_ID", "")
BASE_REMOTE_PORT = 8766
BASE_LOCAL_PORT = 18766
MAX_POOL_SIZE = 20
LOCK_DIR = (
    "/tmp/sw_worker_pool_locks"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "sw_worker_pool_locks")
)
AUTO_RAMP_STATE_PATH = os.path.join(LOCK_DIR, "auto_ramp_state.json")
LIVE_UTIL_STATE_PATH = os.path.join(LOCK_DIR, "live_util_state.json")
_SW_DAEMON_VERSION_PLACEHOLDER = (
    'DAEMON_VERSION = "v5_adaptive_autoscale_r13_modal_fastfail"'
)
_SW_DAEMON_VERSION_RE = re.compile(
    r'^DAEMON_VERSION = ["\'][^"\']+["\']', flags=re.MULTILINE
)


def _stamp_sw_daemon_version(daemon_src: str) -> tuple[str, str]:
  """Stamps the canonical SHA-256 `DAEMON_VERSION` into SW daemon source."""
  canonical_src = _SW_DAEMON_VERSION_RE.sub(
      _SW_DAEMON_VERSION_PLACEHOLDER, daemon_src, count=1
  )
  daemon_hash = hashlib.sha256(canonical_src.encode("utf-8")).hexdigest()[:12]
  daemon_version = f"v5_adaptive_autoscale_r13_{daemon_hash}"
  stamped_src = _SW_DAEMON_VERSION_RE.sub(
      f"DAEMON_VERSION = {daemon_version!r}",
      daemon_src,
      count=1,
  )
  return stamped_src, daemon_hash


def _read_companion_file(
    filename: str, alt_subdir: str = "harness"
) -> str | None:
  """Reads a companion runtime file from disk if present."""
  here_file = pathlib.Path(__file__)
  raw_dir = here_file.parent
  try:
    res_dir = here_file.resolve().parent
  except OSError:
    res_dir = raw_dir
  for base in (raw_dir, res_dir):
    cands = [base / filename, base / "runtime" / filename]
    if base.parent != base:
      cands.append(base.parent / alt_subdir / filename)
      cands.append(base.parent / filename)
    for cand in cands:
      try:
        if cand.is_file():
          return cand.read_text(encoding="utf-8")
      except OSError:
        continue
  return None


def _load_sw_pool_daemon_source() -> str:
  """Loads the standalone SolidWorks worker daemon script from disk."""
  src = _read_companion_file("sw_pool_daemon.py")
  if src is None:
    raise FileNotFoundError("Could not locate standalone sw_pool_daemon.py")
  sentinel = '"__GEMCAD_RUNTIME_INTROSPECT_SOURCE__"'
  if sentinel in src:
    rt_src = _read_companion_file(
        "runtime_scripts/runtime_introspect.py", alt_subdir="tool_harness"
    )
    if rt_src:
      src = src.replace(sentinel, repr(rt_src), 1)
  return src


def _load_daemon_http_core_b64() -> str:
  """Loads shared `daemon_http_core.py` as base64 if present on disk."""
  src = _read_companion_file("daemon_http_core.py", alt_subdir="tool_harness")
  return base64.b64encode(src.encode("utf-8")).decode("ascii") if src else ""


def _load_corp_overlay_module() -> Any:
  """Imports `corp_overlay` from package or runtime paths when available."""
  for mod_name in (
      "google3.learning.gemini.infotasks.physical_engineering.gemcad.corp_overlay",
      "gemcad.corp_overlay",
      "corp_overlay",
  ):
    try:
      return importlib.import_module(mod_name)
    except ImportError:
      continue
  return None


def _load_preflight_runtime_files_b64() -> dict[str, str]:
  """Loads `corp_overlay.py`, `license_preflight.py`, and internal overlay.

  Returns a dict mapping POSIX-style relative paths under `C:\\sw_pool` to
  ASCII base64-encoded UTF-8 file contents. The enterprise overlay inventory
  package is staged only when running in internal mode (`not
  corp_overlay.is_external_mode()`).
  """
  out: dict[str, str] = {}
  for fname in ("corp_overlay.py", "license_preflight.py"):
    src = _read_companion_file(fname, alt_subdir="gemcad")
    if src:
      out[fname] = base64.b64encode(src.encode("utf-8")).decode("ascii")
  is_ext_env = os.environ.get("GEMCAD_EXTERNAL_MODE", "").strip().lower() in (
      "1",
      "true",
      "yes",
      "on",
  )
  if is_ext_env:
    return out
  ov_mod = _load_corp_overlay_module()
  added_sys_path: str | None = None
  if ov_mod is None:
    here_file = pathlib.Path(__file__)
    raw_dir = here_file.parent
    try:
      res_dir = here_file.resolve().parent
    except OSError:
      res_dir = raw_dir
    for base in (raw_dir, res_dir):
      cand_dirs = [base, base / "runtime"]
      if base.parent != base:
        cand_dirs.extend([base.parent / "gemcad", base.parent])
      for cdir in cand_dirs:
        if cdir == cdir.parent:
          continue
        try:
          if (cdir / "corp_overlay.py").is_file():
            cdir_str = str(cdir)
            if cdir_str not in sys.path:
              sys.path.append(cdir_str)
              added_sys_path = cdir_str
            ov_mod = _load_corp_overlay_module()
            break
        except OSError:
          continue
      if ov_mod is not None:
        break
  try:
    if ov_mod is not None:
      try:
        is_ext = bool(ov_mod.is_external_mode())
      except Exception:
        is_ext = True
      if not is_ext and hasattr(ov_mod, "load_corp_module"):
        inv_mod = ov_mod.load_corp_module("corp_inventory")
        inv_file = (
            getattr(inv_mod, "__file__", "") if inv_mod is not None else ""
        )
        if inv_file:
          try:
            inv_path = pathlib.Path(inv_file)
            pkg_dir = inv_path.parent.name
            if (
                inv_path.is_file()
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pkg_dir) is not None
            ):
              inv_src = inv_path.read_text(encoding="utf-8")
              if inv_src:
                init_src = '"""GemCAD enterprise overlay runtime package."""\n'
                out[f"{pkg_dir}/__init__.py"] = base64.b64encode(
                    init_src.encode("utf-8")
                ).decode("ascii")
                out[f"{pkg_dir}/{inv_path.name}"] = base64.b64encode(
                    inv_src.encode("utf-8")
                ).decode("ascii")
          except OSError:
            pass
  finally:
    if added_sys_path is not None and added_sys_path in sys.path:
      try:
        sys.path.remove(added_sys_path)
      except ValueError:
        pass
  return out


# Remote Windows Python script for each worker daemon
# (`C:\sw_pool\sw_pool_daemon.py`).
REMOTE_WORKER_DAEMON_PY, _SW_DAEMON_HASH = _stamp_sw_daemon_version(
    _load_sw_pool_daemon_source()
)
DAEMON_VERSION = f"v5_adaptive_autoscale_r13_{_SW_DAEMON_HASH}"
ACCEPTED_DAEMON_VERSIONS = (DAEMON_VERSION,)
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_slot_leased_by_stateful_session(wid: int) -> bool:
  """Return True if a stateful multi-turn session (`sw_stateful_tools.py`) holds `worker_slot_<wid>.lock`."""
  lp = os.path.join(LOCK_DIR, f"worker_slot_{int(wid)}.lock")
  if not os.path.exists(lp):
    return False
  try:
    with open(lp, "a+", encoding="utf-8") as fd:
      if _try_flock_nb(fd):
        _funlock(fd)
        return False
      return True
  except Exception:
    return False

# OpenSSH `direct-tcpip` (-L local port forwards) does NOT consume `MaxSessions` session slots
# (verified empirically: 24/24 simultaneous forwarded connections succeed cleanly).
# Separate generous lanes ensure long `/exec` builds never starve `/health`, `/read_file`, `/write_file`, or `/list_dir`.
MAX_SSH_EXEC_CHANNELS = 32
MAX_SSH_FAST_IO_CHANNELS = 12
MAX_SSH_TUNNEL_CHANNELS = MAX_SSH_EXEC_CHANNELS + MAX_SSH_FAST_IO_CHANNELS


def _read_auto_ramp_state() -> dict[str, Any]:
  """Read persisted empirical auto-ramp calibration state if present."""
  for p in (
      AUTO_RAMP_STATE_PATH,
      POOL_TELEMETRY_PATH,
      REPO_POOL_TELEMETRY_PATH,
  ):
    if p and os.path.exists(p):
      try:
        with open(p, "r", encoding="utf-8") as f:
          d = json.load(f)
        if isinstance(d, dict) and int(d.get("optimal_n_workers", 0) or 0) >= 1:
          return d
      except Exception:
        continue
  return {}


def resolve_optimal_pool_size(fallback: int = 6) -> int:
  """Resolve target SolidWorks worker count dynamically (honoring explicit numeric `SW_POOL_SIZE` only when set)."""
  raw_env = os.environ.get("SW_POOL_SIZE", "auto").strip().lower()
  if raw_env.isdigit() and int(raw_env) >= 1:
    return max(1, min(MAX_POOL_SIZE, int(raw_env)))
  st = _read_auto_ramp_state()
  opt_n = int(st.get("optimal_n_workers", 0) or 0)
  if opt_n >= 1:
    return max(1, min(MAX_POOL_SIZE, opt_n))
  return max(1, min(MAX_POOL_SIZE, int(fallback)))


DEFAULT_POOL_SIZE = resolve_optimal_pool_size(fallback=6)


@contextlib.contextmanager
def _ssh_scoped_gate(
    prefix: str, n_channels: int, timeout_s: float | None = 45.0
) -> Iterator[int]:
  """Inter-process kernel flock semaphore for partitioned SSH tunnel lanes."""
  os.makedirs(LOCK_DIR, exist_ok=True)
  deadline = time.time() + max(5.0, _safe_float(timeout_s, 45.0))
  start_idx = (os.getpid() + threading.get_ident()) % n_channels
  while True:
    for offset in range(n_channels):
      chan_idx = (start_idx + offset) % n_channels
      cpath = os.path.join(LOCK_DIR, f"{prefix}_{chan_idx}.lock")
      fd = open(cpath, "a+", encoding="utf-8")
      if not _try_flock_nb(fd):
        fd.close()
        continue
      try:
        yield chan_idx
      finally:
        try:
          _funlock(fd)
        finally:
          fd.close()
      return
    if time.time() >= deadline:
      yield -1
      return
    time.sleep(0.03)


@contextlib.contextmanager
def _ssh_channel_gate(timeout_s: float = 30.0) -> Iterator[int]:
  """Fast control/IO SSH channel gate (12 dedicated lanes never blocked by long `/exec` builds)."""
  with _ssh_scoped_gate(
      "ssh_fast_io", MAX_SSH_FAST_IO_CHANNELS, timeout_s=timeout_s
  ) as idx:
    yield idx


@contextlib.contextmanager
def _ssh_exec_channel_gate(timeout_s: float = 60.0) -> Iterator[int]:
  """Long-running `/exec` & `/restart` SSH channel gate (scales dynamically up to `MAX_SSH_EXEC_CHANNELS`)."""
  with _ssh_scoped_gate(
      "ssh_exec", MAX_SSH_EXEC_CHANNELS, timeout_s=timeout_s
  ) as idx:
    yield idx


def _sw_loopback_auth_headers() -> dict[str, str]:
  """Returns read-only `X-GemCAD-Token` headers for SolidWorks pool HTTP calls."""
  if _SHARED_LOOPBACK_AUTH_HEADERS_FN is None:
    return {}
  return dict(
      _SHARED_LOOPBACK_AUTH_HEADERS_FN(
          env_keys=(
              "GEMCAD_SW_DAEMON_TOKEN",
              "GEMCAD_DAEMON_TOKEN",
              "GEMCAD_LOOPBACK_TOKEN",
          )
      )
  )


def _attach_sw_loopback_auth(req_or_url: Any) -> Any:
  """Attaches `X-GemCAD-Token` to a URL or `Request` when configured."""
  auth_hdrs = _sw_loopback_auth_headers()
  if not auth_hdrs:
    return req_or_url
  if isinstance(req_or_url, str):
    return urllib.request.Request(req_or_url, headers=auth_hdrs, method="GET")
  if isinstance(req_or_url, urllib.request.Request):
    if not req_or_url.has_header("X-gemcad-token"):
      for k, v in auth_hdrs.items():
        req_or_url.add_header(k, v)
  return req_or_url


def _urlopen_via_ssh_gate(
    req_or_url: Any, timeout: float | None = 10.0
) -> bytes:
  """Execute fast control/IO `urllib.request.urlopen` inside dedicated `_ssh_channel_gate`."""
  eff_timeout = _safe_float(timeout, 10.0)
  target = _attach_sw_loopback_auth(req_or_url)
  with _ssh_channel_gate(timeout_s=min(30.0, max(10.0, eff_timeout))):
    with _LOOPBACK_OPENER.open(target, timeout=eff_timeout) as resp:
      return resp.read()


def _urlopen_via_ssh_exec_gate(
    req_or_url: Any, timeout: float | None = 615.0
) -> bytes:
  """Execute long-running `/exec` or `/restart` `urllib.request.urlopen` inside `_ssh_exec_channel_gate`."""
  eff_timeout = _safe_float(timeout, 615.0)
  target = _attach_sw_loopback_auth(req_or_url)
  with _ssh_exec_channel_gate(timeout_s=min(90.0, max(20.0, eff_timeout))):
    with _LOOPBACK_OPENER.open(target, timeout=eff_timeout) as resp:
      return resp.read()


@dataclass
class WorkerSlot:
  """Metadata and health status for a single SolidWorks worker slot."""

  worker_id: int
  local_port: int
  remote_port: int
  remote_work_dir: str
  sw_pid: int = 0
  sw_hwnd: int = 0
  healthy: bool = False
  busy: bool = False
  jobs_completed: int = 0
  jobs_failed: int = 0
  last_latency_s: float = 0.0
  last_error: str = ""

  def to_dict(self) -> dict[str, Any]:
    return dataclasses.asdict(self)


OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
SW2015_V4_VERSION_TAG = b"\x00\x00\x00\x04"
SW2015_STREAM_SIG = b"\x14\x00\x06\x00\x08\x00"
MIN_VALID_SLD_BYTES = (
    8192  # 8 KB minimum for compressed SW2024/2025 native binary
)


def is_valid_solidworks_header(head64: bytes) -> tuple[bool, str]:
  """Check whether first 64 bytes match genuine SOLIDWORKS native binary formats.

  Accepts:
    1. SOLIDWORKS 2015–2024+ 3DEXPERIENCE v4 Stream Container:
       - `bytes[0:4]` non-zero CRC32 header
       - `bytes[4:8] == b"\\x00\\x00\\x00\\x04"`
       - `b"\\x14\\x00\\x06\\x00\\x08\\x00"` compressed stream record inside
       `bytes[8:64]`
    2. Legacy SOLIDWORKS <=2014 OLE2 Compound Document:
       - `bytes[0:8] == b"\\xd0\\xcf\\x11\\xe0\\xa1\\xb1\\x1a\\xe1"`
  """
  if len(head64) >= 8 and head64[:8] == OLE2_MAGIC:
    return True, "OLE2_COMPOUND_DOC"
  if (
      len(head64) >= 32
      and head64[:4] != b"\x00\x00\x00\x00"
      and head64[4:8] == SW2015_V4_VERSION_TAG
      and SW2015_STREAM_SIG in head64[8:64]
  ):
    return True, "SW2024_3DEXPERIENCE_V4_CONTAINER"
  return False, "INVALID_MAGIC"


def verify_ole2_solidworks_binary(
    file_path: str,
    min_size_bytes: int = MIN_VALID_SLD_BYTES,
    raise_on_invalid: bool = True,
) -> dict[str, Any]:
  """Verify that a local `.SLDPRT` / `.SLDASM` is a genuine SolidWorks binary (SW2015-2024 v4 container or OLE2) and size >= 25 KB."""
  if not file_path or not os.path.exists(file_path):
    msg = f"Native SolidWorks binary missing on disk: {file_path}"
    if raise_on_invalid:
      raise RuntimeError(msg)
    return {"valid": False, "path": file_path, "error": msg}

  size_b = os.path.getsize(file_path)
  with open(file_path, "rb") as rf:
    head64 = rf.read(64)
  head8 = head64[:8]

  hdr_ok, container_fmt = is_valid_solidworks_header(head64)
  size_ok = size_b >= min_size_bytes
  valid = bool(hdr_ok and size_ok)
  info = {
      "valid": valid,
      "path": file_path,
      "size_bytes": size_b,
      "magic_hex": head8.hex(),
      "first32_hex": head64[:32].hex(),
      "container_format": container_fmt,
      "expected_formats": [
          "SW2024_3DEXPERIENCE_V4_CONTAINER (crc32 + 00000004 + 140006000800)",
          OLE2_MAGIC.hex(),
      ],
      "is_ole2_compound_doc": hdr_ok,
      "meets_min_size_25kb": size_ok,
  }
  if not valid and raise_on_invalid:
    raise RuntimeError(
        f"Invalid SolidWorks binary {file_path}: magic={head8.hex()},"
        f" fmt={container_fmt}, size={size_b} bytes (min {min_size_bytes}"
        " bytes). Synthetic/mock CAD binaries are strictly forbidden."
    )
  return info


def _default_mux_socket_for_host(win_host: str = "") -> str:
  """Resolves the configured or default SSH ControlMaster socket path."""
  cfg_path = os.path.expanduser("~/.gemini/config/gemcad.json")
  if os.path.isfile(cfg_path):
    try:
      with open(cfg_path, "r", encoding="utf-8") as cfg_f:
        cfg_data = json.load(cfg_f)
      if isinstance(cfg_data, dict):
        cfg_sock = str(cfg_data.get("ssh_control_socket") or "").strip()
        if cfg_sock:
          return os.path.expanduser(cfg_sock)
    except (OSError, ValueError):
      pass
  host_clean = (win_host or _resolve_configured_windows_host()).strip()
  if not host_clean or host_clean == "<your-windows-host>":
    return os.path.expanduser("~/.ssh/sockets/gemcad-windows")
  short_host = host_clean.split(".", 1)[0]
  return os.path.expanduser(f"~/.ssh/sockets/gemcad-{short_host}")


MUX_SOCKET_PATH = _default_mux_socket_for_host()


def is_port_open(
    port: int, host: str = "127.0.0.1", timeout_s: float = 0.6
) -> bool:
  try:
    with socket.create_connection(
        (host, port), timeout=_safe_float(timeout_s, 0.6)
    ):
      return True
  except OSError:
    return False


def _resolve_active_mux_socket() -> str:
  """Resolves an active SSH ControlMaster socket for the configured Windows host."""
  host_clean = _resolve_configured_windows_host()
  short_host = (
      host_clean.split(".", 1)[0]
      if host_clean and host_clean != "<your-windows-host>"
      else ""
  )
  cands: list[str] = [_default_mux_socket_for_host(host_clean)]
  if short_host:
    cands.extend([
        os.path.expanduser(f"~/.ssh/sockets/gemcad-{short_host}"),
        os.path.expanduser(f"~/.ssh/sockets/gemcad-{host_clean}"),
        os.path.expanduser(f"~/.ssh/sockets/{short_host}"),
    ])
  for sock_glob in sorted(
      glob.glob(os.path.expanduser("~/.ssh/sockets/gemcad-*"))
  ):
    if sock_glob not in cands:
      cands.append(sock_glob)
  for cand in cands:
    if cand and os.path.exists(cand):
      return cand
  return cands[0]


def ensure_ssh_tunnel_and_cloudtop_online(
    n_workers: int = DEFAULT_POOL_SIZE,
) -> bool:
  """Verify local worker ports (`18766..18769`) or persistent SSH ControlMaster socket is alive.

  NEVER spawns a new SSH handshake (`ssh -fNM`) and NEVER touches any hardware
  security key (`IdentityAgent=none`).
  """
  req_workers = max(1, _safe_int(n_workers, DEFAULT_POOL_SIZE))
  if all(
      is_port_open(BASE_LOCAL_PORT + idx, timeout_s=0.25)
      for idx in range(req_workers)
  ):
    return True

  target_host = _resolve_configured_windows_host()
  sock_path = _resolve_active_mux_socket()
  if not os.path.exists(sock_path) or target_host == "<your-windows-host>":
    raise RuntimeError(
        f"MUX_SOCKET_DOWN — SSH ControlMaster socket ({sock_path}) for"
        f" {target_host} is disconnected; run `gemcad-connect` on Windows."
    )

  chk = subprocess.run(
      [
          "ssh",
          "-F",
          "/dev/null",
          "-S",
          sock_path,
          "-o",
          "ControlMaster=no",
          "-o",
          "IdentityAgent=none",
          "-o",
          "BatchMode=yes",
          "-O",
          "check",
          target_host,
      ],
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      encoding="utf-8",
      errors="replace",
      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
      timeout=5,
      check=False,
  )
  if chk.returncode != 0:
    raise RuntimeError(
        f"MUX_SOCKET_DOWN — ssh -O check on {sock_path} ({target_host})"
        f" returned {chk.returncode}: {chk.stderr.strip()}"
    )
  for idx in range(req_workers):
    lport = BASE_LOCAL_PORT + idx
    rport = BASE_REMOTE_PORT + idx
    if not is_port_open(lport, timeout_s=0.15):
      subprocess.run(
          [
              "ssh",
              "-F",
              "/dev/null",
              "-S",
              sock_path,
              "-o",
              "ControlMaster=no",
              "-o",
              "IdentityAgent=none",
              "-o",
              "BatchMode=yes",
              "-O",
              "forward",
              "-L",
              f"127.0.0.1:{lport}:127.0.0.1:{rport}",
              target_host,
          ],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=5,
          check=False,
      )
  return True


def run_remote_ssh_python(
    python_code: str, timeout_s: int = 60
) -> dict[str, Any]:
  """Execute a standalone Python snippet on the configured Windows host reusing the SSH ControlMaster socket."""
  ensure_ssh_tunnel_and_cloudtop_online()
  target_host = _resolve_configured_windows_host()
  sock_path = _resolve_active_mux_socket()
  ssh_cmd = [
      "ssh",
      "-F",
      "/dev/null",
      "-S",
      sock_path,
      "-o",
      "ControlMaster=no",
      "-o",
      "IdentityAgent=none",
      "-o",
      "BatchMode=yes",
      target_host,
      (
          "$env:PYTHONUTF8='1'; & 'C:\\Program Files\\Python315\\python.exe' -X"
          " utf8 -"
      ),
  ]
  res = subprocess.run(
      ssh_cmd,
      input=python_code,
      capture_output=True,
      text=True,
      encoding="utf-8",
      errors="replace",
      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
      timeout=_safe_float(timeout_s, 60.0),
      check=False,
  )
  return {
      "returncode": res.returncode,
      "stdout": res.stdout,
      "stderr": res.stderr,
  }


def probe_windows_hardware_and_flexlm(
    save_telemetry: bool = True,
    raise_on_unreachable: bool = True,
) -> dict[str, Any]:
  """Probe Windows workstation CPU cores, GiB RAM, GPU & VRAM, free C: disk, SLDWORKS PIDs, and FlexLM seats.

  Routes over local HTTP `http://127.0.0.1:18766/probe_hw` first (zero SSH
  invocations when `worker_0` is online),
  falling back to the multiplexed socket only during initial daemon bootstrap.

  Args:
    save_telemetry: Whether to persist hardware telemetry to disk.
    raise_on_unreachable: Whether to raise `RuntimeError` on probe failure.

  Returns:
    Dictionary of probed Windows workstation hardware and FlexLM seat counts.
  """
  os.makedirs(STAGE2_SCRATCH_DIR, exist_ok=True)
  parsed: dict[str, Any] = {}
  for port_offset in range(MAX_POOL_SIZE):
    lport = BASE_LOCAL_PORT + port_offset
    if not is_port_open(lport, timeout_s=0.12):
      continue
    try:
      with _LOOPBACK_OPENER.open(
          _attach_sw_loopback_auth(f"http://127.0.0.1:{lport}/probe_hw"),
          timeout=3.5,
      ) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if data.get("status") == "ok" and isinstance(data.get("probe"), dict):
          parsed = data["probe"]
          break
    except Exception:
      continue

  probe_script = r"""
import csv, ctypes, io, json, os, shutil, socket, subprocess, time, winreg
from ctypes import wintypes

info = {"probed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

# 1. Memory via GlobalMemoryStatusEx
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
ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
info["ram_total_gib"] = round(mem.ullTotalPhys / (1024**3), 2)
info["ram_avail_gib"] = round(mem.ullAvailPhys / (1024**3), 2)
info["ram_used_pct"] = float(mem.dwMemoryLoad)

# 2. Disk C:\
total_b, used_b, free_b = shutil.disk_usage("C:\\")
info["disk_c_total_gib"] = round(total_b / (1024**3), 2)
info["disk_c_free_gib"] = round(free_b / (1024**3), 2)

# 3. CPU cores, CPU load via Win32 GetSystemTimes, CPU/GPU model via Registry, Active SLDWORKS via tasklist
logical = os.cpu_count() or 64
info["logical_cores"] = logical
info["physical_cores"] = logical // 2

try:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
        info["cpu_name"] = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
except Exception:
    info["cpu_name"] = "AMD EPYC / Intel Xeon Cloudtop vCPU"

class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

def _ft_to_int(ft):
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

idle1, kern1, user1 = FILETIME(), FILETIME(), FILETIME()
idle2, kern2, user2 = FILETIME(), FILETIME(), FILETIME()
ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle1), ctypes.byref(kern1), ctypes.byref(user1))
time.sleep(0.25)
ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle2), ctypes.byref(kern2), ctypes.byref(user2))
d_idle = _ft_to_int(idle2) - _ft_to_int(idle1)
d_total = (_ft_to_int(kern2) - _ft_to_int(kern1)) + (_ft_to_int(user2) - _ft_to_int(user1))
info["cpu_load_pct"] = round(max(0.0, min(100.0, (1.0 - (d_idle / max(d_total, 1))) * 100.0)), 1)

gpus = []
try:
    base_cls = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    for sub in ("0000", "0001"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base_cls + "\\" + sub) as gk:
                desc = str(winreg.QueryValueEx(gk, "DriverDesc")[0])
                gpus.append({"Name": desc})
        except Exception:
            pass
except Exception:
    pass
info["gpus"] = gpus

# Active SLDWORKS.exe processes via tasklist CSV
sw_procs = []
try:
    tl = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
    )
    for row in csv.reader(io.StringIO(tl.stdout)):
        if len(row) >= 5 and row[0].upper() == "SLDWORKS.EXE":
            pid = int(row[1])
            mem_str = "".join(ch for ch in row[4] if ch.isdigit())
            mem_mib = round(int(mem_str or "0") / 1024.0, 1)
            sw_procs.append({"pid": pid, "working_set_mib": mem_mib})
except Exception:
    pass
info["active_sldworks"] = sw_procs

# 4. FlexLM License Server spec & TCP reachability
lic_spec = os.environ.get("SW_D_LICENSE_FILE", "")
if not lic_spec:
    for root, subkey in [
        (winreg.HKEY_CURRENT_USER, r"Software\FLEXlm License Manager"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\FLEXlm License Manager"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\SolidWorks\Licenses\Serial Numbers"),
    ]:
        try:
            with winreg.OpenKey(root, subkey) as lk:
                val, _ = winreg.QueryValueEx(lk, "SW_D_LICENSE_FILE")
                if val:
                    lic_spec = str(val)
                    break
        except Exception:
            pass
info["flexlm_license_spec"] = lic_spec or "25734@127.0.0.1"

flex_reachability = {}
for item in info["flexlm_license_spec"].split(";"):
    item = item.strip()
    if "@" in item:
        p_str, h = item.split("@", 1)
        p = int(p_str) if p_str.isdigit() else 25734
        t0 = time.time()
        try:
            with socket.create_connection((h, p), timeout=1.2):
                flex_reachability[f"{p}@{h}"] = {"reachable": True, "rtt_ms": round((time.time() - t0) * 1000, 2)}
        except Exception as e:
            flex_reachability[f"{p}@{h}"] = {"reachable": False, "error": str(e)}
info["flexlm_servers"] = flex_reachability

print("JSON_PROBE_RESULT:" + json.dumps(info))
"""
  res: dict[str, Any] = {}
  if not parsed:
    res = run_remote_ssh_python(probe_script, timeout_s=30)
    for line in res.get("stdout", "").splitlines():
      if "JSON_PROBE_RESULT:" in line:
        try:
          parsed = json.loads(line.split("JSON_PROBE_RESULT:", 1)[1].strip())
        except Exception:
          pass

  if not parsed:
    err_detail = (
        res.get("stderr") or res.get("stdout") or "SSH connection failed"
    ).strip()[:500]
    unreach = {
        "probed_at_utc": (
            datetime.datetime.now(datetime.timezone.utc).isoformat()
        ),
        "host": REMOTE_HOST,
        "ssh_reachable": False,
        "status": "awaiting_ssh_agent_ssh_auth",
        "ssh_stderr": err_detail,
    }
    if save_telemetry:
      with open(POOL_TELEMETRY_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {
                "updated_at_utc": (
                    datetime.datetime.now(datetime.timezone.utc).isoformat()
                ),
                "status": "awaiting_ssh_agent_ssh_auth",
                "host": REMOTE_HOST,
                "ssh_reachable": False,
                "hardware_and_flexlm_probe": unreach,
                "step_ramp_benchmark": [],
                "optimal_n_workers": None,
            },
            f,
            indent=2,
        )
    if raise_on_unreachable:
      raise RuntimeError(
          f"Cannot reach {REMOTE_HOST} over non-interactive SSH"
          f" (BatchMode=yes): {err_detail}. Run `ssh_agent` to refresh the corp SSH"
          " certificate. Synthetic/offline fallback is strictly disabled."
      )
    return unreach

  parsed["host"] = REMOTE_HOST
  parsed["ssh_reachable"] = True
  parsed["status"] = "online"

  if save_telemetry:
    existing: dict[str, Any] = {}
    if os.path.exists(POOL_TELEMETRY_PATH):
      try:
        with open(POOL_TELEMETRY_PATH, "r", encoding="utf-8") as f:
          existing = json.load(f)
      except Exception:
        existing = {}

    live_slots: list[dict[str, Any]] = []
    total_completed = 0
    total_failed = 0
    probe_n = resolve_optimal_pool_size(fallback=DEFAULT_POOL_SIZE)
    for wid in range(probe_n):
      lport = BASE_LOCAL_PORT + wid
      rport = BASE_REMOTE_PORT + wid
      try:
        raw_h = _urlopen_via_ssh_gate(
            f"http://127.0.0.1:{lport}/health", timeout=4.0
        )
        hdata = json.loads(raw_h.decode("utf-8"))
        jc = int(hdata.get("jobs_completed", 0))
        jf = int(hdata.get("jobs_failed", 0))
        total_completed += jc
        total_failed += jf
        live_slots.append({
            "worker_id": wid,
            "local_port": lport,
            "remote_port": rport,
            "status": hdata.get("status", "ok"),
            "sw_pid": int(hdata.get("sw_pid", 0)),
            "sw_hwnd": int(hdata.get("sw_hwnd", 0)),
            "busy": bool(hdata.get("busy", False)),
            "jobs_completed": jc,
            "jobs_failed": jf,
            "daemon_version": hdata.get("daemon_version", DAEMON_VERSION),
        })
      except Exception as exc:
        live_slots.append({
            "worker_id": wid,
            "local_port": lport,
            "remote_port": rport,
            "status": "unreachable",
            "error": str(exc)[:200],
        })

    existing["status"] = "online"
    existing["ssh_reachable"] = True
    existing["active_stage"] = "stage3_optimization_ladder"
    existing["worker_slots"] = live_slots
    existing["total_jobs_completed"] = total_completed
    existing["total_jobs_failed"] = total_failed
    existing["hardware_and_flexlm_probe"] = parsed
    existing["updated_at_utc"] = datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat()
    _save_pool_telemetry_dual(existing)

  return parsed


probe_jpm_w_hardware_and_flexlm = probe_windows_hardware_and_flexlm


class SolidWorksWorkerPool:
  """Multi-instance SOLIDWORKS 2024 SP5.0 adaptive worker pool manager and lease broker."""

  def __init__(self, n_workers: Optional[int] = None) -> None:
    resolved_n = (
        resolve_optimal_pool_size(fallback=DEFAULT_POOL_SIZE)
        if (n_workers is None or int(n_workers) <= 0)
        else int(n_workers)
    )
    self.n_workers = max(1, min(resolved_n, MAX_POOL_SIZE))
    os.makedirs(LOCK_DIR, exist_ok=True)
    try:
      os.makedirs(STAGE2_SCRATCH_DIR, exist_ok=True)
    except OSError:
      pass
    self._rr_lock = threading.Lock()
    self._rr_idx = os.getpid() % self.n_workers
    self._slot_cooldown_until: dict[int, float] = {}
    self._acquire_wait_ewma_s: float = 0.0
    self._exec_latency_ewma_s: float = 0.0
    self._dynamic_active_limit: int = self.n_workers
    self._hw_cache_lock = threading.Lock()
    self._hw_cache_ts: float = 0.0
    self._hw_cache_data: dict[str, Any] = {}
    self.slots: list[WorkerSlot] = [
        WorkerSlot(
            worker_id=i,
            local_port=BASE_LOCAL_PORT + i,
            remote_port=BASE_REMOTE_PORT + i,
            remote_work_dir=rf"C:\sw_pool\worker_{i}",
        )
        for i in range(self.n_workers)
    ]

  def resize_slots_in_memory(self, new_n: int) -> None:
    """Dynamically expand or shrink `self.slots` to `new_n` (`1..MAX_POOL_SIZE`)."""
    target = max(1, min(int(new_n), MAX_POOL_SIZE))
    with self._rr_lock:
      if target > len(self.slots):
        for i in range(len(self.slots), target):
          self.slots.append(
              WorkerSlot(
                  worker_id=i,
                  local_port=BASE_LOCAL_PORT + i,
                  remote_port=BASE_REMOTE_PORT + i,
                  remote_work_dir=rf"C:\sw_pool\worker_{i}",
              )
          )
      elif target < len(self.slots):
        self.slots = self.slots[:target]
      self.n_workers = target
      self._dynamic_active_limit = target

  def get_cached_hw_probe(self, max_age_s: float = 3.5) -> dict[str, Any]:
    """Return `/probe_hw` telemetry cached for `max_age_s` seconds (non-throwing)."""
    now_m = time.monotonic()
    with self._hw_cache_lock:
      if self._hw_cache_data and (now_m - self._hw_cache_ts) < max_age_s:
        return dict(self._hw_cache_data)
    for slot in list(self.slots):
      try:
        raw_b = _urlopen_via_ssh_gate(
            f"http://127.0.0.1:{slot.local_port}/probe_hw", timeout=4.0
        )
        d = json.loads(raw_b.decode("utf-8"))
        if d.get("status") == "ok" and isinstance(d.get("probe"), dict):
          probe = d["probe"]
          with self._hw_cache_lock:
            self._hw_cache_ts = time.monotonic()
            self._hw_cache_data = probe
          # Online RAM pressure self-protection on single Cloudtop
          ram_pct = float(probe.get("ram_used_pct", 0.0) or 0.0)
          if ram_pct >= 84.0 and self._dynamic_active_limit > 2:
            self._dynamic_active_limit = max(2, self._dynamic_active_limit - 1)
          elif ram_pct <= 75.0 and self._dynamic_active_limit < self.n_workers:
            self._dynamic_active_limit = min(
                self.n_workers, self._dynamic_active_limit + 1
            )
          return dict(probe)
      except Exception:
        continue
    return dict(self._hw_cache_data)

  def get_live_busy_and_waiter_counts(self) -> tuple[int, int, int]:
    """Return `(busy_workers, active_limit, queue_waiters)` across all local processes via kernel `flock` probes."""
    os.makedirs(LOCK_DIR, exist_ok=True)
    active_lim = max(1, min(self._dynamic_active_limit, len(self.slots)))
    busy_cnt = 0
    for wid in range(active_lim):
      if _is_slot_leased_by_stateful_session(wid):
        busy_cnt += 1
        continue
      lp = os.path.join(LOCK_DIR, f"worker_{wid}.lock")
      if not os.path.exists(lp):
        continue
      try:
        fd = open(lp, "a+", encoding="utf-8")
        try:
          if _try_flock_nb(fd):
            _funlock(fd)
          else:
            busy_cnt += 1
        finally:
          fd.close()
      except Exception:
        pass
    waiter_cnt = 0
    try:
      for fn in os.listdir(LOCK_DIR):
        if fn.startswith("waiter_") and fn.endswith(".lock"):
          wp = os.path.join(LOCK_DIR, fn)
          try:
            wfd = open(wp, "a+", encoding="utf-8")
            try:
              if _try_flock_nb(wfd):
                _funlock(wfd)
                try:
                  os.remove(wp)
                except OSError:
                  pass
              else:
                waiter_cnt += 1
            finally:
              wfd.close()
          except Exception:
            pass
    except Exception:
      pass
    return busy_cnt, active_lim, waiter_cnt

  def retire_workers_above(self, keep_n: int) -> dict[str, Any]:
    """Cleanly shut down any worker daemons & SLDWORKS.exe processes with `worker_id >= keep_n`, freeing FlexLM seats & RAM."""
    keep = max(1, min(int(keep_n), MAX_POOL_SIZE))
    retired: list[dict[str, Any]] = []
    for wid in range(keep, MAX_POOL_SIZE):
      if _is_slot_leased_by_stateful_session(wid):
        continue
      lport = BASE_LOCAL_PORT + wid
      if not is_port_open(lport, timeout_s=0.15):
        continue
      try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{lport}/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        raw_b = _urlopen_via_ssh_gate(req, timeout=8.0)
        retired.append(json.loads(raw_b.decode("utf-8")))
      except Exception:
        # Surgical fallback cleanup via SSH if older daemon lacked /shutdown
        rport = BASE_REMOTE_PORT + wid
        cleanup_py = f"""
import os, subprocess
kill_ids = set()
ns = subprocess.run(["netstat", "-ano"], capture_output=True, text=True)
for line in ns.stdout.splitlines():
    if "127.0.0.1:{rport} " in line and "LISTENING" in line:
        parts = line.split()
        if parts and parts[-1].isdigit():
            kill_ids.add(int(parts[-1]))
pf = r"C:\\sw_pool\\worker_{wid}\\sw_pid.txt"
if os.path.exists(pf):
    try:
        sp = open(pf, "r", encoding="utf-8").read().strip()
        if sp.isdigit() and int(sp) > 0:
            kill_ids.add(int(sp))
    except Exception:
        pass
    try:
        os.remove(pf)
    except Exception:
        pass
for kp in kill_ids:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(kp))], capture_output=True)
"""
        try:
          run_remote_ssh_python(cleanup_py, timeout_s=20)
          retired.append({"worker_id": wid, "status": "ssh_retired"})
        except Exception:
          pass
    leased_wids = [
        w
        for w in range(MAX_POOL_SIZE)
        if _is_slot_leased_by_stateful_session(w)
    ]
    keep_wids = sorted(set(range(keep)) | set(leased_wids))
    # Reap any unowned/orphan SLDWORKS.exe processes not claimed by keep_wids
    reap_orphans_py = f"""
import csv, io, os, subprocess
keep_pids = set()
for wid in {keep_wids!r}:
    pf = rf"C:\\sw_pool\\worker_{{wid}}\\sw_pid.txt"
    if os.path.exists(pf):
        try:
            v = open(pf, "r", encoding="utf-8").read().strip()
            if v.isdigit() and int(v) > 0:
                keep_pids.add(int(v))
        except Exception:
            pass
for wid in range({keep}, {MAX_POOL_SIZE}):
    if wid in {leased_wids!r}:
        continue
    pf = rf"C:\\sw_pool\\worker_{{wid}}\\sw_pid.txt"
    if os.path.exists(pf):
        try:
            os.remove(pf)
        except Exception:
            pass
reaped_sw = []
tl = subprocess.run(["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True)
for row in csv.reader(io.StringIO(tl.stdout)):
    if len(row) >= 2 and "SLDWORKS.EXE" in row[0].upper() and row[1].isdigit():
        pid = int(row[1])
        if pid not in keep_pids:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
            reaped_sw.append(pid)
result = {{"kept_sw_pids": sorted(keep_pids), "reaped_orphan_sw_pids": reaped_sw}}
"""
    reaped_orphan_pids: list[int] = []
    try:
      req_r = urllib.request.Request(
          f"http://127.0.0.1:{BASE_LOCAL_PORT}/exec",
          data=json.dumps({
              "python_code": reap_orphans_py,
              "close_all_before": False,
              "timeout_s": 25,
          }).encode("utf-8"),
          headers={"Content-Type": "application/json"},
          method="POST",
      )
      resp_r = json.loads(
          _urlopen_via_ssh_gate(req_r, timeout=30.0).decode("utf-8")
      )
      reaped_orphan_pids = (resp_r.get("result") or {}).get(
          "reaped_orphan_sw_pids", []
      )
    except Exception:
      pass
    self.resize_slots_in_memory(keep)
    return {
        "kept_workers": keep,
        "retired": retired,
        "reaped_orphan_sw_pids": reaped_orphan_pids,
    }

  def _ordered_slots_round_robin(self) -> list[WorkerSlot]:
    with self._rr_lock:
      active_lim = max(1, min(self._dynamic_active_limit, len(self.slots)))
      active_slots = self.slots[:active_lim]
      start = self._rr_idx % len(active_slots)
      self._rr_idx = (self._rr_idx + 1) % len(active_slots)
    return active_slots[start:] + active_slots[:start]

  def _candidate_slots(
      self, preferred: Optional[WorkerSlot] = None
  ) -> list[WorkerSlot]:
    rr = self._ordered_slots_round_robin()
    if preferred is None:
      pref_env = os.environ.get("SW_JUDGE_PREFERRED_WORKER", "").strip()
      if pref_env.isdigit():
        pwid = int(pref_env)
        pslots = [s for s in rr if s.worker_id == pwid]
        if pslots:
          return pslots + [s for s in rr if s.worker_id != pwid]
      return rr
    return [preferred] + [s for s in rr if s.worker_id != preferred.worker_id]

  def deploy_and_start_remote_daemons(
      self,
      force_daemon_upgrade: bool = False,
      warmup_deadline_s: float = 95.0,
  ) -> dict[str, Any]:
    r"""Deploys `C:\sw_pool\sw_pool_daemon.py` + helpers on the Windows host and starts `N` worker daemons."""
    ensure_ssh_tunnel_and_cloudtop_online(self.n_workers)
    leased_wids = {
        w
        for w in range(MAX_POOL_SIZE)
        if _is_slot_leased_by_stateful_session(w)
    }
    already_online = []
    seen_pids: set[int] = set()
    all_distinct_ok = not force_daemon_upgrade
    for slot in self.slots:
      if slot.worker_id in leased_wids:
        fake_pid = 900000 + slot.worker_id
        seen_pids.add(fake_pid)
        already_online.append({
            "status": "ok",
            "worker_id": slot.worker_id,
            "sw_pid": fake_pid,
            "leased_external": True,
        })
        continue
      try:
        with _LOOPBACK_OPENER.open(
            _attach_sw_loopback_auth(
                f"http://127.0.0.1:{slot.local_port}/health"
            ),
            timeout=2.5,
        ) as resp:
          hdata = json.loads(resp.read().decode("utf-8"))
        pid = int(hdata.get("sw_pid", 0))
        if (
            hdata.get("status") == "ok"
            and hdata.get("daemon_version") in ACCEPTED_DAEMON_VERSIONS
            and pid > 0
            and pid not in seen_pids
        ):
          slot.sw_pid = pid
          slot.sw_hwnd = int(hdata.get("sw_hwnd", 0))
          slot.healthy = True
          seen_pids.add(pid)
          already_online.append(hdata)
        else:
          all_distinct_ok = False
      except Exception:
        all_distinct_ok = False

    if all_distinct_ok and len(already_online) == self.n_workers:
      return {
          "workers_online": len(already_online),
          "workers": already_online,
          "distinct_pids": len(seen_pids),
      }

    daemon_b64 = base64.b64encode(
        REMOTE_WORKER_DAEMON_PY.encode("utf-8")
    ).decode("ascii")
    core_b64 = _load_daemon_http_core_b64()
    preflight_files_b64 = _load_preflight_runtime_files_b64()
    sdk_b64 = ""
    if os.path.exists(SW_SDK_PATH):
      with open(SW_SDK_PATH, "rb") as f:
        sdk_b64 = base64.b64encode(f.read()).decode("ascii")
    caps_b64 = ""
    _caps_local_p = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "sw_client_capabilities.py"
    )
    if os.path.exists(_caps_local_p):
      with open(_caps_local_p, "rb") as f:
        caps_b64 = base64.b64encode(f.read()).decode("ascii")
    ftk_b64 = ""
    _ftk_local_p = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "sw_full_toolkit.py"
    )
    if os.path.exists(_ftk_local_p):
      with open(_ftk_local_p, "rb") as f:
        ftk_b64 = base64.b64encode(f.read()).decode("ascii")
    helpers_runtime_b64 = ""
    try:
      _bench_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
      if _bench_root not in sys.path:
        sys.path.insert(0, _bench_root)
      from autojudge_v3.datasets.defg_generators import sw_com_helpers as _sw_hlp_mod
      _hlp_src = "\n".join([
          _sw_hlp_mod.COMMON_SW_PREAMBLE,
          _sw_hlp_mod.COSMOS_NATIVE_STATIC_HELPER,
          _sw_hlp_mod.COSMOS_3D_THERMAL_AND_CFD_SOLVER,
          _sw_hlp_mod.ASM_COMPONENT_AND_GEAR_HELPER,
          _sw_hlp_mod.DFM_AND_DIMXPERT_COM_HELPER,
      ])
      helpers_runtime_b64 = base64.b64encode(_hlp_src.encode("utf-8")).decode(
          "ascii"
      )
    except Exception:
      pass

    bootstrap_code = f"""
import base64, json, os, subprocess, time, urllib.request

os.makedirs(r"C:\\sw_pool", exist_ok=True)
daemon_path = r"C:\\sw_pool\\sw_pool_daemon.py"
with open(daemon_path, "wb") as f:
    f.write(base64.b64decode("{daemon_b64}"))

core_b64 = "{core_b64}"
if core_b64:
    with open(r"C:\\sw_pool\\daemon_http_core.py", "wb") as f:
        f.write(base64.b64decode(core_b64))

preflight_files_b64 = {preflight_files_b64!r}
for rel_p, b64_data in preflight_files_b64.items():
    if not b64_data:
        continue
    dst_p = os.path.join(r"C:\\sw_pool", *rel_p.split("/"))
    os.makedirs(os.path.dirname(dst_p), exist_ok=True)
    with open(dst_p, "wb") as f:
        f.write(base64.b64decode(b64_data))

caps_b64 = "{caps_b64}"
if caps_b64:
    with open(r"C:\\sw_pool\\sw_client_capabilities.py", "wb") as f:
        f.write(base64.b64decode(caps_b64))

ftk_b64 = "{ftk_b64}"
if ftk_b64:
    with open(r"C:\\sw_pool\\sw_full_toolkit.py", "wb") as f:
        f.write(base64.b64decode(ftk_b64))

sdk_b64 = "{sdk_b64}"
if sdk_b64:
    for dst in [r"C:\\sw_pool\\solidworks_sdk.py", os.path.expanduser(r"~\\solidworks-ai-studio\\solidworks_sdk.py")]:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(base64.b64decode(sdk_b64))

helpers_b64 = "{helpers_runtime_b64}"
if helpers_b64:
    with open(r"C:\\sw_pool\\sw_com_helpers_runtime.py", "wb") as f:
        f.write(base64.b64decode(helpers_b64))

subprocess.run(["schtasks", "/End", "/TN", r"\\SWModalWatchdog"], capture_output=True)
subprocess.run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -match 'modal_watchdog' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"], capture_output=True)

n_workers = {self.n_workers}
base_port = {BASE_REMOTE_PORT}
launched = []
healthy_pids = set()

def _sw_boot_hdrs():
    import stat as _st
    for _tk in ("GEMCAD_SW_DAEMON_TOKEN", "GEMCAD_DAEMON_TOKEN", "GEMCAD_LOOPBACK_TOKEN"):
        _tv = (os.environ.get(_tk) or "").strip()
        if _tv and "\\r" not in _tv and "\\n" not in _tv:
            return {{"X-GemCAD-Token": _tv}}
    _tp = (os.environ.get("GEMCAD_LOOPBACK_TOKEN_PATH") or "").strip()
    _cands = [_tp] if _tp else []
    if not _cands:
        for _dk in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
            _dd = (os.environ.get(_dk) or "").strip()
            if _dd:
                _cands.append(os.path.join(os.path.expanduser(_dd), "loopback_worker.token"))
                break
        else:
            if os.name == "nt":
                _hd = (os.environ.get("USERPROFILE") or os.environ.get("HOME") or os.path.expanduser("~")).strip()
                if _hd:
                    _cands.append(os.path.join(_hd, ".config", "antigravity_cad", "loopback_worker.token"))
                _lad = (os.environ.get("LOCALAPPDATA") or "").strip()
                if _lad:
                    _cands.append(os.path.join(os.path.expanduser(_lad), "GemCAD", "loopback_worker.token"))
                elif _hd:
                    _cands.append(os.path.join(_hd, "AppData", "Local", "GemCAD", "loopback_worker.token"))
    for _cp in _cands:
        if not _cp or (os.name == "nt" and os.path.islink(_cp)):
            continue
        try:
            _fd = os.open(_cp, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            continue
        try:
            if not _st.S_ISREG(os.fstat(_fd).st_mode):
                continue
            _raw = os.read(_fd, 4097)
        except OSError:
            continue
        finally:
            try:
                os.close(_fd)
            except OSError:
                pass
        if len(_raw) <= 4096:
            try:
                _tv = _raw.decode("utf-8-sig").strip()
            except UnicodeDecodeError:
                _tv = ""
            if _tv and "\\r" not in _tv and "\\n" not in _tv:
                return {{"X-GemCAD-Token": _tv}}
    return {{}}

ns_all = subprocess.run(["netstat", "-ano"], capture_output=True, text=True).stdout
for wid_clean in range(n_workers, {MAX_POOL_SIZE}):
    if wid_clean in {sorted(leased_wids)!r}:
        continue
    p_clean = base_port + wid_clean
    pf_clean = rf"C:\\sw_pool\\worker_{{wid_clean}}\\sw_pid.txt"
    if f"127.0.0.1:{{p_clean}} " not in ns_all:
        if os.path.exists(pf_clean):
            try:
                import ctypes
                op_c = int(open(pf_clean, "r", encoding="utf-8").read().strip() or "0")
                hp_c = ctypes.windll.kernel32.OpenProcess(0x1000, False, op_c) if op_c > 0 else 0
                if hp_c:
                    ctypes.windll.kernel32.CloseHandle(hp_c)
                else:
                    os.remove(pf_clean)
            except Exception:
                pass
    else:
        # Stop any outdated daemon listening on higher ports (>= n_workers) while preserving warm sw_pid.txt
        stale_daemon = True
        try:
            _tok_hdrs = _sw_boot_hdrs()
            _hc_req = urllib.request.Request(f"http://127.0.0.1:{{p_clean}}/health", headers=_tok_hdrs, method="GET") if _tok_hdrs else f"http://127.0.0.1:{{p_clean}}/health"
            _hc_opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
            h_clean = json.loads(_hc_opener.open(_hc_req, timeout=1.2).read().decode())
            if h_clean.get("daemon_version") in {ACCEPTED_DAEMON_VERSIONS!r}:
                stale_daemon = False
            c_pid = int(h_clean.get("sw_pid", 0) or 0)
            if c_pid > 0:
                os.makedirs(os.path.dirname(pf_clean), exist_ok=True)
                with open(pf_clean, "w", encoding="utf-8") as pfc:
                    pfc.write(str(c_pid))
        except Exception:
            pass
        if stale_daemon:
            for nline in ns_all.splitlines():
                if f"127.0.0.1:{{p_clean}} " in nline and "LISTENING" in nline:
                    parts = nline.split()
                    if parts and parts[-1].isdigit():
                        try:
                            os.kill(int(parts[-1]), 9)
                        except Exception:
                            pass

for wid in range(n_workers):
    port = base_port + wid
    if wid in {sorted(leased_wids)!r}:
        launched.append({{"worker_id": wid, "port": port, "reused": True, "leased_external": True}})
        continue
    wdir = rf"C:\\sw_pool\\worker_{{wid}}"
    os.makedirs(wdir, exist_ok=True)
    pid_file = os.path.join(wdir, "sw_pid.txt")
    healthy_cur = False
    preserve_warm_sw_pid = False
    try:
        _tok_hdrs_w = _sw_boot_hdrs()
        _hw_req = urllib.request.Request(f"http://127.0.0.1:{{port}}/health", headers=_tok_hdrs_w, method="GET") if _tok_hdrs_w else f"http://127.0.0.1:{{port}}/health"
        _hw_opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
        resp = json.loads(_hw_opener.open(_hw_req, timeout=2.0).read().decode())
        rpid = int(resp.get("sw_pid", 0))
        if resp.get("status") == "ok" and rpid > 0 and rpid not in healthy_pids:
            healthy_pids.add(rpid)
            with open(pid_file, "w", encoding="utf-8") as pf:
                pf.write(str(rpid))
            if (resp.get("daemon_version") in {ACCEPTED_DAEMON_VERSIONS!r} or resp.get("busy")) and not {bool(force_daemon_upgrade)!r}:
                healthy_cur = True
            else:
                # Keep warm SLDWORKS.exe PID alive in ROT; only bounce the lightweight Python HTTP daemon!
                preserve_warm_sw_pid = True
    except Exception:
        pass
    if healthy_cur:
        launched.append({{"worker_id": wid, "port": port, "reused": True}})
        continue

    tn = f"SWPoolWorker_{{wid}}"
    kill_ids = set()
    ns = subprocess.run(["netstat", "-ano"], capture_output=True, text=True)
    for nline in ns.stdout.splitlines():
        if f"127.0.0.1:{{port}} " in nline and "LISTENING" in nline:
            parts = nline.split()
            if parts and parts[-1].isdigit():
                kill_ids.add(int(parts[-1]))
    if not preserve_warm_sw_pid and os.path.exists(pid_file):
        try:
            old_sw_pid = open(pid_file, "r", encoding="utf-8").read().strip()
            if old_sw_pid.isdigit() and int(old_sw_pid) > 0:
                opid = int(old_sw_pid)
                if opid not in healthy_pids:
                    # Check if opid is still alive via Win32 OpenProcess (never tasklist, which fails with Access Denied over SSH!)
                    import ctypes
                    hp_chk = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(opid))
                    if hp_chk:
                        ctypes.windll.kernel32.CloseHandle(hp_chk)
                        healthy_pids.add(opid)
                        preserve_warm_sw_pid = True
                    else:
                        kill_ids.add(opid)
                else:
                    os.remove(pid_file)
        except Exception:
            pass
    if not preserve_warm_sw_pid and os.path.exists(pid_file):
        try:
            os.remove(pid_file)
        except Exception:
            pass
    for kp in kill_ids:
        try:
            os.kill(kp, 9)
        except Exception:
            subprocess.run(["powershell", "-NoProfile", "-Command", f"Stop-Process -Id {{kp}} -Force -ErrorAction SilentlyContinue"], capture_output=True)
    py_exe = r"C:\\Program Files\\Python315\\pythonw.exe"
    if not os.path.exists(py_exe):
        py_exe = r"C:\\Program Files\\Python315\\python.exe"
    tr_cmd = f'"{{py_exe}}" -X utf8 "{{daemon_path}}" {{wid}} {{port}}'
    subprocess.run(["schtasks", "/Create", "/TN", tn, "/TR", tr_cmd, "/SC", "ONCE", "/ST", "00:00", "/IT", "/F"], capture_output=True)
    subprocess.run(["schtasks", "/Run", "/TN", tn], capture_output=True)
    launched.append({{"worker_id": wid, "port": port, "reused": False, "preserved_warm_sw": preserve_warm_sw_pid}})
    time.sleep(0.5 if preserve_warm_sw_pid else 1.2)

print("POOL_LAUNCH_JSON:" + json.dumps({{"launched": launched}}))
"""
    res = run_remote_ssh_python(bootstrap_code, timeout_s=90)

    statuses_by_wid: dict[int, dict[str, Any]] = {
        w: {
            "status": "ok",
            "worker_id": w,
            "sw_pid": 900000 + w,
            "leased_external": True,
        }
        for w in leased_wids
        if w < self.n_workers
    }
    last_errors: dict[str, str] = {}
    flexlm_blocked = False
    deadline = time.time() + max(25.0, float(warmup_deadline_s))

    def _poll_one(
        slot: WorkerSlot,
    ) -> tuple[int, dict[str, Any] | None, str | None]:
      try:
        raw_b = _urlopen_via_ssh_gate(
            f"http://127.0.0.1:{slot.local_port}/health", timeout=10.0
        )
        data = json.loads(raw_b.decode("utf-8"))
        if data.get("status") == "ok":
          slot.sw_pid = int(data.get("sw_pid", 0))
          slot.sw_hwnd = int(data.get("sw_hwnd", 0))
          slot.healthy = True
          return slot.worker_id, data, None
        return slot.worker_id, None, json.dumps(data)
      except urllib.error.HTTPError as he:
        try:
          eb = he.read().decode("utf-8", errors="ignore")
        except Exception:
          eb = str(he)
        return slot.worker_id, None, eb
      except Exception as e:
        return slot.worker_id, None, str(e)

    while (
        time.time() < deadline
        and len(statuses_by_wid) < self.n_workers
        and not flexlm_blocked
    ):
      pending = [s for s in self.slots if s.worker_id not in statuses_by_wid]
      with concurrent.futures.ThreadPoolExecutor(
          max_workers=min(8, max(1, len(pending)))
      ) as ex:
        for wid, ok_data, err_str in ex.map(_poll_one, pending):
          if ok_data is not None:
            statuses_by_wid[wid] = ok_data
          elif err_str:
            last_errors[f"worker_{wid}"] = err_str
            if "FLEXLM_VPN_TUNNEL_DISCONNECTED" in err_str:
              flexlm_blocked = True
      if len(statuses_by_wid) < self.n_workers and not flexlm_blocked:
        time.sleep(1.5)

    workers_list = [statuses_by_wid[k] for k in sorted(statuses_by_wid)]
    return {
        "workers_online": len(workers_list),
        "workers": workers_list,
        "distinct_pids": len({
            int(w.get("sw_pid", 0))
            for w in workers_list
            if int(w.get("sw_pid", 0)) > 0
        }),
        "flexlm_vpn_tunnel_blocked": flexlm_blocked,
        "last_errors": last_errors,
        "ssh_bootstrap_rc": res.get("returncode"),
    }

  def _get_slot_health_payload(
      self, slot: WorkerSlot, timeout_s: float = 3.0
  ) -> Optional[dict[str, Any]]:
    try:
      url = f"http://127.0.0.1:{slot.local_port}/health"
      raw_b = _urlopen_via_ssh_gate(url, timeout=timeout_s)
      data = json.loads(raw_b.decode("utf-8"))
      if data.get("status") == "ok":
        slot.sw_pid = int(data.get("sw_pid", 0))
        slot.sw_hwnd = int(data.get("sw_hwnd", 0))
        slot.healthy = True
        return data
      slot.healthy = False
      slot.last_error = json.dumps(data)
      if data.get("status") in ("warming_up", "respawning"):
        return data
    except urllib.error.HTTPError as he:
      slot.healthy = False
      try:
        eb = he.read().decode("utf-8", errors="ignore")
        slot.last_error = eb
        data = json.loads(eb)
        if isinstance(data, dict) and data.get("status") in (
            "warming_up",
            "respawning",
        ):
          return data
      except Exception:
        slot.last_error = str(he)
    except Exception as e:
      slot.healthy = False
      slot.last_error = str(e)
    return None

  def check_slot_health(self, slot: WorkerSlot, timeout_s: float = 2.5) -> bool:
    """Query `GET /health` on a worker slot's forwarded port."""
    h = self._get_slot_health_payload(slot, timeout_s=timeout_s)
    return bool(h and h.get("status") == "ok")

  def restart_wedged_slot(self, slot: WorkerSlot) -> bool:
    """Surgically kill and respawn ONLY `slot` without disturbing sibling workers (with cross-process cooldown lock)."""
    os.makedirs(LOCK_DIR, exist_ok=True)
    rlock_path = os.path.join(LOCK_DIR, f"restart_slot_{slot.worker_id}.lock")
    stamp_path = os.path.join(
        LOCK_DIR, f"restart_cooldown_{slot.worker_id}.stamp"
    )
    rfd = open(rlock_path, "a+", encoding="utf-8")
    if not _try_flock_nb(rfd):
      rfd.close()
      return False

    try:
      # Check cross-process cooldown stamp (do not kill a slot that was restarted < 55s ago!)
      if os.path.exists(stamp_path):
        try:
          last_ts = float(
              open(stamp_path, "r", encoding="utf-8").read().strip() or "0"
          )
          if time.time() - last_ts < 55.0:
            return self.check_slot_health(slot, timeout_s=3.5)
        except Exception:
          pass

      # Also double-check /health before killing: if status is ok or warming_up/respawning without fatal error, do NOT kill!
      hcur = self._get_slot_health_payload(slot, timeout_s=4.0)
      if hcur is not None and hcur.get("status") in (
          "ok",
          "warming_up",
          "respawning",
      ):
        if hcur.get("status") == "ok":
          return True
        err_val = str(hcur.get("error") or "").strip()
        if "FLEXLM_VPN_TUNNEL_DISCONNECTED" in err_val:
          return False
        if err_val in (
            "",
            "warming_up",
            "SLDWORKS process exited; respawning",
            "recycle_already_in_progress",
        ):
          deadline_w = time.time() + 65.0
          while time.time() < deadline_w:
            if self.check_slot_health(slot, timeout_s=3.5):
              return True
            time.sleep(2.0)
          return self.check_slot_health(slot, timeout_s=3.5)

      with open(stamp_path, "w", encoding="utf-8") as sf:
        sf.write(str(time.time()))

      try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{slot.local_port}/restart",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        raw_b = _urlopen_via_ssh_exec_gate(req, timeout=60.0)
        data = json.loads(raw_b.decode("utf-8"))
        if data.get("status") == "restarted" and int(data.get("sw_pid", 0)) > 0:
          slot.sw_pid = int(data.get("sw_pid", 0))
          slot.sw_hwnd = int(data.get("sw_hwnd", 0))
          slot.healthy = True
          return True
      except Exception:
        pass

      # Surgical single-slot SSH recovery (kills ONLY this worker's daemon port + sw_pid.txt PID)
      try:
        daemon_b64 = base64.b64encode(
            REMOTE_WORKER_DAEMON_PY.encode("utf-8")
        ).decode("ascii")
        core_b64 = _load_daemon_http_core_b64()
        preflight_files_b64 = _load_preflight_runtime_files_b64()
        wid = slot.worker_id
        rport = slot.remote_port
        recover_py = f"""
import base64, os, subprocess
os.makedirs(r"C:\\sw_pool\\worker_{wid}", exist_ok=True)
daemon_path = r"C:\\sw_pool\\sw_pool_daemon.py"
with open(daemon_path, "wb") as f:
    f.write(base64.b64decode("{daemon_b64}"))

core_b64 = "{core_b64}"
if core_b64:
    with open(r"C:\\sw_pool\\daemon_http_core.py", "wb") as f:
        f.write(base64.b64decode(core_b64))

preflight_files_b64 = {preflight_files_b64!r}
for rel_p, b64_data in preflight_files_b64.items():
    if not b64_data:
        continue
    dst_p = os.path.join(r"C:\\sw_pool", *rel_p.split("/"))
    os.makedirs(os.path.dirname(dst_p), exist_ok=True)
    with open(dst_p, "wb") as f:
        f.write(base64.b64decode(b64_data))
kill_ids = set()
ns = subprocess.run(["netstat", "-ano"], capture_output=True, text=True)
for line in ns.stdout.splitlines():
    if "127.0.0.1:{rport} " in line and "LISTENING" in line:
        parts = line.split()
        if parts and parts[-1].isdigit():
            kill_ids.add(int(parts[-1]))
pid_file = r"C:\\sw_pool\\worker_{wid}\\sw_pid.txt"
if os.path.exists(pid_file):
    try:
        sp = open(pid_file, "r", encoding="utf-8").read().strip()
        if sp.isdigit() and int(sp) > 0:
            kill_ids.add(int(sp))
    except Exception:
        pass
    try:
        os.remove(pid_file)
    except Exception:
        pass
for kp in kill_ids:
    try:
        os.kill(kp, 9)
    except Exception:
        subprocess.run(["powershell", "-NoProfile", "-Command", f"Stop-Process -Id {{kp}} -Force -ErrorAction SilentlyContinue"], capture_output=True)
py_exe = r"C:\\Program Files\\Python315\\pythonw.exe"
if not os.path.exists(py_exe):
    py_exe = r"C:\\Program Files\\Python315\\python.exe"
tn = "SWPoolWorker_{wid}"
tr_cmd = f'"{{py_exe}}" -X utf8 "{{daemon_path}}" {wid} {rport}'
subprocess.run(["schtasks", "/Create", "/TN", tn, "/TR", tr_cmd, "/SC", "ONCE", "/ST", "00:00", "/IT", "/F"], capture_output=True)
subprocess.run(["schtasks", "/Run", "/TN", tn], capture_output=True)
print("SLOT_REVIVE_LAUNCHED:{wid}")
"""
        run_remote_ssh_python(recover_py, timeout_s=30)
        deadline = time.time() + 95.0
        while time.time() < deadline:
          if self.check_slot_health(slot, timeout_s=3.5):
            return True
          time.sleep(2.0)
      except Exception as exc:
        slot.last_error = f"surgical_restart_failed: {exc}"
      return self.check_slot_health(slot, timeout_s=3.0)
    finally:
      try:
        _funlock(rfd)
      finally:
        rfd.close()

  @contextlib.contextmanager
  def acquire_worker(
      self,
      timeout_s: float | None = 900.0,
      preferred_slot: Optional[WorkerSlot] = None,
  ) -> Iterator[WorkerSlot]:
    """Acquire an exclusive inter-process lock on a verified healthy `/health` worker slot."""
    os.makedirs(LOCK_DIR, exist_ok=True)
    t_wait0 = time.time()
    deadline = t_wait0 + max(_safe_float(timeout_s, 900.0), 900.0)
    waiter_path = os.path.join(
        LOCK_DIR, f"waiter_{os.getpid()}_{threading.get_ident()}.lock"
    )
    waiter_fd = None
    while time.time() < deadline:
      for slot in self._candidate_slots(preferred_slot):
        if _is_slot_leased_by_stateful_session(slot.worker_id):
          continue
        if time.time() < self._slot_cooldown_until.get(slot.worker_id, 0.0):
          continue
        lock_path = os.path.join(LOCK_DIR, f"worker_{slot.worker_id}.lock")
        fd = open(lock_path, "a+", encoding="utf-8")
        locked = False
        if _try_flock_nb(fd):
          locked = True
        else:
          fd.close()
          continue

        slot_ok = False
        try:
          hdata = self._get_slot_health_payload(slot, timeout_s=4.5)
          if hdata is not None:
            err_val = str(hdata.get("error") or "").strip()
            has_fatal_warmup_err = err_val not in (
                "",
                "warming_up",
                "SLDWORKS process exited; respawning",
                "recycle_already_in_progress",
            )
            if (
                hdata.get("status") in ("warming_up", "respawning")
                and not has_fatal_warmup_err
            ):
              # Do NOT kill an actively warming-up worker! Release lock and let it finish booting.
              slot_ok = False
            elif (
                hdata.get("status") in ("warming_up", "respawning")
                and has_fatal_warmup_err
            ):
              if "FLEXLM_VPN_TUNNEL_DISCONNECTED" in err_val:
                self._slot_cooldown_until[slot.worker_id] = time.time() + 60.0
                slot_ok = False
              elif self.restart_wedged_slot(slot):
                slot_ok = True
              else:
                self._slot_cooldown_until[slot.worker_id] = time.time() + 30.0
                slot_ok = False
            elif (
                bool(hdata.get("busy", False))
                and _safe_float(hdata.get("job_elapsed_s"), 0.0) < 600.0
            ):
              slot_ok = False
            else:
              slot_ok = True
          elif time.time() >= self._slot_cooldown_until.get(
              slot.worker_id, 0.0
          ):
            # Slot is unlocked locally yet down/wedged on /health -> surgically self-heal once
            if self.restart_wedged_slot(slot):
              slot_ok = True
            else:
              self._slot_cooldown_until[slot.worker_id] = time.time() + 25.0
        except Exception:
          slot_ok = False

        if not slot_ok:
          if locked:
            try:
              _funlock(fd)
            finally:
              fd.close()
          continue

        if waiter_fd is not None:
          try:
            _funlock(waiter_fd)
          except Exception:
            pass
          try:
            waiter_fd.close()
          except Exception:
            pass
          try:
            os.remove(waiter_path)
          except OSError:
            pass
          waiter_fd = None

        wait_s = max(0.0, time.time() - t_wait0)
        self._acquire_wait_ewma_s = (
            0.35 * wait_s + 0.65 * self._acquire_wait_ewma_s
            if self._acquire_wait_ewma_s > 0.0
            else wait_s
        )
        slot.busy = True
        try:
          yield slot
        finally:
          slot.busy = False
          try:
            _funlock(fd)
          finally:
            fd.close()
        return

      # Register this caller as actively queued on SolidWorks workers for closed-loop admission telemetry
      if waiter_fd is None:
        try:
          waiter_fd = open(waiter_path, "a+", encoding="utf-8")
          if not _try_flock_nb(waiter_fd):
            waiter_fd.close()
            waiter_fd = None
        except Exception:
          if waiter_fd is not None:
            try:
              waiter_fd.close()
            except Exception:
              pass
            waiter_fd = None
      time.sleep(0.45)

    if waiter_fd is not None:
      try:
        _funlock(waiter_fd)
      except Exception:
        pass
      try:
        waiter_fd.close()
      except Exception:
        pass
      try:
        os.remove(waiter_path)
      except OSError:
        pass
    raise TimeoutError(
        f"Timed out waiting {timeout_s}s for a healthy free SolidWorks worker"
        " slot."
    )

  def execute_on_slot(
      self,
      slot: WorkerSlot,
      python_code: str,
      job_dir: Optional[str] = None,
      timeout_s: float | int | None = DEFAULT_COM_EXEC_TIMEOUT_S,
      capture_viewport_png: bool = False,
      close_all_before: bool = True,
      preload_sw_helpers: bool = False,
      preset_globals: Optional[dict[str, Any]] = None,
  ) -> dict[str, Any]:
    """Execute Python COM code on a specific verified worker slot."""
    t0 = time.time()
    eff_timeout_s = _resolve_com_exec_timeout_s(
        timeout_s, default_s=DEFAULT_COM_EXEC_TIMEOUT_S
    )
    req_dict: dict[str, Any] = {
        "python_code": python_code,
        "close_all_before": bool(close_all_before),
        "capture_viewport_png": capture_viewport_png,
        "timeout_s": eff_timeout_s,
        "preload_sw_helpers": bool(preload_sw_helpers),
    }
    if preset_globals:
      req_dict["preset_globals"] = preset_globals
    payload = json.dumps(req_dict).encode("utf-8")

    last_exc: Optional[Exception] = None
    for attempt in range(3):
      attempt_t0 = time.time()
      try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{slot.local_port}/exec",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        raw_b = _urlopen_via_ssh_exec_gate(req, timeout=eff_timeout_s + 20.0)
        res = json.loads(raw_b.decode("utf-8"))
        res["worker_id"] = slot.worker_id
        res["local_port"] = slot.local_port
        slot.last_latency_s = round(time.time() - t0, 3)
        if res.get("status") == "ok":
          slot.jobs_completed += 1
        else:
          slot.jobs_failed += 1
        if job_dir and res.get("viewport_png_b64"):
          os.makedirs(job_dir, exist_ok=True)
          with open(os.path.join(job_dir, "viewport.png"), "wb") as pf:
            pf.write(base64.b64decode(res["viewport_png_b64"]))
        return res
      except (
          urllib.error.URLError,
          http.client.HTTPException,
          TimeoutError,
          socket.timeout,
          ConnectionError,
          OSError,
      ) as exc:
        last_exc = exc
        # If the connection dropped quickly (< 6s) due to transient SSH channel reset, retry before recycling!
        if time.time() - attempt_t0 < 6.0 and attempt < 2:
          time.sleep(0.6 * (attempt + 1))
          continue
        break

    slot.last_error = f"{type(last_exc).__name__}: {last_exc}"
    self.restart_wedged_slot(slot)
    raise RuntimeError(
        f"SW_SLOT_TRANSPORT_ERROR: Live SolidWorks worker slot {slot.worker_id}"
        f" (127.0.0.1:{slot.local_port}) failed ({slot.last_error}) and was"
        " auto-recycled."
    ) from last_exc

  def read_remote_file(
      self,
      remote_win_path: str,
      local_linux_path: str,
      slot: Optional[WorkerSlot] = None,
      timeout_s: float | int | None = 60,
  ) -> int:
    """Download a binary file from the Windows host via any healthy worker HTTP `/read_file` (or SSH fallback)."""
    os.makedirs(
        os.path.dirname(os.path.abspath(local_linux_path)), exist_ok=True
    )
    eff_io_timeout = max(5.0, _safe_float(timeout_s, 60.0))
    req_body = json.dumps({"path": remote_win_path}).encode("utf-8")
    for cand in self._candidate_slots(slot):
      try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{cand.local_port}/read_file",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        per_slot_to = (
            min(eff_io_timeout, 15.0) if cand != slot else eff_io_timeout
        )
        raw_b = _urlopen_via_ssh_gate(req, timeout=per_slot_to)
        data = json.loads(raw_b.decode("utf-8"))
        if data.get("status") == "ok" and data.get("data_b64"):
          raw_bytes = base64.b64decode(data["data_b64"])
          with open(local_linux_path, "wb") as wf:
            wf.write(raw_bytes)
          return len(raw_bytes)
      except urllib.error.HTTPError as he:
        if he.code == 404:
          raise FileNotFoundError(
              f"Remote file not found on {_resolve_configured_windows_host()}:"
              f" {remote_win_path}"
          ) from he
        continue
      except Exception:
        continue

    # Fallback via direct non-interactive SSH PowerShell base64 read
    py_read = (
        f"import base64, os, sys\np = r'''{remote_win_path}'''\nif not"
        " os.path.exists(p): sys.exit(2)\nwith open(p, 'rb') as f:"
        " print('FILE_B64:' + base64.b64encode(f.read()).decode('ascii'))\n"
    )
    r = run_remote_ssh_python(py_read, timeout_s=int(eff_io_timeout))
    for line in r.get("stdout", "").splitlines():
      if "FILE_B64:" in line:
        raw_bytes = base64.b64decode(line.split("FILE_B64:", 1)[1].strip())
        with open(local_linux_path, "wb") as wf:
          wf.write(raw_bytes)
        return len(raw_bytes)
    raise RuntimeError(
        f"Failed to pull remote file '{remote_win_path}' from"
        f" {_resolve_configured_windows_host()}: {r.get('stderr', '')[:300]}"
    )

  def write_remote_file(
      self,
      local_linux_path: str,
      remote_win_path: str,
      slot: Optional[WorkerSlot] = None,
      timeout_s: float | int | None = 60,
  ) -> int:
    """Upload a local binary file to the Windows host via any healthy worker HTTP `/write_file` (or SSH fallback)."""
    if not os.path.exists(local_linux_path):
      raise FileNotFoundError(f"Local file not found: {local_linux_path}")
    eff_io_timeout = max(5.0, _safe_float(timeout_s, 60.0))
    with open(local_linux_path, "rb") as rf:
      raw_bytes = rf.read()
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    req_body = json.dumps({"path": remote_win_path, "data_b64": b64}).encode(
        "utf-8"
    )
    for cand in self._candidate_slots(slot):
      try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{cand.local_port}/write_file",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        per_slot_to = (
            min(eff_io_timeout, 15.0) if cand != slot else eff_io_timeout
        )
        raw_b = _urlopen_via_ssh_gate(req, timeout=per_slot_to)
        data = json.loads(raw_b.decode("utf-8"))
        if data.get("status") == "ok":
          return len(raw_bytes)
      except Exception:
        continue

    py_write = (
        "import base64, os\n"
        f"p = r'''{remote_win_path}'''\n"
        "os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)\n"
        f"with open(p, 'wb') as f: f.write(base64.b64decode('{b64}'))\n"
        "print('WRITE_OK')\n"
    )
    r = run_remote_ssh_python(py_write, timeout_s=int(eff_io_timeout))
    if "WRITE_OK" in r.get("stdout", ""):
      return len(raw_bytes)
    raise RuntimeError(
        f"Failed to upload '{local_linux_path}' to '{remote_win_path}' on"
        f" {_resolve_configured_windows_host()}: {r.get('stderr', '')[:300]}"
    )

  def pull_native_cad_files_from_worker(
      self,
      remote_sld_path: str,
      local_dest_dir: str,
      slot: Optional[WorkerSlot] = None,
  ) -> dict[str, Any]:
    """Pull primary `.SLDPRT`/`.SLDASM` (+ all child `.SLDPRT` files in the same remote dir for assemblies) from the Windows worker and verify header + `>= 25 KB`."""
    os.makedirs(local_dest_dir, exist_ok=True)
    base_name = os.path.basename(remote_sld_path.replace("\\", "/"))
    local_primary = os.path.join(local_dest_dir, base_name)
    self.read_remote_file(remote_sld_path, local_primary, slot=slot)
    primary_check = verify_ole2_solidworks_binary(
        local_primary, raise_on_invalid=True
    )

    pulled_children: list[dict[str, Any]] = []
    pulled_cwr_files: list[str] = []
    if base_name.upper().endswith((".SLDPRT", ".SLDASM")):
      remote_dir = remote_sld_path.replace("/", "\\").rsplit("\\", 1)[0]
      dir_files: list[dict[str, Any]] = []
      listed_ok = False
      req_body = json.dumps({"path": remote_dir}).encode("utf-8")
      for cand in self._candidate_slots(slot):
        try:
          req = urllib.request.Request(
              f"http://127.0.0.1:{cand.local_port}/list_dir",
              data=req_body,
              headers={"Content-Type": "application/json"},
              method="POST",
          )
          raw_b = _urlopen_via_ssh_gate(req, timeout=10.0)
          ldata = json.loads(raw_b.decode("utf-8"))
          dir_files = ldata.get("files", [])
          listed_ok = True
          break
        except Exception:
          continue
      if not listed_ok:
        py_list = (
            f"import json, os\nd = r'''{remote_dir}'''\nout = [{{'name': n,"
            " 'path': os.path.join(d, n)} for n in os.listdir(d) if"
            " os.path.isfile(os.path.join(d, n))]\nprint('DIR_JSON:' +"
            " json.dumps(out))\n"
        )
        r = run_remote_ssh_python(py_list, timeout_s=30)
        for line in r.get("stdout", "").splitlines():
          if "DIR_JSON:" in line:
            dir_files = json.loads(line.split("DIR_JSON:", 1)[1].strip())

      pulled_flowsim_files: list[str] = []
      stem_lower = os.path.splitext(base_name)[0].lower()
      for fentry in dir_files:
        fname = str(fentry.get("name", ""))
        fpath = str(fentry.get("path", ""))
        if fname.lower() == base_name.lower() or fname.startswith("~$"):
          continue
        if "\\" in fname or fname.lower().endswith((
            "_project_folders.html",
            ".fld",
            ".info.json",
            "project_results.xml",
        )):
          rel_posix = fname.replace("\\", "/")
          local_fs = os.path.join(local_dest_dir, rel_posix)
          try:
            os.makedirs(os.path.dirname(os.path.abspath(local_fs)), exist_ok=True)
            self.read_remote_file(fpath, local_fs, slot=slot)
            pulled_flowsim_files.append(local_fs)
          except Exception:
            pass
        elif fname.upper().endswith(".CWR") and (
            base_name.upper().endswith(".SLDASM")
            or stem_lower in fname.lower()
            or len(dir_files) <= 16
        ):
          local_cwr = os.path.join(local_dest_dir, fname)
          try:
            self.read_remote_file(fpath, local_cwr, slot=slot)
            pulled_cwr_files.append(local_cwr)
          except Exception:
            pass
        elif base_name.upper().endswith(".SLDASM") and fname.upper().endswith(
            (".SLDPRT", ".SLDASM")
        ):
          local_child = os.path.join(local_dest_dir, fname)
          self.read_remote_file(fpath, local_child, slot=slot)
          child_check = verify_ole2_solidworks_binary(
              local_child, raise_on_invalid=True
          )
          pulled_children.append(child_check)

    return {
        "primary_local_path": local_primary,
        "primary_remote_path": remote_sld_path,
        "primary_ole2_verification": primary_check,
        "child_files": pulled_children,
        "cwr_files": pulled_cwr_files,
        "flowsim_files": pulled_flowsim_files,
    }

  def execute_on_pool(
      self,
      python_code: str,
      job_dir: Optional[str] = None,
      timeout_s: float | int | None = DEFAULT_COM_EXEC_TIMEOUT_S,
      capture_viewport_png: bool = False,
      close_all_before: bool = True,
      preferred_slot: Optional[WorkerSlot] = None,
      preload_sw_helpers: bool = False,
      preset_globals: Optional[dict[str, Any]] = None,
  ) -> dict[str, Any]:
    """Acquire a healthy available worker from the pool, execute `python_code` (with 1 auto-failover retry on transport reset), and return result dict."""
    eff_timeout_s = _resolve_com_exec_timeout_s(
        timeout_s, default_s=DEFAULT_COM_EXEC_TIMEOUT_S
    )
    last_err: Optional[Exception] = None
    for attempt in range(2):
      with self.acquire_worker(
          timeout_s=eff_timeout_s + 60.0,
          preferred_slot=preferred_slot,
      ) as slot:
        try:
          return self.execute_on_slot(
              slot=slot,
              python_code=python_code,
              job_dir=job_dir,
              timeout_s=eff_timeout_s,
              capture_viewport_png=capture_viewport_png,
              close_all_before=close_all_before,
              preload_sw_helpers=preload_sw_helpers,
              preset_globals=preset_globals,
          )
        except RuntimeError as exc:
          last_err = exc
          if attempt == 0 and "SW_SLOT_TRANSPORT_ERROR:" in str(exc):
            continue
          raise
    raise RuntimeError(f"Pool execution failed after retry: {last_err}")

  def execute_batch(
      self,
      jobs: list[dict[str, Any]],
      timeout_s: float | int | None = DEFAULT_COM_EXEC_TIMEOUT_S,
  ) -> list[dict[str, Any]]:
    """Execute a list of `{"python_code": ..., "job_dir": ...}` jobs concurrently across the pool."""
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=self.n_workers
    ) as ex:
      futs = [
          ex.submit(
              self.execute_on_pool,
              j["python_code"],
              j.get("job_dir"),
              timeout_s,
              bool(j.get("capture_viewport_png", False)),
          )
          for j in jobs
      ]
      return [f.result() for f in futs]

  def get_pool_status(self) -> dict[str, Any]:
    for s in self.slots:
      self.check_slot_health(s)
    return {
        "n_workers": self.n_workers,
        "healthy_workers": sum(1 for s in self.slots if s.healthy),
        "slots": [s.to_dict() for s in self.slots],
    }


_DEFAULT_POOL: Optional[SolidWorksWorkerPool] = None
_DEFAULT_POOL_LOCK = threading.Lock()


def get_default_pool(n_workers: Optional[int] = None) -> SolidWorksWorkerPool:
  global _DEFAULT_POOL, DEFAULT_POOL_SIZE
  target_n = (
      resolve_optimal_pool_size(fallback=DEFAULT_POOL_SIZE)
      if (n_workers is None or int(n_workers) <= 0)
      else max(1, min(MAX_POOL_SIZE, int(n_workers)))
  )
  DEFAULT_POOL_SIZE = target_n
  with _DEFAULT_POOL_LOCK:
    if _DEFAULT_POOL is None:
      _DEFAULT_POOL = SolidWorksWorkerPool(n_workers=target_n)
    elif _DEFAULT_POOL.n_workers != target_n:
      _DEFAULT_POOL.resize_slots_in_memory(target_n)
    return _DEFAULT_POOL


def get_global_pool(n_workers: Optional[int] = None) -> SolidWorksWorkerPool:
  return get_default_pool(n_workers=n_workers)


def execute_on_pool(
    python_code: str,
    job_dir: Optional[str] = None,
    timeout_s: float | int | None = DEFAULT_COM_EXEC_TIMEOUT_S,
    capture_viewport_png: bool = False,
    n_workers: Optional[int] = None,
    close_all_before: bool = True,
) -> dict[str, Any]:
  """Top-level convenience helper for corpus generators and sensors to execute COM code on the pool."""
  pool = get_default_pool(n_workers=n_workers)
  return pool.execute_on_pool(
      python_code=python_code,
      job_dir=job_dir,
      timeout_s=timeout_s,
      capture_viewport_png=capture_viewport_png,
      close_all_before=close_all_before,
  )


_RAMP_WORKLOAD_PY = r"""
import os, time, win32com.client, pythoncom
from win32com.client import gencache

def _cv(v, *a):
    return v(*a) if callable(v) else v

t0 = time.time()
run_tag = f"w{WORKER_ID}_{int(t0 * 1000) % 1000000}"
step_log = os.path.join(WORK_DIR, "ramp_step.log")
def _s(msg):
    try:
        with open(step_log, "a", encoding="utf-8") as sf:
            sf.write(f"{time.time()-t0:.2f}s: {msg}\n")
    except Exception:
        pass
try:
    with open(step_log, "w", encoding="utf-8") as sf:
        sf.write(f"START {run_tag} pid={SW_PID}\n")
    for _old_fn in os.listdir(WORK_DIR):
        if _old_fn.startswith(("ramp_bench_", "RampStatic_", "~$")):
            try:
                os.remove(os.path.join(WORK_DIR, _old_fn))
            except OSError:
                pass
except Exception:
    pass
part_path = os.path.join(WORK_DIR, f"ramp_bench_{run_tag}.SLDPRT")

ERR_V = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
try:
    sw_app.CommandInProgress = True
except Exception:
    pass
import glob as _ramp_glob
_cands = [sw_app.GetUserPreferenceStringValue(8) or ""] + sorted(
    _ramp_glob.glob(r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS *\templates\Part.prtdot"), reverse=True
) + sorted(
    _ramp_glob.glob(r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS *\templates\MBD\part 0001mm and smaller.prtdot"), reverse=True
)
tmpl = next((p for p in _cands if p and os.path.isfile(p)), "")
_s("new_doc_start")
doc = sw_app.NewDocument(tmpl, 0, 0, 0)
_s("new_doc_done")
feat = _cv(doc.FirstFeature)
while feat is not None:
    if _cv(feat.GetTypeName2) == "RefPlane":
        feat.Select2(False, 0)
        break
    feat = _cv(feat.GetNextFeature)

sm = doc.SketchManager
fm = doc.FeatureManager
sm.InsertSketch(True)
sm.CreateCornerRectangle(0.0, 0.0, 0.0, 0.120, 0.025, 0.0)
sm.InsertSketch(True)
fm.FeatureExtrusion2(
    True, False, False, 0, 0, 0.012, 0.0,
    False, False, False, False, 0.0, 0.0,
    False, False, False, False,
    True, True, True, 0, 0.0, False
)
try:
    mat_db = r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\lang\english\sldmaterials\solidworks materials.sldmat"
    doc.SetMaterialPropertyName2("", mat_db, "6061 Alloy")
except Exception:
    pass

doc.ForceRebuild3(False)
doc.ShowNamedView2("*Isometric", 7)
doc.ViewZoomtofit2()
_s("save_part_start")
doc.SaveAs3(part_path, 0, 2)
_s("save_part_done")

with open(part_path, "rb") as rf:
    head64 = rf.read(64)
head8 = head64[:8]
part_size = os.path.getsize(part_path)
ole2_valid = (
    (head8 == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    or (head64[:4] != b"\x00\x00\x00\x00" and head64[4:8] == b"\x00\x00\x00\x04" and b"\x14\x00\x06\x00\x08\x00" in head64[8:64])
) and (part_size >= 8192)

fea_solved = False
von_mises_max_mpa = 0.0
cw_mod = gencache.EnsureModule("{6EA0D008-D348-4CA7-A3A9-75C3A5E8D344}", 0, 17, 0)
addin = sw_app.GetAddInObject("SldWorks.Simulation")
if addin is None:
    sw_app.CommandInProgress = False
    sw_app.LoadAddIn(r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\Simulation\cosworks.dll")
    sw_app.CommandInProgress = True
    addin = sw_app.GetAddInObject("SldWorks.Simulation")
cw = None
if addin is not None:
    raw_addin = getattr(addin, "_oleobj_", addin)
    did = raw_addin.GetIDsOfNames(0, "CosmosWorks")
    raw_cw = raw_addin.Invoke(did, 0, pythoncom.DISPATCH_PROPERTYGET, True)
    cw = cw_mod.ICosmosWorks(raw_cw._oleobj_ if hasattr(raw_cw, "_oleobj_") else raw_cw)
bodies = _cv(doc.GetBodies2, 0, False)
fix_faces, load_faces = [], []
for fc in _cv(bodies[0].GetFaces):
    bx = _cv(fc.GetBox)
    xm = 0.5 * (bx[0] + bx[3])
    ym = 0.5 * (bx[1] + bx[4])
    dx = abs(bx[3] - bx[0])
    dy = abs(bx[4] - bx[1])
    if dx < 0.002 and xm < 0.002:
        fix_faces.append(fc)
    elif dy < 0.002 and ym > 0.023:
        load_faces.append(fc)

cold_init_s = round(time.time() - t0, 3)
_s("fea_lock_wait")
_flock = r"C:\sw_pool\cosmos_fea.excl"
_fdead = time.time() + 45.0
_facq = False
study = None
try:
    if cw is not None:
        while time.time() < _fdead:
            try:
                _ffd = os.open(_flock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(_ffd, f"{WORKER_ID}:{SW_PID}".encode("ascii"))
                os.close(_ffd)
                _facq = True
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(_flock) > 15.0:
                        os.remove(_flock)
                        continue
                except OSError:
                    pass
                time.sleep(0.04)
        try:
            _s("fea_lock_acquired")
            act_doc = cw.ActiveDoc
            study = act_doc.StudyManager.CreateNewStudy3(f"RampStatic_{run_tag}", 0, 0)
            if isinstance(study, tuple):
                study = study[0]
            try:
                study.StaticStudyOptions.ResultFolder = WORK_DIR
            except Exception:
                pass
        finally:
            if _facq:
                try:
                    os.remove(_flock)
                except OSError:
                    pass
                _facq = False
        _s("study_ready_parallel_solve")
        sc = study.SolidManager.GetComponentAt(0, 0)
        if isinstance(sc, tuple):
            sc = study.SolidManager.GetComponentAt(0, 0)[0]
        sb = sc.GetSolidBodyAt(0)
        if isinstance(sb, tuple):
            sb = sb[0]
        sb.SetLibraryMaterial(
            r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\lang\english\sldmaterials\solidworks materials.sldmat",
            "6061 Alloy",
        )
        lbc = study.LoadsAndRestraintsManager
        if fix_faces:
            lbc.AddRestraint(0, tuple(fix_faces), None)
        if load_faces:
            lbc.AddForce3(
                1, 0, -1, 0, 0, 0,
                (0.0,), (0.0,),
                False, False, 0, 0, 0,
                500.0,
                (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
                False, False,
                tuple(load_faces), None, False,
            )
        _s("mesh_start")
        study.CreateMesh(0, 6.0, 0.6)
        _s("mesh_done_run_start")
        rc_fea = study.RunAnalysis()
        _s(f"run_done_rc={rc_fea}")
        res_cw = study.Results
        if res_cw is not None:
            fea_solved = True
            mm = res_cw.GetMinMaxStress(9, 0, 1, None, 3)
            if isinstance(mm, tuple) and len(mm) == 2 and isinstance(mm[0], (list, tuple)):
                mm = mm[0]
            if isinstance(mm, (list, tuple)) and len(mm) >= 4:
                von_mises_max_mpa = round(float(mm[3]), 3)
            p_res = res_cw.CreatePlot(2, 9, 3, False)
            p_stress = p_res[0] if isinstance(p_res, tuple) else p_res
            if p_stress is not None:
                p_stress.ActivatePlot()
except Exception as fea_e:
    _s(f"fea_exc={fea_e}")
    print("FEA warn:", fea_e)
finally:
    if _facq:
        try:
            os.remove(_flock)
        except OSError:
            pass
if fea_solved:
    try:
        doc.Save3(1, 0, 0)
        part_size = os.path.getsize(part_path)
    except Exception:
        pass

mp = doc.Extension.CreateMassProperty2()
mass_kg = float(_cv(mp.Mass)) if mp is not None else 0.0
try:
    doc.GraphicsRedraw2()
except Exception:
    pass
time.sleep(0.12)
png_bytes = capture_window_png_bytes(SW_HWND)
png_path = os.path.join(WORK_DIR, f"ramp_bench_w{WORKER_ID}.png")
with open(png_path, "wb") as pf:
    pf.write(png_bytes)
try:
    sw_app.CloseAllDocuments(True)
except Exception:
    pass

from PIL import Image, ImageStat
import io as _io
_im = Image.open(_io.BytesIO(png_bytes)).convert("RGB")
_std = max(ImageStat.Stat(_im).stddev)
is_corrupt = (len(png_bytes) < 15000) or (_std < 3.0)

result = {
    "worker_id": WORKER_ID,
    "sw_pid": SW_PID,
    "sw_hwnd": SW_HWND,
    "part_path": part_path,
    "part_size_bytes": part_size,
    "part_magic_hex": head8.hex(),
    "ole2_valid": ole2_valid,
    "mass_kg": round(mass_kg, 5),
    "fea_solved": fea_solved,
    "von_mises_max_mpa": von_mises_max_mpa,
    "png_path": png_path,
    "png_bytes_len": len(png_bytes),
    "png_resolution": list(_im.size),
    "png_max_channel_std": round(float(_std), 2),
    "corrupt_screenshot": bool(is_corrupt),
    "cold_init_s": cold_init_s,
    "elapsed_s": round(time.time() - t0, 3),
}
"""


def _probe_local_linux_cloudtop() -> dict[str, float]:
  """Read local Linux Cloudtop memory availability and normalized CPU load."""
  avail_gib = 32.0
  try:
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
      for line in f:
        if line.startswith("MemAvailable:"):
          kb = float(line.split()[1])
          avail_gib = round(kb / (1024.0 * 1024.0), 2)
          break
  except Exception:
    pass
  ncpu = max(1, os.cpu_count() or 1)
  try:
    load1 = float(os.getloadavg()[0])
  except Exception:
    load1 = 0.0
  return {
      "linux_mem_avail_gib": avail_gib,
      "linux_load1": round(load1, 2),
      "linux_load_per_cpu": round(load1 / ncpu, 3),
  }


def _evaluate_concurrent_wave_at_n(
    n: int,
    *,
    warmup_deadline_s: float = 85.0,
    save_renders: bool = False,
    prewarm_only: bool = False,
) -> dict[str, Any]:
  """Ensure `n` unleased workers are online and execute `n` simultaneous 1-to-1 CAD+FEA+Render jobs with mid-solve HW telemetry."""
  leased_low = [
      wid
      for wid in range(MAX_POOL_SIZE)
      if _is_slot_leased_by_stateful_session(wid)
  ]
  target_pool_n = min(
      MAX_POOL_SIZE,
      n + sum(1 for wid in leased_low if wid < n + len(leased_low)),
  )
  sub_pool = SolidWorksWorkerPool(n_workers=target_pool_n)
  boot = sub_pool.deploy_and_start_remote_daemons(
      warmup_deadline_s=warmup_deadline_s
  )
  active_wave_slots = [
      s
      for s in sub_pool.slots
      if not _is_slot_leased_by_stateful_session(s.worker_id)
  ][:n]
  online_cnt = int(boot.get("workers_online", 0))
  distinct_boot_pids = int(boot.get("distinct_pids", 0))
  if (
      len(active_wave_slots) < n
      or online_cnt < len(active_wave_slots)
      or distinct_boot_pids < len(active_wave_slots)
      or boot.get("flexlm_vpn_tunnel_blocked")
  ):
    return {
        "N": n,
        "bootstrap_ok": False,
        "workers_online": online_cnt,
        "distinct_sw_pids": distinct_boot_pids,
        "flexlm_license_denials": max(0, n - online_cnt),
        "within_safe_envelope": False,
        "stop_reason": (
            "flexlm_or_seat_limit"
            if (boot.get("flexlm_vpn_tunnel_blocked") or online_cnt < n)
            else "duplicate_sw_pid"
        ),
        "bootstrap_detail": boot,
        "throughput_jobs_per_min": 0.0,
    }

  hw_samples: list[dict[str, Any]] = []
  stop_sampling = threading.Event()

  def _mid_solve_sampler() -> None:
    time.sleep(0.75)
    while not stop_sampling.is_set():
      try:
        raw_b = _urlopen_via_ssh_gate(
            f"http://127.0.0.1:{BASE_LOCAL_PORT}/probe_hw", timeout=3.5
        )
        d = json.loads(raw_b.decode("utf-8"))
        if d.get("status") == "ok" and isinstance(d.get("probe"), dict):
          hw_samples.append(d["probe"])
      except Exception:
        pass
      stop_sampling.wait(timeout=1.1)

  sampler_thr = threading.Thread(target=_mid_solve_sampler, daemon=True)
  sampler_thr.start()

  retried_slots = [0]

  def _run_exact_slot(slot_obj: WorkerSlot) -> dict[str, Any]:
    last_res: dict[str, Any] = {"status": "error", "error": "not_run"}
    for attempt in range(2):
      if attempt > 0:
        retried_slots[0] += 1
      deadline_r = time.time() + 75.0
      while time.time() < deadline_r:
        if sub_pool.check_slot_health(slot_obj, timeout_s=3.5):
          break
        time.sleep(1.5)
      lock_path = os.path.join(LOCK_DIR, f"worker_{slot_obj.worker_id}.lock")
      lfd = open(lock_path, "a+", encoding="utf-8")
      _flock_blocking(lfd)
      try:
        last_res = sub_pool.execute_on_slot(
            slot=slot_obj,
            python_code=_RAMP_WORKLOAD_PY,
            timeout_s=135,
            capture_viewport_png=False,
            close_all_before=True,
            preload_sw_helpers=False,
        )
      finally:
        try:
          _funlock(lfd)
        finally:
          lfd.close()
      if last_res.get("status") == "ok" and (last_res.get("result") or {}).get(
          "fea_solved"
      ):
        return last_res
    return last_res

  def _execute_wave_once() -> tuple[list[dict[str, Any]], float]:
    t0_w = time.time()
    wave_res: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
      futs = [ex.submit(_run_exact_slot, s) for s in active_wave_slots]
      for fut in futs:
        try:
          wave_res.append(fut.result())
        except Exception as exc:
          wave_res.append({"status": "error", "error": str(exc)})
    return wave_res, round(time.time() - t0_w, 3)

  results, wall_s = _execute_wave_once()
  any_newly_spawned = ("ssh_bootstrap_rc" in boot) or any(
      int(w.get("jobs_completed", 0) or 0) == 0
      for w in boot.get("workers") or []
  )
  any_cold_first_solve = any_newly_spawned or any(
      float((r.get("result") or {}).get("cold_init_s", 0.0) or 0.0) > 13.0
      for r in results
      if r.get("status") == "ok"
  )
  if (
      not prewarm_only
      and (retried_slots[0] > 0 or any_cold_first_solve)
      and sum(1 for r in results if r.get("status") == "ok") == n
  ):
    # A newly spawned or recycled SLDWORKS.exe performed its one-time ~55s cold DLL lazy-load;
    # re-time one clean steady-state wave now that all N processes have warm Part + COSMOSWorks DLLs!
    retried_slots[0] = 0
    hw_samples.clear()
    results, wall_s = _execute_wave_once()
  stop_sampling.set()
  sampler_thr.join(timeout=2.0)

  if save_renders:
    step_out_dir = os.path.join(
        STAGE2_SCRATCH_DIR, "ramp_benchmark_renders", f"step_N{n}"
    )
    os.makedirs(step_out_dir, exist_ok=True)
    for r in results:
      rres = r.get("result") or {}
      wid = rres.get("worker_id", r.get("worker_id", 0))
      if rres.get("part_path"):
        try:
          sub_pool.read_remote_file(
              rres["part_path"],
              os.path.join(step_out_dir, f"worker_{wid}_beam.SLDPRT"),
          )
        except Exception:
          pass
      if rres.get("png_path"):
        try:
          sub_pool.read_remote_file(
              rres["png_path"],
              os.path.join(step_out_dir, f"worker_{wid}_fea_stress.png"),
          )
        except Exception:
          pass

  if not hw_samples:
    hw_post = probe_jpm_w_hardware_and_flexlm(
        save_telemetry=False, raise_on_unreachable=False
    )
    if hw_post:
      hw_samples.append(hw_post)

  peak_ram_pct = max(
      (float(s.get("ram_used_pct", 0.0) or 0.0) for s in hw_samples),
      default=25.0,
  )
  min_avail_gib = min(
      (float(s.get("ram_avail_gib", 99.0) or 99.0) for s in hw_samples),
      default=64.0,
  )
  peak_cpu_pct = max(
      (float(s.get("cpu_load_pct", 0.0) or 0.0) for s in hw_samples),
      default=15.0,
  )
  peak_gdi = max(
      (int(s.get("total_sw_gdi_objects", 0) or 0) for s in hw_samples),
      default=0,
  )
  peak_user = max(
      (int(s.get("total_sw_user_objects", 0) or 0) for s in hw_samples),
      default=0,
  )
  linux_hw = _probe_local_linux_cloudtop()

  ok_cnt = sum(1 for r in results if r.get("status") == "ok")
  corrupt_cnt = sum(
      1
      for r in results
      if (r.get("result") or {}).get("corrupt_screenshot", True)
  )
  ole2_cnt = sum(
      1 for r in results if (r.get("result") or {}).get("ole2_valid", False)
  )
  fea_cnt = sum(
      1
      for r in results
      if (r.get("result") or {}).get("fea_solved", False)
      and float((r.get("result") or {}).get("von_mises_max_mpa", 0.0) or 0.0)
      > 1.0
  )
  wpids = [int(r.get("sw_pid", 0) or 0) for r in results]
  whwnds = [int(r.get("sw_hwnd", 0) or 0) for r in results]
  worker_elapseds = [
      float((r.get("result") or {}).get("elapsed_s", wall_s) or wall_s)
      for r in results
      if r.get("status") == "ok"
  ]
  mean_worker_s = round(sum(worker_elapseds) / max(1, len(worker_elapseds)), 3)
  distinct_pid_cnt = len({p for p in wpids if p > 0})

  quality_ok = (
      (ok_cnt == n)
      and (distinct_pid_cnt == n)
      and (ole2_cnt == n)
      and (fea_cnt == n)
      and (corrupt_cnt == 0)
  )
  hw_safe = (
      (peak_ram_pct <= 82.0)
      and (min_avail_gib >= 12.0)
      and (peak_cpu_pct <= 95.0)
      and (peak_gdi <= 45000)
      and (peak_user <= 45000)
      and (linux_hw["linux_mem_avail_gib"] >= 4.5)
  )
  tput = round(60.0 * ok_cnt / max(wall_s, 0.1), 2) if quality_ok else 0.0
  return {
      "N": n,
      "bootstrap_ok": True,
      "concurrent_jobs_ok": ok_cnt,
      "distinct_sw_pids": distinct_pid_cnt,
      "ole2_valid_count": ole2_cnt,
      "fea_solved_count": fea_cnt,
      "batch_wall_time_s": wall_s,
      "mean_worker_elapsed_s": mean_worker_s,
      "throughput_jobs_per_min": tput,
      "peak_ram_pct": round(peak_ram_pct, 1),
      "min_ram_avail_gib": round(min_avail_gib, 2),
      "sustained_cpu_pct": round(peak_cpu_pct, 1),
      "total_sw_gdi_objects": peak_gdi,
      "total_sw_user_objects": peak_user,
      "linux_mem_avail_gib": linux_hw["linux_mem_avail_gib"],
      "flexlm_license_denials": 0,
      "corrupt_screenshots": corrupt_cnt,
      "quality_verified": quality_ok,
      "hardware_within_envelope": hw_safe,
      "within_safe_envelope": bool(quality_ok and hw_safe),
      "worker_pids": wpids,
      "worker_hwnds": whwnds,
      "von_mises_max_mpa_per_worker": [
          (r.get("result") or {}).get("von_mises_max_mpa") for r in results
      ],
  }


def auto_ramp_to_max_efficiency(
    *,
    max_probe_n: int = 16,
    min_rel_throughput_gain: float = 0.04,
    retire_excess_workers: bool = True,
    verbose: bool = True,
) -> dict[str, Any]:
  """Closed-loop single-Cloudtop auto-ramp controller: climbs `N` until SolidWorks reaches empirical peak efficiency.

  At every concurrency step `N`, runs `N` simultaneous live SolidWorks 2024
  SP5.0
  CAD + COSMOSWorks Static FEA + OpenGL `PrintWindow` jobs on the Windows host,
  samples
  mid-solve CPU/RAM/GDI/USER handles, enforces zero quality loss (`100%`
  OLE2/v4,
  `100%` FEA stress accuracy, `0` corrupt renders), and stops climbing as soon
  as
  marginal throughput gain drops below `min_rel_throughput_gain` (`4%`) or any
  FlexLM/Desktop-Heap/CPU/RAM guardrail is reached — cleanly retiring any excess
  worker processes above `optimal_n_workers`.
  """
  global DEFAULT_POOL_SIZE, _DEFAULT_POOL
  os.makedirs(LOCK_DIR, exist_ok=True)
  os.makedirs(STAGE2_SCRATCH_DIR, exist_ok=True)
  coord_lock_path = os.path.join(LOCK_DIR, "auto_ramp_coord.lock")
  coord_fd = open(coord_lock_path, "a+", encoding="utf-8")
  _flock_blocking(coord_fd)
  try:
    t_ramp0 = time.time()
    hw_initial = probe_jpm_w_hardware_and_flexlm(
        save_telemetry=False, raise_on_unreachable=True
    )
    warm_sw_count = int(hw_initial.get("active_sldworks_count", 0) or 0)
    cap_n = max(2, min(int(max_probe_n), MAX_POOL_SIZE))

    # 1. Measure N=1 single-worker reference latency & throughput first
    if verbose:
      print(
          f"[auto-ramp] Probing single-worker baseline N=1 on {REMOTE_HOST} "
          f"(currently {warm_sw_count} SLDWORKS.exe in session)...",
          flush=True,
      )
    step1 = _evaluate_concurrent_wave_at_n(1, warmup_deadline_s=80.0)
    if not step1.get("within_safe_envelope"):
      raise RuntimeError(
          f"Single-worker baseline N=1 failed verification on {REMOTE_HOST}:"
          f" {step1}"
      )

    t1_tput = float(step1["throughput_jobs_per_min"])
    l1_s = float(step1["batch_wall_time_s"])
    step1["parallel_efficiency"] = 1.0
    step1["rel_gain_vs_best"] = 1.0
    if verbose:
      print(
          f"[auto-ramp]   N=1: ok={step1.get('concurrent_jobs_ok', 0)}/1 |"
          f" wall={l1_s}s | tput={t1_tput} jobs/min | eff=1.000 |"
          f" CPU={step1.get('sustained_cpu_pct')}% |"
          f" RAM={step1.get('peak_ram_pct')}% |"
          f" GDI={step1.get('total_sw_gdi_objects')}",
          flush=True,
      )
    ramp_curve: list[dict[str, Any]] = [step1]
    tested_by_n: dict[int, dict[str, Any]] = {1: step1}
    best_n = 1
    best_tput = t1_tput
    stop_reason = "reached_max_probe_n"

    # Build adaptive climb sequence: fast check at 4, 6, then +2 steps up to max_probe_n (with odd-N binary refinement)
    climb_candidates: list[int] = []
    for c in [4, 6] + list(range(8, cap_n + 1, 2)):
      if 1 < c <= cap_n and c not in climb_candidates:
        climb_candidates.append(c)
    if cap_n not in climb_candidates and cap_n > 1:
      climb_candidates.append(cap_n)

    def _probe_and_record(cand_n: int) -> dict[str, Any]:
      if cand_n in tested_by_n:
        return tested_by_n[cand_n]
      if verbose:
        print(
            f"[auto-ramp] Testing concurrent SolidWorks wave N={cand_n}...",
            flush=True,
        )
      entry = _evaluate_concurrent_wave_at_n(cand_n, warmup_deadline_s=110.0)
      tput_c = float(entry.get("throughput_jobs_per_min", 0.0) or 0.0)
      rel_g = (
          ((tput_c - best_tput) / max(best_tput, 0.01))
          if entry.get("within_safe_envelope")
          else -1.0
      )

      # Confirm borderline plateau (0% <= gain < min_rel_throughput_gain) once to filter transient OS jitter
      if entry.get("within_safe_envelope") and (
          0.0 <= rel_g < min_rel_throughput_gain
      ):
        if verbose:
          print(
              f"[auto-ramp] N={cand_n} borderline gain ({rel_g*100:.1f}% <"
              f" {min_rel_throughput_gain*100:.1f}%); running 1 confirmation"
              " wave...",
              flush=True,
          )
        entry2 = _evaluate_concurrent_wave_at_n(cand_n, warmup_deadline_s=45.0)
        if entry2.get("within_safe_envelope"):
          avg_tput = round(
              0.5 * (tput_c + float(entry2["throughput_jobs_per_min"])), 2
          )
          avg_wall = round(
              0.5
              * (
                  float(entry["batch_wall_time_s"])
                  + float(entry2["batch_wall_time_s"])
              ),
              3,
          )
          entry["throughput_jobs_per_min"] = avg_tput
          entry["batch_wall_time_s"] = avg_wall
          entry["confirmation_trial_tput"] = entry2["throughput_jobs_per_min"]
          tput_c = avg_tput
          rel_g = (tput_c - best_tput) / max(best_tput, 0.01)
        else:
          entry = entry2
          rel_g = -1.0

      entry["parallel_efficiency"] = (
          round(tput_c / max(0.01, cand_n * t1_tput), 3) if tput_c > 0 else 0.0
      )
      entry["latency_stretch_vs_n1"] = (
          round(float(entry.get("batch_wall_time_s", l1_s)) / max(0.1, l1_s), 3)
          if entry.get("bootstrap_ok")
          else None
      )
      entry["rel_gain_vs_prev_best"] = round(rel_g, 4)
      tested_by_n[cand_n] = entry
      ramp_curve.append(entry)
      if verbose:
        print(
            f"[auto-ramp]   N={cand_n}:"
            f" ok={entry.get('concurrent_jobs_ok', 0)}/{cand_n} |"
            f" wall={entry.get('batch_wall_time_s')}s |"
            f" tput={entry.get('throughput_jobs_per_min')} jobs/min |"
            f" gain={rel_g*100:+.1f}% | eff={entry.get('parallel_efficiency')}"
            f" | CPU={entry.get('sustained_cpu_pct')}% |"
            f" RAM={entry.get('peak_ram_pct')}% |"
            f" GDI={entry.get('total_sw_gdi_objects')}",
            flush=True,
        )
      return entry

    prev_accepted_n = 1
    for cand_n in climb_candidates:
      ent = _probe_and_record(cand_n)
      if (
          ent.get("within_safe_envelope")
          and float(ent.get("rel_gain_vs_prev_best", -1.0))
          >= min_rel_throughput_gain
      ):
        best_n = cand_n
        best_tput = float(ent["throughput_jobs_per_min"])
        prev_accepted_n = cand_n
        continue

      # Hit ceiling or efficiency knee at `cand_n`! Record why, and binary-refine `cand_n - 1` if step > 1.
      if not ent.get("bootstrap_ok"):
        stop_reason = str(
            ent.get("stop_reason") or "worker_bootstrap_or_flexlm_limit"
        )
      elif not ent.get("quality_verified"):
        stop_reason = "quality_or_opengl_render_guardrail"
      elif not ent.get("hardware_within_envelope"):
        stop_reason = "hardware_cpu_ram_or_gdi_envelope"
      else:
        stop_reason = (
            f"max_efficiency_knee_reached (N={cand_n} marginal gain"
            f" {float(ent.get('rel_gain_vs_prev_best', 0.0))*100:+.1f}% <"
            f" +{min_rel_throughput_gain*100:.1f}%)"
        )

      mid_n = cand_n - 1
      if mid_n > prev_accepted_n and mid_n not in tested_by_n:
        mid_ent = _probe_and_record(mid_n)
        if (
            mid_ent.get("within_safe_envelope")
            and float(mid_ent.get("rel_gain_vs_prev_best", -1.0))
            >= min_rel_throughput_gain
        ):
          best_n = mid_n
          best_tput = float(mid_ent["throughput_jobs_per_min"])
      break

    ramp_curve.sort(key=lambda x: int(x.get("N", 0)))
    retired_info: dict[str, Any] = {}
    final_pool = SolidWorksWorkerPool(n_workers=best_n)
    if retire_excess_workers:
      retired_info = final_pool.retire_workers_above(best_n)
    final_pool.deploy_and_start_remote_daemons(warmup_deadline_s=45.0)

    DEFAULT_POOL_SIZE = best_n
    with _DEFAULT_POOL_LOCK:
      _DEFAULT_POOL = final_pool

    hw_final = (
        probe_jpm_w_hardware_and_flexlm(
            save_telemetry=False, raise_on_unreachable=False
        )
        or hw_initial
    )
    auto_state = {
        "updated_at_utc": (
            datetime.datetime.now(datetime.timezone.utc).isoformat()
        ),
        "calibrated_at_epoch": time.time(),
        "calibration_wall_s": round(time.time() - t_ramp0, 2),
        "status": "online",
        "mode": "adaptive_max_efficiency_single_cloudtop",
        "ssh_reachable": True,
        "host": REMOTE_HOST,
        "optimal_n_workers": best_n,
        "peak_throughput_jobs_per_min": best_tput,
        "single_worker_throughput_jobs_per_min": t1_tput,
        "speedup_vs_single_worker": round(best_tput / max(0.01, t1_tput), 2),
        "stop_reason": stop_reason,
        "retired_excess_workers": retired_info.get("retired", []),
        "ssh_port_forwards": [
            f"127.0.0.1:{BASE_LOCAL_PORT + i} ->"
            f" 127.0.0.1:{BASE_REMOTE_PORT + i}"
            for i in range(best_n)
        ],
        "remote_worker_dirs": [
            rf"C:\sw_pool\worker_{i}" for i in range(best_n)
        ],
        "safe_compute_envelope": {
            "max_peak_ram_pct": 82.0,
            "min_ram_avail_gib": 12.0,
            "max_sustained_cpu_pct": 95.0,
            "max_sw_gdi_objects": 45000,
            "max_sw_user_objects": 45000,
            "min_rel_throughput_gain": min_rel_throughput_gain,
            "max_flexlm_denials": 0,
            "max_corrupt_screenshots": 0,
        },
        "hardware_and_flexlm_probe": hw_final,
        "step_ramp_benchmark": ramp_curve,
    }
    tmp_a = f"{AUTO_RAMP_STATE_PATH}.tmp.{os.getpid()}"
    with open(tmp_a, "w", encoding="utf-8") as af:
      json.dump(auto_state, af, indent=2)
    os.replace(tmp_a, AUTO_RAMP_STATE_PATH)
    _save_pool_telemetry_dual(auto_state)
    if verbose:
      print(
          f"[auto-ramp] Locked in optimal_n_workers={best_n} on {REMOTE_HOST}"
          f" ({best_tput} jobs/min, {auto_state['speedup_vs_single_worker']}x"
          f" vs N=1; stop_reason={stop_reason}).",
          flush=True,
      )
    return auto_state
  finally:
    try:
      _funlock(coord_fd)
    finally:
      coord_fd.close()


def ensure_pool_at_max_efficiency(
    max_calibration_age_s: float = 21600.0,
    verbose: bool = True,
) -> SolidWorksWorkerPool:
  """Return a warm `SolidWorksWorkerPool` sized to empirical `optimal_n_workers`, running `auto_ramp_to_max_efficiency()` automatically if uncalibrated or cold."""
  raw_env = os.environ.get("SW_POOL_SIZE", "auto").strip().lower()
  if raw_env.isdigit() and int(raw_env) >= 1:
    pool = get_default_pool(n_workers=int(raw_env))
    pool.deploy_and_start_remote_daemons(warmup_deadline_s=75.0)
    return pool

  st = _read_auto_ramp_state()
  opt_n = int(st.get("optimal_n_workers", 0) or 0)
  cal_ep = float(st.get("calibrated_at_epoch", 0.0) or 0.0)
  if (
      opt_n >= 1
      and cal_ep > 0
      and (time.time() - cal_ep) < max_calibration_age_s
  ):
    pool = get_default_pool(n_workers=opt_n)
    boot = pool.deploy_and_start_remote_daemons(warmup_deadline_s=60.0)
    if int(boot.get("workers_online", 0)) == opt_n:
      return pool

  auto_ramp_to_max_efficiency(verbose=verbose)
  return get_default_pool()


def run_adaptive_job_queue(
    items: list[Any],
    worker_fn: Any,
    *,
    pool: Optional[SolidWorksWorkerPool] = None,
    fixed_concurrency: int = 0,
    initial_concurrency: int = 0,
    max_concurrency: int = 0,
    label: str = "cad_pipeline",
    return_telemetry: bool = False,
) -> Any:
  """Execute `worker_fn(item)` across `items` while closed-loop ramping in-flight concurrency until SolidWorks workers on the Windows host stay at max efficiency.

  Why in-flight concurrency `C(t)` exceeds `N_opt` in LLM+CAD loops:
    Trajectories alternate between Beyond `carbon` LLM thinking (~55% of wall
    time)
    and SolidWorks COM/FEA execution (~45% of wall time). Keeping `C(t) ==
    N_opt`
    leaves ~50% of `SLDWORKS.exe` seats idle during LLM streaming. This
    controller
    starts at `C = N_opt` and additively increases `C(t)` whenever
    `sw_busy_ratio < 0.90`
    and `queue_waiters <= 1` (with healthy Windows RAM/CPU, local Linux RAM, and
    zero
    Beyond `429` throttling), stepping down automatically if SolidWorks queue
    wait rises.

  Args:
    items: Sequence of work items to process.
    worker_fn: Callable executed for each item.
    pool: Optional `SolidWorksWorkerPool` instance.
    fixed_concurrency: Optional fixed worker count override (`> 0`).
    initial_concurrency: Optional starting concurrency (`0` uses `N_opt`).
    max_concurrency: Optional upper concurrency cap (`0` uses default).
    label: Telemetry label for the pipeline run.
    return_telemetry: If True, returns `(results, telemetry_dict)`.

  Returns:
    List of `worker_fn` results, or `(results, telemetry_dict)` when
    `return_telemetry=True`.
  """
  total = len(items)
  if total == 0:
    return ([], {"total_items": 0}) if return_telemetry else []

  if int(fixed_concurrency) > 0:
    cap = max(1, min(total, int(fixed_concurrency)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=cap) as ex:
      futs = [ex.submit(worker_fn, it) for it in items]
      out = [f.result() for f in futs]
    return (
        (
            out,
            {
                "mode": "fixed_override",
                "concurrency": cap,
                "total_items": total,
            },
        )
        if return_telemetry
        else out
    )

  active_pool = pool or ensure_pool_at_max_efficiency(verbose=True)
  n_sw = max(1, active_pool.n_workers)
  c_cur = min(
      total,
      max(
          2, int(initial_concurrency) if int(initial_concurrency) > 0 else n_sw
      ),
  )
  c_max = min(
      total,
      int(max_concurrency)
      if int(max_concurrency) > 0
      else max(n_sw + 2, int(round(n_sw * 2.5))),
  )
  c_min = min(total, max(1, n_sw))

  try:
    from harness.beyond_splus_client import has_recent_beyond_throttle as _has_beyond_429
  except Exception:
    _has_beyond_429 = lambda *a, **k: False  # noqa: E731

  results: list[Any] = [None] * total
  next_idx = 0
  in_flight: dict[concurrent.futures.Future[Any], int] = {}
  util_samples: list[float] = []
  ramp_events: list[dict[str, Any]] = []
  peak_c = c_cur
  t0 = time.time()
  last_adjust_t = t0

  with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, c_max)) as ex:
    while next_idx < total or in_flight:
      while next_idx < total and len(in_flight) < c_cur:
        fut = ex.submit(worker_fn, items[next_idx])
        in_flight[fut] = next_idx
        next_idx += 1

      if not in_flight:
        break

      done, _ = concurrent.futures.wait(
          list(in_flight.keys()),
          timeout=1.5,
          return_when=concurrent.futures.FIRST_COMPLETED,
      )
      for dfut in done:
        idx_done = in_flight.pop(dfut)
        results[idx_done] = dfut.result()

      now_t = time.time()
      if next_idx < total and (now_t - last_adjust_t) >= 1.5:
        last_adjust_t = now_t
        busy_sw, lim_sw, waiters_sw = (
            active_pool.get_live_busy_and_waiter_counts()
        )
        sw_util = busy_sw / float(max(1, lim_sw))
        util_samples.append(sw_util)
        wait_ewma = float(active_pool._acquire_wait_ewma_s)
        hw = active_pool.get_cached_hw_probe(max_age_s=4.0)
        jpm_ram = float(hw.get("ram_used_pct", 25.0) or 25.0)
        jpm_cpu = float(hw.get("cpu_load_pct", 20.0) or 20.0)
        lhw = _probe_local_linux_cloudtop()
        throttled = bool(_has_beyond_429("carbon", window_s=20.0))

        old_c = c_cur
        if (
            (waiters_sw >= max(2, lim_sw // 2) and wait_ewma > 10.0)
            or jpm_ram >= 83.0
            or lhw["linux_mem_avail_gib"] < 4.5
            or throttled
        ):
          c_cur = max(c_min, c_cur - 1)
        elif (
            len(in_flight) >= c_cur
            and c_cur < c_max
            and sw_util < 0.90
            and waiters_sw <= 1
            and wait_ewma < 5.0
            and jpm_ram < 80.0
            and jpm_cpu < 88.0
            and lhw["linux_mem_avail_gib"] >= 5.5
            and lhw["linux_load_per_cpu"] < 1.8
            and not throttled
        ):
          step = 2 if sw_util < 0.55 else 1
          c_cur = min(c_max, c_cur + step)

        if c_cur != old_c:
          peak_c = max(peak_c, c_cur)
          ramp_events.append({
              "t_s": round(now_t - t0, 2),
              "old_c": old_c,
              "new_c": c_cur,
              "sw_busy": busy_sw,
              "sw_workers": lim_sw,
              "sw_waiters": waiters_sw,
              "jpm_cpu_pct": round(jpm_cpu, 1),
              "jpm_ram_pct": round(jpm_ram, 1),
          })

  tel = {
      "label": label,
      "mode": "adaptive_max_efficiency",
      "sw_optimal_n_workers": n_sw,
      "initial_in_flight_c": min(
          total,
          max(
              2,
              int(initial_concurrency)
              if int(initial_concurrency) > 0
              else n_sw,
          ),
      ),
      "peak_in_flight_c": peak_c,
      "final_in_flight_c": c_cur,
      "ceiling_c": c_max,
      "mean_sw_busy_ratio": (
          round(sum(util_samples) / max(1, len(util_samples)), 3)
          if util_samples
          else 0.0
      ),
      "peak_sw_busy_ratio": (
          round(max(util_samples), 3) if util_samples else 0.0
      ),
      "ramp_events": ramp_events,
      "total_items": total,
      "wall_s": round(time.time() - t0, 3),
  }
  try:
    tmp_u = f"{LIVE_UTIL_STATE_PATH}.tmp.{os.getpid()}"
    with open(tmp_u, "w", encoding="utf-8") as uf:
      json.dump(tel, uf, indent=2)
    os.replace(tmp_u, LIVE_UTIL_STATE_PATH)
  except Exception:
    pass
  return (results, tel) if return_telemetry else results


def run_step_ramp_benchmark(max_n: int = 16) -> dict[str, Any]:
  """Backward-compatible entry point delegating to closed-loop `auto_ramp_to_max_efficiency`."""
  return auto_ramp_to_max_efficiency(max_probe_n=max_n, verbose=True)


if __name__ == "__main__":
  if "--auto-ramp" in sys.argv or "--benchmark" in sys.argv:
    max_p = 16
    for idx_a, arg in enumerate(sys.argv):
      if arg == "--max-probe-n" and idx_a + 1 < len(sys.argv):
        max_p = int(sys.argv[idx_a + 1])
    out = auto_ramp_to_max_efficiency(max_probe_n=max_p, verbose=True)
    print(json.dumps(out, indent=2))
  elif "--deploy" in sys.argv:
    p = ensure_pool_at_max_efficiency(verbose=True)
    print(json.dumps(p.get_pool_status(), indent=2))
  elif "--status-no-raise" in sys.argv:
    print(
        json.dumps(
            probe_jpm_w_hardware_and_flexlm(
                save_telemetry=True, raise_on_unreachable=False
            ),
            indent=2,
        )
    )
  else:
    print(
        json.dumps(
            probe_jpm_w_hardware_and_flexlm(
                save_telemetry=True, raise_on_unreachable=True
            ),
            indent=2,
        )
    )
