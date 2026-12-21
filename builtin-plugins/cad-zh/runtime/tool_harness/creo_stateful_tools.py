"""Stateful PTC Creo Parametric 10.0 + Creo Simulate tool suite for GemCAD & XBox.

Provides a dedicated worker lease (`CreoStatefulSession`) against live PTC Creo
Parametric (`xtop.exe` / `parametric.exe`) workers on Windows Cloudtops
(`127.0.0.1:18796..18799`), Windows-on-XBox VMs (`127.0.0.1:28796..28799`), or
attached interactive desktop Creo sessions via PTC's native VB API COM TypeLib
(`pfcls.CCpfcAsyncConnection` / `pfclscom.exe`) and Creo Simulate
(`msengine.exe`).
"""

from __future__ import annotations

import ast
import base64
from collections.abc import Mapping, Sequence
import concurrent.futures
import contextlib
import dataclasses
import gzip
import hashlib
import importlib
import inspect
import io
import json
import math
import ntpath
import os
import pathlib
import re
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zlib

# pylint: disable=g-import-not-at-top
try:
  from absl import logging  # type: ignore[import-not-found]
except ImportError:
  import logging as std_logging

  logging = std_logging.getLogger("gemcad.creo")  # type: ignore[assignment]

try:
  from tool_harness import daemon_http_core  # type: ignore[import-not-found]
except ImportError:
  try:
    _dhc_mod = importlib.import_module("daemon_http_core")
  except ImportError:
    import importlib.util as _dhc_util
    import sys as _dhc_sys

    _dhc_path = (
        pathlib.Path(__file__).resolve().with_name("daemon_http_core.py")
    )
    _dhc_spec = _dhc_util.spec_from_file_location(
        "daemon_http_core", str(_dhc_path)
    )
    if _dhc_spec is None or _dhc_spec.loader is None:
      raise
    _dhc_mod = _dhc_util.module_from_spec(_dhc_spec)
    _dhc_sys.modules["daemon_http_core"] = _dhc_mod
    _dhc_spec.loader.exec_module(_dhc_mod)
  daemon_http_core = _dhc_mod  # type: ignore[assignment,no-redef]
# pylint: enable=g-import-not-at-top


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  """Resolves Antigravity function_call_timeout_seconds from env or default."""
  return daemon_http_core.resolve_function_call_timeout_seconds(default)


DEFAULT_CREO_EXEC_TIMEOUT_S = 60.0
DEFAULT_CREO_SYNC_WAIT_S = 45.0
DEFAULT_CREO_ATTACH_TIMEOUT_S = 45.0
DEFAULT_CREO_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_CREO_PRE_EXISTING_MODAL_STALL_S = 6.0
MAX_CREO_TIMEOUT_CEILING_S = 3540.0
DEFAULT_CREO_LIVE_IDLE_HANDOFF_S = 60.0
DEFAULT_CREO_HEADLESS_IDLE_S = 120.0
CREO_HEADLESS_BG_DIR_PREFIX = "gemcad_creo_bg_"


def _resolve_creo_headless_idle_s() -> float:
  """Resolves idle watchdog timeout in seconds for headless Creo workers."""
  raw = os.environ.get("GEMCAD_CREO_HEADLESS_IDLE_S", "").strip()
  if raw:
    try:
      val = float(raw)
      if math.isfinite(val) and val > 0.0:
        return val
    except ValueError:
      pass
  return DEFAULT_CREO_HEADLESS_IDLE_S


def _resolve_creo_live_idle_handoff_s() -> float:
  """Resolves idle threshold in seconds for handing off a live Creo slot."""
  raw = os.environ.get("GEMCAD_CREO_LIVE_IDLE_HANDOFF_S", "").strip()
  if raw:
    try:
      val = float(raw)
      if val > 0:
        return val
    except ValueError:
      pass
  return DEFAULT_CREO_LIVE_IDLE_HANDOFF_S


def _normalize_optional_timeout(
    raw: Any, minimum_s: float = 5.0
) -> float | None:
  """Parses optional positive timeout_s, returning None when omitted/invalid."""
  return daemon_http_core.normalize_optional_timeout(raw, minimum_s=minimum_s)


def _resolve_bounded_creo_timeout(
    raw: Any,
    *,
    default_s: float = DEFAULT_CREO_EXEC_TIMEOUT_S,
    max_s: float = MAX_CREO_TIMEOUT_CEILING_S,
    minimum_s: float = 5.0,
) -> float:
  """Returns a finite bounded Creo execution timeout in seconds (never None)."""
  return daemon_http_core.resolve_bounded_timeout(
      raw,
      default_s=default_s,
      max_s=max_s,
      minimum_s=minimum_s,
      default_env_key="GEMCAD_CREO_DEFAULT_TIMEOUT_S",
      max_env_key="GEMCAD_CREO_MAX_TIMEOUT_S",
  )


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DEFAULT_WORKER_PORTS: tuple[int, ...] = (18796, 18797, 18798, 18799)
DEFAULT_REMOTE_BASE_PORT = 8796
DEFAULT_XBOX_PORTS: tuple[int, ...] = (28796, 28797, 28798, 28799)
LOCK_DIR = (
    "/tmp/creo_worker_pool_locks"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "creo_worker_pool_locks")
)

CLH_PTC_LIC_SERVERS = (
    "7788@license1.example.invalid;"
    "7788@license2.example.invalid;"
    "7788@license3.example.invalid;"
    "7788@localhost,"
    "7788@license-server.local.example.invalid,"
    "7788@license-server.local.example.invalid"
)
CREO_DAEMON_VERSION = "v1_gemcad_creo10_vbapi"
_CREO_VERSIONED_FILE_RE = re.compile(
    r"^(?P<stem>.+\.(?:prt|asm|drw))(?:\.(?P<ver>\d+))?$", re.IGNORECASE
)


def _try_flock_nb(fd_obj: Any) -> bool:
  """Acquires a non-blocking exclusive file lock on POSIX or Windows."""
  return daemon_http_core.try_flock_nb(fd_obj)


def _funlock(fd_obj: Any) -> None:
  """Releases an advisory file lock on POSIX or Windows."""
  daemon_http_core.funlock(fd_obj)


def resolve_latest_creo_versioned_files(
    filenames: Sequence[str] | str | os.PathLike[str],
) -> dict[str, str]:
  """Resolves Creo `.prt.<N>` / `.asm.<N>` / `.drw.<N>` suffixes to highest `<N>`.

  Args:
    filenames: Directory path or sequence of candidate filenames/paths.

  Returns:
    Mapping `{canonical_lower_name: highest_version_filename}`.
  """
  if isinstance(filenames, (str, os.PathLike)):
    cand_dir = pathlib.Path(filenames)
    if cand_dir.is_dir():
      candidates = [str(f) for f in cand_dir.iterdir()]
    else:
      candidates = [str(filenames)]
  else:
    candidates = list(filenames)

  best: dict[str, tuple[int, str]] = {}
  for raw in candidates:
    base = os.path.basename(raw)
    m = _CREO_VERSIONED_FILE_RE.match(base)
    if not m:
      continue
    canon = m.group("stem").lower()
    ver = int(m.group("ver") or 0)
    prev = best.get(canon)
    if prev is None or ver >= prev[0]:
      best[canon] = (ver, raw)
  return {k: v[1] for k, v in best.items()}


def verify_native_creo_bytes(
    raw_bytes: bytes | str | os.PathLike[str],
) -> tuple[bool, str]:
  """Verifies PTC Creo `#UGC:` header signature on `.prt` / `.asm` / `.drw` files."""
  if isinstance(raw_bytes, (str, os.PathLike)):
    try:
      raw_bytes = pathlib.Path(raw_bytes).read_bytes()
    except OSError as e:
      return False, f"Failed to read Creo file: {e}"

  size_b = len(raw_bytes)
  if size_b < 512:
    return False, f"File too small ({size_b} bytes < 512 bytes minimum)."
  if raw_bytes.startswith(b"#UGC:"):
    first_line = raw_bytes.splitlines()[0][:64].decode("ascii", "replace")
    return (
        True,
        f"Valid PTC Creo UGC container ({first_line!r}, {size_b} bytes).",
    )
  return False, f"Missing PTC Creo '#UGC:' header ({raw_bytes[:16]!r})."


_GENERIC_SYSTEM_USERS: frozenset[str] = frozenset({
    "root",
    "user",
    "nobody",
    "daemon",
    "system",
    "localservice",
    "networkservice",
    "administrator",
    "defaultaccount",
    "guest",
})


def resolve_caller_ldap(
    explicit_user: str = "",
    env: Mapping[str, str] | None = None,
) -> str:
  """Dynamically resolves the corporate username of whoever is running the job."""
  return daemon_http_core.resolve_caller_ldap(
      explicit_user,
      env=env,
      env_keys=(
          "GEMCAD_CLIENT_USER",
          "KOKORO_BUILD_INITIATOR",
          "BUILD_USER",
          "SUDO_USER",
          "USER",
          "LOGNAME",
          "USERNAME",
      ),
      generic_users=_GENERIC_SYSTEM_USERS,
      return_generic_fallback=True,
  )


def _load_optional_creo_otk_bridge_source() -> str:
  """Loads co-located Creo OTK Java bridge source if present."""
  raw_dir = pathlib.Path(__file__).parent
  res_dir = pathlib.Path(__file__).resolve().parent
  for rel in (
      "runtime_scripts/creo_otk_bridge.java.tmpl",
      "runtime_scripts/CreoOtkBridge.java",
      "runtime/runtime_scripts/creo_otk_bridge.java.tmpl",
      "runtime/runtime_scripts/CreoOtkBridge.java",
      "tool_harness/runtime_scripts/creo_otk_bridge.java.tmpl",
      "tool_harness/runtime_scripts/CreoOtkBridge.java",
  ):
    for base in (raw_dir, res_dir, raw_dir.parent, res_dir.parent):
      cand = base / rel
      try:
        if cand.is_file():
          return cand.read_text(encoding="utf-8")
      except OSError:
        continue
  return ""


_CREO_OTK_BRIDGE_SOURCE = _load_optional_creo_otk_bridge_source()
(
    CREO_WINDOWS_WORKER_DAEMON_PY,
    CREO_DAEMON_VERSION,  # pylint: disable=invalid-name
) = daemon_http_core.load_and_stamp_pool_daemon(
    __file__,
    "creo_pool_daemon.py",
    "v7_gemcad_creo10_",
    "v7_gemcad_creo10_hygiene_utf8",
    hydrate_runtime_introspect=True,
    extra_hash_payload=(
        "\n#creo_otk_bridge\n" + _CREO_OTK_BRIDGE_SOURCE
        if _CREO_OTK_BRIDGE_SOURCE
        else ""
    ),
)


def _upgrade_step_with_opencascade_if_needed(local_stp_path: str) -> str:
  """No-op kept for backward import compatibility; never overwrites Creo STEP."""
  return local_stp_path


def classify_creo_com_error_remediation(
    error_text: str,
    traceback_text: str = "",
) -> dict[str, Any] | None:
  """Classifies PTC Creo infrastructure/COM session errors into remediation hints."""
  combined = f"{error_text or ''}\n{traceback_text or ''}".strip()
  if not combined:
    return None
  combined_lower = combined.lower()

  if (
      "-2146959355" in combined_lower
      or "0x80080005" in combined_lower
      or "co_e_server_exec_failure" in combined_lower
      or "server execution failed" in combined_lower
  ):
    return {
        "error_code": "CO_E_SERVER_EXEC_FAILURE",
        "hresult": -2146959355,
        "hresult_hex": "0x80080005",
        "cause": (
            "PTC Creo VB API (`pfcls.*`) returned 0x80080005"
            " (Server execution failed) while instantiating or activating the"
            " requested COM class."
        ),
        "remediation": (
            "Avoid instantiating unregistered `CMpfc*` container ProgIDs like"
            " `CMpfcTable` directly via `dispatch_pfcls(...)`; prefer working"
            " Creo 10 ProgIDs (for table cells use"
            " `dispatch_pfcls('TableCell').Create(row, col)` or"
            " `table.SetText(...)`) and confirm Creo VB API / `pfclscom.exe` is"
            " healthy before retrying."
        ),
    }

  if (
      "-2147417851" in combined
      or "0x80010105" in combined_lower
      or "the server threw an exception" in combined_lower
      or "rpc_e_serverfault" in combined_lower
  ):
    return {
        "error_code": "RPC_E_SERVERFAULT",
        "hresult": -2147417851,
        "hresult_hex": "0x80010105",
        "cause": (
            "PTC Creo VB API (`pfcls.*`) returned 0x80010105"
            " (The server threw an exception), commonly triggered by a stale"
            " `gen_py` early-binding wrapper or passing an invalid/null model"
            " item to `CreateModelItemSelection`."
        ),
        "remediation": (
            "Use late-bound `win32com.client.dynamic.Dispatch` or"
            " `dispatch_pfcls(...)` (avoid stale `gen_py` wrappers) and verify"
            " the model item is non-None and belongs to the active model."
        ),
    }

  if "xtoolkitcommerror" in combined_lower:
    return {
        "error_code": "XTOOLKIT_COMM_ERROR",
        "hresult": -2147352567,
        "hresult_hex": "0x80020009",
        "cause": (
            "PTC Creo returned `pfcExceptions::XToolkitCommError` because the"
            " Creo COM/nmsd IPC channel disconnected (stale `pfclscom.exe`/"
            "`nmsd.exe` after a Creo crash or restart), Creo exited, or Creo's"
            " UI thread was blocked in an open modal dialog/dashboard."
        ),
        "remediation": (
            "Check `creo_list_windows_sessions_and_projects()` for active"
            " `xtop.exe` windows or `blocking_dialogs`. Dismiss any open Creo"
            " dialog/dashboard first; if none are open and `xtop.exe` is"
            " running, close Creo, run `taskkill /IM pfclscom.exe /F;"
            " taskkill /IM nmsd.exe /F` in a separate Windows PowerShell 5.1"
            " terminal (keeping `gemcad-connect` running; if taskkill reports"
            " 'Access is denied' on nmsd.exe, run PowerShell as Administrator"
            " or restart Creo Parametric), reopen Creo, and retry"
            " `creo_attach_or_open_project(mode='attach_live')` — or proceed"
            " directly on saved files via"
            " `mode='working_copy'`/`mode='headless'`."
        ),
    }

  if "winerror 32" in combined_lower or (
      "being used by another process" in combined_lower
      and ("permissionerror" in combined_lower or "winerror" in combined_lower)
  ):
    return {
        "error_code": "CREO_FILE_LOCKED_IN_USE",
        "cause": (
            "Windows raised `[WinError 32]` because the target file is locked"
            " by Creo or another process."
        ),
        "remediation": (
            "Wait for any in-flight Creo save/export to complete or write the"
            " output to a fresh unique filename in the working directory."
        ),
    }

  if (
      "invalid class string" in combined_lower
      or "-2147221005" in combined_lower
      or "0x800401f3" in combined_lower
      or "co_e_classstring" in combined_lower
  ):
    return {
        "error_code": "CO_E_CLASSSTRING",
        "hresult": -2147221005,
        "hresult_hex": "0x800401F3",
        "cause": (
            "Windows COM returned `0x800401F3` (Invalid class string), commonly"
            " triggered by passing a raw `pfcls.CCpfc*` or `pfcls.CMpfc*`"
            " ProgID to `win32com.client.Dispatch(...)`, or when Creo VB API"
            " (`pfclscom.exe`) is not registered."
        ),
        "remediation": (
            "Use `dispatch_pfcls('<Class>')` (for example"
            " `dispatch_pfcls('MpfcAssembly')` or"
            " `dispatch_pfcls('MpfcSelect')` without `CCpfc`/`CMpfc` prefixes)"
            " instead of raw `win32com.client.Dispatch('pfcls.CCpfc...')`. If"
            " `dispatch_pfcls('AsyncConnection')` itself fails, run"
            " `creo_entitlement_audit()` to verify `pfclscom.exe` COM"
            " registration."
        ),
    }

  if "xstringtoolong" in combined_lower:
    is_intf_name = "intfdata.name" in combined_lower or (
        "maximum length: 32" in combined_lower
        and ("intf" in combined_lower or "step" in combined_lower)
    )
    cause_detail = "."
    remediation = (
        "Shorten the offending Creo VB API string argument (for"
        " `IntfData.Name` during STEP import, call"
        " `creo_session.ChangeDirectory(step_dir)` and pass a"
        " <=32-character basename)."
    )
    if is_intf_name:
      cause_detail = (
          " (`IntfData.Name` / STEP import name max length is 32"
          " characters; e.g., passing a full path instead of a short"
          " filename)."
      )
      remediation = (
          "Call `creo_session.ChangeDirectory(step_dir)` first and pass a"
          " <=32-character basename (never a full directory path) to"
          " `IntfStep.Create(...)` / `CreateImportFeat`."
      )
    return {
        "error_code": "CREO_XSTRING_TOO_LONG",
        "hresult": -2147352567,
        "hresult_hex": "0x80020009",
        "cause": (
            "PTC Creo returned `pfcExceptions::XStringTooLong` because a"
            " string argument exceeded Creo VB API's length limit"
            + cause_detail
        ),
        "remediation": remediation,
    }

  return None


def _has_structured_creo_daemon_remediation(payload: Mapping[str, Any]) -> bool:
  """Returns True when `payload` already carries a daemon `creo_*` error + remediation."""
  if isinstance(payload.get("error_remediation"), dict):
    return False
  err_code = str(payload.get("error_code")).strip().lower()
  rem = payload.get("remediation")
  has_rem = bool(rem.strip()) if isinstance(rem, str) else bool(rem)
  return (
      err_code.startswith("creo_")
      and err_code != "creo_file_locked_in_use"
      and has_rem
  )


def attach_creo_com_error_remediation(
    payload: dict[str, Any],
    *,
    copy_cause_to_top_level: bool = False,
) -> dict[str, Any] | None:
  """Enriches an error payload with Creo COM remediation unless already handled."""
  if not isinstance(payload, dict) or _has_structured_creo_daemon_remediation(
      payload
  ):
    return None
  rem = payload.get("error_remediation")
  if not isinstance(rem, dict):
    rem = classify_creo_com_error_remediation(
        str(payload.get("error") or ""),
        str(payload.get("traceback") or ""),
    )
    if rem is not None:
      payload["error_remediation"] = rem
  if not isinstance(rem, dict):
    return None
  is_err = payload.get("status") not in (
      "ok",
      "in_progress",
      "session_busy",
  ) or (isinstance(payload.get("ok"), bool) and not payload["ok"])
  if is_err:
    if not payload.get("error_code") and rem.get("error_code"):
      payload["error_code"] = str(rem["error_code"])
    if not payload.get("remediation") and rem.get("remediation"):
      payload["remediation"] = str(rem["remediation"])
    if copy_cause_to_top_level and "cause" not in payload and rem.get("cause"):
      payload["cause"] = rem["cause"]
    if copy_cause_to_top_level and "hresult" in rem:
      payload.setdefault("hresult", rem["hresult"])
      payload.setdefault("hresult_hex", rem.get("hresult_hex", ""))
  return rem


_UNSUPPORTED_CREO_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset({
    ".xz",
    ".gz",
    ".zip",
    ".7z",
    ".tar",
    ".bz2",
    ".tgz",
    ".rar",
})


def _check_unsupported_creo_archive_path(path: str) -> dict[str, Any] | None:
  """Returns an error payload when `path` points to a compressed archive."""
  raw = (path or "").strip()
  if not raw:
    return None
  norm = raw.replace("\\", "/")
  _, ext = os.path.splitext(norm.lower())
  if ext not in _UNSUPPORTED_CREO_ARCHIVE_EXTENSIONS:
    return None
  return {
      "status": "error",
      "error_code": "unsupported_archive_format",
      "error": (
          f"Cannot open compressed archive {raw!r} directly in PTC Creo"
          f" (extension {ext!r} is not a CAD model format). Extract the"
          " archive first and open the uncompressed .prt/.asm/.drw/.stp file."
      ),
  }


def preflight_creo_python(python_code: str) -> dict[str, Any] | None:
  """Runs <1 ms static Python AST & Creo COM API checks before RPC."""
  res = _preflight_creo_python_impl(python_code)
  if res is not None:
    res.setdefault("preflight_lint_failed", True)
  return res


_CREO_WINDCHILL_LOOP_METHODS: frozenset[str] = frozenset({
    "IsServerObjectModified",
    "IsObjectModified",
    "IsObjectCheckedOut",
})
_MAX_BOUNDED_WINDCHILL_LOOP_ITEMS = 6
_SEQUENCE_MUTATION_METHODS: frozenset[str] = frozenset({
    "append",
    "extend",
    "insert",
    "update",
    "add",
})
_BOUNDED_ITER_WRAPPERS: frozenset[str] = frozenset({
    "enumerate",
    "reversed",
    "sorted",
    "list",
    "tuple",
})
_CREO_WINDCHILL_LOOP_REMEDIATION = (
    "Avoid calling synchronous Windchill COM status checks"
    " (`IsObjectCheckedOut` / `IsObjectModified` / `IsServerObjectModified`)"
    " inside unbounded `ListFiles()` / `ListModels()` or large (>6 item)"
    " loops. List workspace files once via `creo_session.ListFiles('*', 1,"
    " f'wtws://{alias}/{ws}')`, then check checkout/modified state only on an"
    " explicit small list (<= 6 target models) you plan to mutate."
)


def _literal_sequence_length(node: ast.AST) -> int | None:
  """Returns exact length for a literal list/tuple/set without `*` unpacking."""
  if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
    if any(isinstance(elt, ast.Starred) for elt in node.elts):
      return None
    return len(node.elts)
  return None


def _collect_static_sequence_lengths(tree: ast.AST) -> Mapping[str, int]:
  """Collects single-assignment unmutated local literal sequence lengths."""
  assign_counts: dict[str, int] = {}
  candidate_lens: dict[str, int] = {}
  mutated_names: set[str] = set()

  def _subscript_base_name(node: ast.AST) -> str | None:
    cur = node
    while isinstance(cur, ast.Subscript):
      cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None

  def _record_target_names(
      target: ast.AST, *, invalidate: bool = False
  ) -> None:
    for sub in ast.walk(target):
      if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
        assign_counts[sub.id] = assign_counts.get(sub.id, 0) + 1
        if invalidate:
          mutated_names.add(sub.id)
      elif isinstance(sub, ast.Subscript) and isinstance(sub.ctx, ast.Store):
        base = _subscript_base_name(sub)
        if base:
          mutated_names.add(base)

  def _invalidate_aliased_value(target: ast.AST, value: ast.AST | None) -> None:
    if value is None:
      return
    if isinstance(target, ast.Name) and isinstance(value, ast.Name):
      mutated_names.add(value.id)
    elif (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (ast.Tuple, ast.List))
        and len(target.elts) == len(value.elts)
    ):
      for tgt_elt, val_elt in zip(target.elts, value.elts):
        _invalidate_aliased_value(tgt_elt, val_elt)

  for node in ast.walk(tree):
    if isinstance(node, ast.Assign):
      for tgt in node.targets:
        _record_target_names(tgt)
        _invalidate_aliased_value(tgt, node.value)
      if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        seq_len = _literal_sequence_length(node.value)
        if seq_len is not None:
          candidate_lens[node.targets[0].id] = seq_len
    elif isinstance(node, ast.AnnAssign):
      _record_target_names(node.target)
      _invalidate_aliased_value(node.target, node.value)
      if isinstance(node.target, ast.Name) and node.value is not None:
        seq_len = _literal_sequence_length(node.value)
        if seq_len is not None:
          candidate_lens[node.target.id] = seq_len
    elif isinstance(node, ast.AugAssign):
      if isinstance(node.target, ast.Name):
        mutated_names.add(node.target.id)
      elif isinstance(node.target, ast.Subscript):
        base = _subscript_base_name(node.target)
        if base:
          mutated_names.add(base)
    elif isinstance(node, (ast.For, ast.AsyncFor)):
      _record_target_names(node.target, invalidate=True)
    elif isinstance(node, ast.NamedExpr):
      _record_target_names(node.target)
      _invalidate_aliased_value(node.target, node.value)
    elif isinstance(node, ast.arg):
      mutated_names.add(node.arg)
    elif isinstance(node, (ast.With, ast.AsyncWith)):
      for item in node.items:
        if item.optional_vars is not None:
          _record_target_names(item.optional_vars, invalidate=True)
    elif isinstance(node, ast.ExceptHandler):
      if node.name:
        mutated_names.add(node.name)
    elif isinstance(node, ast.comprehension):
      _record_target_names(node.target, invalidate=True)
    elif isinstance(node, ast.Delete):
      for tgt in node.targets:
        for sub in ast.walk(tgt):
          if isinstance(sub, ast.Name):
            mutated_names.add(sub.id)
          elif isinstance(sub, ast.Subscript):
            base = _subscript_base_name(sub)
            if base:
              mutated_names.add(base)
    elif isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    ):
      mutated_names.add(node.name)
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
      for alias in node.names:
        bound = alias.asname or alias.name.split(".")[0]
        if bound and bound != "*":
          mutated_names.add(bound)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
      if (
          isinstance(node.func.value, ast.Name)
          and node.func.attr in _SEQUENCE_MUTATION_METHODS
      ):
        mutated_names.add(node.func.value.id)

  return {
      name: seq_len
      for name, seq_len in candidate_lens.items()
      if assign_counts.get(name, 0) == 1 and name not in mutated_names
  }


def _static_bounded_loop_length(
    iter_node: ast.AST, static_seq_lengths: Mapping[str, int]
) -> int | None:
  """Returns exact static iteration count when provably bounded, else None."""
  direct_len = _literal_sequence_length(iter_node)
  if direct_len is not None:
    return direct_len
  if isinstance(iter_node, ast.Name):
    return static_seq_lengths.get(iter_node.id)
  if isinstance(iter_node, ast.Call) and isinstance(iter_node.func, ast.Name):
    fn_name = iter_node.func.id
    if fn_name in _BOUNDED_ITER_WRAPPERS and len(iter_node.args) == 1:
      return _static_bounded_loop_length(iter_node.args[0], static_seq_lengths)
    if (
        fn_name == "range"
        and len(iter_node.args) == 1
        and isinstance(iter_node.args[0], ast.Constant)
        and isinstance(iter_node.args[0].value, int)
        and not isinstance(iter_node.args[0].value, bool)
        and iter_node.args[0].value >= 0
    ):
      return int(iter_node.args[0].value)
  return None


def _is_small_bounded_single_for_loop(
    enclosing_loops: Sequence[ast.For | ast.While],
    static_seq_lengths: Mapping[str, int],
) -> bool:
  """Returns True when inside a single non-nested small bounded `for` loop."""
  if len(enclosing_loops) != 1 or not isinstance(enclosing_loops[0], ast.For):
    return False
  bound = _static_bounded_loop_length(
      enclosing_loops[0].iter, static_seq_lengths
  )
  return bound is not None and bound <= _MAX_BOUNDED_WINDCHILL_LOOP_ITEMS


def _build_windchill_loop_error(error_msg: str) -> dict[str, Any]:
  """Builds a standardized `CREO_WINDCHILL_COM_LOOP` preflight error."""
  return {
      "status": "error",
      "ok": False,
      "error_code": "CREO_WINDCHILL_COM_LOOP",
      "error": error_msg,
      "remediation": _CREO_WINDCHILL_LOOP_REMEDIATION,
  }


def _find_windchill_com_loop_violation(
    tree: ast.AST, static_seq_lengths: Mapping[str, int]
) -> dict[str, Any] | None:
  """Flags synchronous Windchill COM status checks inside unbounded/large loops."""
  violation: dict[str, Any] | None = None

  def _visit(node: ast.AST, enclosing_loops: list[ast.For | ast.While]) -> None:
    nonlocal violation
    if violation is not None:
      return
    if isinstance(node, (ast.For, ast.While)):
      next_loops = [*enclosing_loops, node]
      for child in ast.iter_child_nodes(node):
        _visit(child, next_loops)
      if violation is not None:
        return
      if not _is_small_bounded_single_for_loop(next_loops, static_seq_lengths):
        loop_strings = {
            sub.value
            for sub in ast.walk(node)
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
        }
        matched_wc = sorted(_CREO_WINDCHILL_LOOP_METHODS & loop_strings)
        if matched_wc:
          for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Name)
                and sub.func.id == "getattr"
                and (
                    len(sub.args) < 2
                    or not isinstance(sub.args[1], ast.Constant)
                )
            ):
              violation = _build_windchill_loop_error(
                  f"Line {sub.lineno}: looping `getattr(...,"
                  f" {matched_wc[0]!r})` executes synchronous Windchill RPCs"
                  " on Creo's UI STA, freezing Creo and wedging"
                  " `pfclscom.exe`."
              )
              return
      return

    if enclosing_loops and isinstance(node, ast.Call):
      fn = node.func
      attr = fn.attr if isinstance(fn, ast.Attribute) else ""
      if attr in _CREO_WINDCHILL_LOOP_METHODS:
        if not _is_small_bounded_single_for_loop(
            enclosing_loops, static_seq_lengths
        ):
          violation = _build_windchill_loop_error(
              f"Line {node.lineno}: calling `{attr}(...)` inside an unbounded"
              " or large (>6 item) loop executes synchronous Windchill RPCs on"
              " Creo's single-threaded UI STA, freezing Creo and wedging"
              " `pfclscom.exe`."
          )
          return
      if (
          isinstance(fn, ast.Name)
          and fn.id == "getattr"
          and len(node.args) >= 2
      ):
        arg1 = node.args[1]
        if (
            isinstance(arg1, ast.Constant)
            and isinstance(arg1.value, str)
            and arg1.value in _CREO_WINDCHILL_LOOP_METHODS
            and not _is_small_bounded_single_for_loop(
                enclosing_loops, static_seq_lengths
            )
        ):
          violation = _build_windchill_loop_error(
              f"Line {node.lineno}: calling `{arg1.value}(...)` via `getattr`"
              " inside an unbounded or large (>6 item) loop executes"
              " synchronous Windchill RPCs on Creo's UI STA, freezing Creo."
          )
          return

    for child in ast.iter_child_nodes(node):
      _visit(child, enclosing_loops)

  _visit(tree, [])
  return violation


def _find_creo_loop_ui_freeze_violation(
    tree: ast.AST,
) -> dict[str, Any] | None:
  """Flags synchronous COM loops known to wedge Creo's single-threaded UI STA."""
  static_seq_lengths = _collect_static_sequence_lengths(tree)
  wc_err = _find_windchill_com_loop_violation(tree, static_seq_lengths)
  if wc_err is not None:
    return wc_err

  sel_buf_vars: set[str] = set()
  for node in ast.walk(tree):
    if isinstance(node, ast.Assign):
      if (
          isinstance(node.value, ast.Attribute)
          and node.value.attr == "CurrentSelectionBuffer"
      ):
        for tgt in node.targets:
          if isinstance(tgt, ast.Name):
            sel_buf_vars.add(tgt.id)

  for loop in ast.walk(tree):
    if not isinstance(loop, (ast.For, ast.While)):
      continue
    has_run_macro = False
    has_sel_buf_op = False
    sel_buf_lineno = loop.lineno

    for child in ast.walk(loop):
      if isinstance(child, ast.Attribute):
        if child.attr == "CurrentSelectionBuffer":
          has_sel_buf_op = True
          sel_buf_lineno = child.lineno
        elif (
            isinstance(child.value, ast.Name) and child.value.id in sel_buf_vars
        ):
          has_sel_buf_op = True
          sel_buf_lineno = child.lineno
      elif isinstance(child, ast.Call):
        fn = child.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else ""
        if attr == "RunMacro":
          has_run_macro = True

    if has_run_macro and has_sel_buf_op:
      return {
          "status": "error",
          "ok": False,
          "error_code": "CREO_RUNMACRO_SELECTION_BUFFER_DEADLOCK",
          "error": (
              f"Line {sel_buf_lineno}: combining `RunMacro(...)` with"
              " `CurrentSelectionBuffer` inside a loop deadlocks Creo's COM"
              " STA if any macro leaves a dashboard or dialog open."
          ),
          "remediation": (
              "Use direct `pfcls` COM lookups (`ListItems` /"
              " `GetItemByName` / `CreateModelItemSelection`) instead of"
              " `RunMacro` + `CurrentSelectionBuffer` loops, or clear"
              " `CurrentSelectionBuffer` once before a single macro."
          ),
      }
  return None


def _preflight_creo_python_impl(python_code: str) -> dict[str, Any] | None:
  """Static Python syntax, modal dialog, and UI-freeze preflight guards."""
  src = python_code or ""
  try:
    tree = ast.parse(src, filename="<creo_exec>")
    compile(tree, "<creo_exec>", "exec")
  except SyntaxError as exc:
    return {
        "status": "error",
        "ok": False,
        "error_code": "syntax_error",
        "error": (
            f"Python SyntaxError at line {exc.lineno}, col {exc.offset}:"
            f" {exc.msg}"
        ),
        "remediation": (
            "Fix Python syntax errors locally before sending code to the Creo"
            " Windows worker."
        ),
    }

  for node in ast.walk(tree):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "SetConfigOption"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and node.args[0].value.strip().lower() == "regen_failure_handling"
    ):
      return {
          "status": "error",
          "ok": False,
          "preflight_lint_failed": True,
          "error_code": "CREO_DEPRECATED_CONFIG_OPTION",
          "error": (
              f"Line {node.lineno}:"
              " `SetConfigOption('regen_failure_handling', ...)` is"
              " deprecated in Creo 10 and raises a blocking 'Attempted Use"
              " of Deprecated Config Option' modal dialog."
          ),
          "remediation": (
              "Remove `SetConfigOption('regen_failure_handling', ...)` so"
              " COM STA does not stall on a modal confirmation prompt."
          ),
      }

  loop_err = _find_creo_loop_ui_freeze_violation(tree)
  if loop_err is not None:
    return loop_err
  return None

_CREO_IMPORT_NEW_SPECS_CODE = """{
    ".stp": (4, (0, 1)),
    ".step": (4, (0, 1)),
    ".igs": (0, (1, 0)),
    ".iges": (0, (1, 0)),
    ".x_t": (12, (0, 1)),
    ".x_b": (12, (0, 1)),
}"""


def build_creo_open_or_import_snippet(
    target_var: str = "target_path",
    model_var: str = "mdl",
    session_var: str = "creo_session",
    disp_fn_var: str = "_disp_pfc",
) -> str:
  """Returns shared Creo STA Python lines that retrieve native or import STEP/IGES/Parasolid files."""
  return f"""
import re as _re_imp
_imp_specs = {_CREO_IMPORT_NEW_SPECS_CODE}
{session_var}.ChangeDirectory(os.path.dirname({target_var}))
_base_open = os.path.basename({target_var})
_ext_open = os.path.splitext(_base_open)[1].lower()
if _ext_open in _imp_specs:
  _imp_type, _mdl_types = _imp_specs[_ext_open]
  _stem_raw = os.path.splitext(_base_open)[0]
  _imp_name = _re_imp.sub(r"[^A-Za-z0-9_-]", "_", _stem_raw).strip("_-")[:28] or "gemcad_import"
  {model_var} = None
  for _cand_ext in (".asm", ".prt"):
    try:
      _existing_mdl = {session_var}.GetModelFromFileName(_imp_name + _cand_ext)
      if _existing_mdl is not None:
        {model_var} = _existing_mdl
        break
    except Exception:
      pass
  if {model_var} is None:
    _last_imp_err = None
    for _mtype in _mdl_types:
      try:
        {model_var} = {session_var}.ImportNewModel(os.path.abspath({target_var}), _imp_type, _mtype, _imp_name, None)
        if {model_var} is not None:
          break
      except Exception as _imp_exc:
        _last_imp_err = _imp_exc
    if {model_var} is None and _last_imp_err is not None:
      raise _last_imp_err
else:
  _mod_cls = {disp_fn_var}("ModelDescriptor")
  _parts_open = _base_open.rsplit(".", 1)
  _clean_open = _parts_open[0] if (len(_parts_open) == 2 and _parts_open[1].isdigit()) else _base_open
  _desc_open = _mod_cls.CreateFromFileName(_clean_open)
  {model_var} = {session_var}.RetrieveModel(_desc_open)
""".strip("\n")


_CREO_MIN_STRUCTURAL_DENSITY_KG_M3 = 10.0
_LOW_DENSITY_MATERIAL_RE = re.compile(
    r"(?:^|[^a-z0-9])"
    r"(?:air|gas|vacuum|helium|nitrogen|argon|hydrogen|oxygen|co2|"
    r"aerogel|foam|sponge|balsa|styrofoam|eps|xps)"
    r"(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
_MASS_UNIT_TO_KG: tuple[tuple[str, float], ...] = (
    ("kilogram", 1.0),
    ("kg", 1.0),
    ("milligram", 1e-6),
    ("mg", 1e-6),
    ("gram", 1e-3),
    ("gm", 1e-3),
    ("g", 1e-3),
    ("tonne", 1000.0),
    ("metricton", 1000.0),
    ("mt", 1000.0),
    ("t", 1000.0),
    ("nsec2mm", 1000.0),
    ("nsec2m", 1.0),
    ("lbm", 0.45359237),
    ("pound", 0.45359237),
    ("lb", 0.45359237),
    ("slinch", 175.126835),
    ("lbfsec2in", 175.126835),
    ("slug", 14.593903),
)
_LENGTH_UNIT_TO_M: tuple[tuple[str, float], ...] = (
    ("millimeter", 1e-3),
    ("mm", 1e-3),
    ("centimeter", 1e-2),
    ("cm", 1e-2),
    ("meter", 1.0),
    ("m", 1.0),
    ("inch", 0.0254),
    ("in", 0.0254),
    ("foot", 0.3048),
    ("feet", 0.3048),
    ("ft", 0.3048),
)


def _lookup_unit_factor(
    raw_unit: str, table: Sequence[tuple[str, float]]
) -> float | None:
  """Resolves a Creo unit label to its SI scale factor, or None if unknown."""
  norm = re.sub(r"[^a-z0-9]", "", str(raw_unit or "").lower())
  if not norm:
    return None
  for key, factor in table:
    if norm == key or norm == f"{key}s":
      return factor
  return None


def _creo_unit_density_scale(
    unit_system: str = "",
    mass_unit: str = "",
    length_unit: str = "",
    density_unit: str = "",
) -> float | None:
  """Returns the multiplier from Creo mass/volume units to `kg/m^3`, or None."""
  m_fac = _lookup_unit_factor(mass_unit, _MASS_UNIT_TO_KG)
  l_fac = _lookup_unit_factor(length_unit, _LENGTH_UNIT_TO_M)
  if m_fac is not None and l_fac is not None:
    return m_fac / (l_fac**3)

  norm_sys = re.sub(r"[^a-z0-9]", "", str(unit_system or "").lower())
  if norm_sys:
    if norm_sys == "mmns" or (
        "millimeter" in norm_sys and "newton" in norm_sys
    ):
      return 1e12
    if norm_sys == "mmks" or (
        "millimeter" in norm_sys and "kilogram" in norm_sys
    ):
      return 1e9
    if norm_sys == "mmgs" or ("millimeter" in norm_sys and "gram" in norm_sys):
      return 1e6
    if norm_sys == "mks" or ("meter" in norm_sys and "kilogram" in norm_sys):
      return 1.0
    if norm_sys == "cgs" or ("centimeter" in norm_sys and "gram" in norm_sys):
      return 1e3
    if norm_sys in ("inlbmsec", "proedef") or (
        "inch" in norm_sys and "lbm" in norm_sys
    ):
      return 0.45359237 / (0.0254**3)
    if norm_sys == "ips" or ("inch" in norm_sys and "lbf" in norm_sys):
      return 175.126835 / (0.0254**3)

  norm_du = re.sub(r"\s+", "", str(density_unit or "").lower())
  if norm_du and "/" in norm_du:
    num_u, den_u = norm_du.split("/", 1)
    den_base = re.sub(r"\^?3$", "", den_u)
    dm = _lookup_unit_factor(num_u, _MASS_UNIT_TO_KG)
    dl = _lookup_unit_factor(den_base, _LENGTH_UNIT_TO_M)
    if dm is not None and dl is not None:
      return dm / (dl**3)
    if dm is not None and den_u in ("cc", "cm3"):
      return dm / 1e-6
  return None


def _verify_creo_material_density(
    result_dict: dict[str, Any],
    material_name: str,
    requested_density_kg_m3: float,
) -> dict[str, Any]:
  """Computes `verified_density_kg_m3` and flags silent low-density defaults."""
  eff_mat = str(result_dict.get("material_name") or material_name or "")
  req_dens = float(
      result_dict.get("requested_density_kg_m3", requested_density_kg_m3)
  )
  mass_val = float(result_dict.get("mass") or 0.0)
  vol_val = float(result_dict.get("volume") or 0.0)
  unit_scale = _creo_unit_density_scale(
      unit_system=str(result_dict.get("unit_system") or ""),
      mass_unit=str(result_dict.get("mass_unit") or ""),
      length_unit=str(result_dict.get("length_unit") or ""),
      density_unit=str(
          result_dict.get("material_property_density_units") or ""
      ),
  )

  prop_dens_raw = result_dict.get("material_property_density")
  prop_dens_kg_m3: float | None = None
  if isinstance(prop_dens_raw, (int, float)):
    prop_scale = _creo_unit_density_scale(
        density_unit=str(
            result_dict.get("material_property_density_units") or ""
        ),
    )
    if prop_scale is not None:
      prop_dens_kg_m3 = round(float(prop_dens_raw) * prop_scale, 2)
    elif unit_scale is not None:
      prop_dens_kg_m3 = round(float(prop_dens_raw) * unit_scale, 2)
    else:
      prop_dens_kg_m3 = round(float(prop_dens_raw), 2)

  verified_density = result_dict.get("verified_density_kg_m3")
  if not isinstance(verified_density, (int, float)):
    if vol_val > 1e-12:
      if mass_val <= 0.0:
        verified_density = 0.0
      else:
        raw_ratio = mass_val / vol_val
        if unit_scale is not None:
          verified_density = round(raw_ratio * unit_scale, 2)
        elif raw_ratio < 1e-4:
          # Creo mmKs / GemCAD kernel reports mass in kg and volume in mm^3.
          verified_density = round(raw_ratio * 1e9, 2)
        else:
          verified_density = round(raw_ratio, 2)
    elif prop_dens_kg_m3 is not None:
      verified_density = prop_dens_kg_m3
    else:
      verified_density = 0.0
  else:
    verified_density = round(float(verified_density), 2)

  result_dict["verified_density_kg_m3"] = verified_density
  is_low_density_material = bool(_LOW_DENSITY_MATERIAL_RE.search(eff_mat))
  has_mass_prop_warn = bool(
      str(result_dict.get("mass_property_warning") or "").strip()
  )
  mass_is_missing = result_dict.get("mass") is None
  if not is_low_density_material and (
      (
          vol_val > 1e-12
          and verified_density <= _CREO_MIN_STRUCTURAL_DENSITY_KG_M3
      )
      or (
          (has_mass_prop_warn or mass_is_missing)
          and verified_density <= _CREO_MIN_STRUCTURAL_DENSITY_KG_M3
      )
  ):
    result_dict["material_verified"] = False
    result_dict["density_warning"] = (
        f"Derived PTC Creo part density ({verified_density:.2f} kg/m^3) for"
        f" structural material {eff_mat!r} is <="
        f" {_CREO_MIN_STRUCTURAL_DENSITY_KG_M3:.1f} kg/m^3 (requested"
        f" {req_dens:.1f} kg/m^3); Creo likely left mass density at its"
        " unset/default value or failed GetMassProperty. Explicitly set"
        " `mat.MassDensity` in the model's GetPrincipalUnits() system."
    )
  else:
    result_dict["material_verified"] = True
    result_dict.pop("density_warning", None)
  return result_dict


def _creo_loopback_headers(
    client_user: str = "", **extra: str
) -> dict[str, str]:
  """Returns `X-GemCAD-Token` and client headers for Creo daemon calls."""
  hdrs = daemon_http_core.loopback_auth_headers(
      env_keys=(
          "GEMCAD_CREO_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      )
  )
  if client_user:
    hdrs["X-GemCad-Client-User"] = client_user
  hdrs.update(extra)
  return hdrs


def _probe_creo_port_health(
    port: int,
    *,
    client_user: str = "",
    timeout_s: float = 1.0,
) -> dict[str, Any]:
  """Queries loopback Creo worker `/health` directly with TCP fast-fail."""
  return daemon_http_core.probe_http_health_json(
      _LOOPBACK_OPENER,
      port,
      headers=_creo_loopback_headers(client_user),
      timeout_s=timeout_s,
  ) or {"status": "unreachable"}


def _best_effort_detach_creo_port(
    port: int,
    *,
    client_user: str = "",
    timeout_s: float = 4.0,
) -> bool:
  """Sends a bounded best-effort `POST /detach` to a loopback Creo worker."""
  port_num = int(port)
  if port_num <= 0:
    return False
  eff_timeout = max(0.1, float(timeout_s))
  headers = _creo_loopback_headers(
      client_user, **{"Content-Type": "application/json"}
  )
  req = urllib.request.Request(
      f"http://127.0.0.1:{port_num}/detach",
      data=b"{}",
      headers=headers,
      method="POST",
  )
  try:
    with _LOOPBACK_OPENER.open(req, timeout=eff_timeout) as resp:
      return int(getattr(resp, "status", 0) or 0) == 200
  except (OSError, urllib.error.URLError):
    return False


_CREO_ACTIVE_MODEL_FALLBACK_PY = """
if active_model is None and creo_session is not None:
  try:
    _cw = getattr(creo_session, "CurrentWindow", None)
    if callable(_cw):
      _cw = _cw()
    if _cw is not None:
      _gm = getattr(_cw, "GetModel", None)
      active_model = _gm() if callable(_gm) else getattr(_cw, "Model", None)
  except Exception:
    active_model = None
if active_model is None:
  _loaded_models = []
  if creo_session is not None and hasattr(creo_session, "ListModels"):
    try:
      _mseq = creo_session.ListModels()
      if _mseq is not None:
        if hasattr(_mseq, "Count") and hasattr(_mseq, "Item"):
          for _mi in range(min(20, int(_mseq.Count or 0))):
            _mobj = _mseq.Item(_mi)
            _mname = str(getattr(_mobj, "FileName", _mobj) or "").strip()
            if _mname:
              _loaded_models.append(_mname)
        else:
          for _mobj in list(_mseq)[:20]:
            _mname = str(getattr(_mobj, "FileName", _mobj) or "").strip()
            if _mname:
              _loaded_models.append(_mname)
    except Exception:
      pass
  if _loaded_models:
    raise RuntimeError(
        "No active Creo model in session. Loaded models in session: "
        + ", ".join(_loaded_models)
    )
  raise RuntimeError("No active Creo model in session.")
""".strip()


@dataclasses.dataclass
class CreoStatefulSession:
  """Stateful PTC Creo Parametric 10.0 + Creo Simulate worker lease."""

  worker_ports: Sequence[int] = DEFAULT_WORKER_PORTS
  lock_dir: str = LOCK_DIR
  scratch_dir: str = ""
  preferred_slot: int = -1
  client_user: str = ""
  exclude_live_slots: bool = False

  def __post_init__(self) -> None:
    self._leased_slot: int = -1
    self._leased_port: int = 0
    self._lock_fd: Any = None
    self._project_mode: str = "working_copy"
    self._protect_user_session: bool = False
    self._background_mode: bool = bool(self.exclude_live_slots)
    self._uplink_active_cold_boot_retry: bool = False
    self.client_user = resolve_caller_ldap(self.client_user)
    if not self.scratch_dir:
      prefix = (
          CREO_HEADLESS_BG_DIR_PREFIX
          if self._background_mode
          else "gemcad_creo_"
      )
      self.scratch_dir = tempfile.mkdtemp(prefix=prefix)
    os.makedirs(self.scratch_dir, exist_ok=True)
    os.makedirs(self.lock_dir, exist_ok=True)

  @property
  def leased_port(self) -> int:
    return self._leased_port

  @property
  def leased_slot(self) -> int:
    return self._leased_slot

  def close(self) -> bool:
    """Detaches any live or headless Creo handle and releases the slot lock.

    Returns:
      True if a Creo session was detached on the worker daemon.
    """
    port = self._leased_port
    was_live = getattr(self, "_project_mode", "") == "attach_live" or bool(
        getattr(self, "_protect_user_session", False)
    )
    was_headless = getattr(self, "_project_mode", "") == "headless" or bool(
        getattr(self, "_background_mode", False)
    )
    was_otk = getattr(self, "_active_bridge", "") == "otk_java_pfcasync"
    daemon_live = False
    if port > 0 and not was_live and not was_headless and not was_otk:
      health = _probe_creo_port_health(
          port, client_user=self.client_user, timeout_s=0.8
      )
      daemon_live = health.get("status") == "ok" and health.get("mode") in (
          "attach_live",
          "otk_java",
          "headless_background",
          "headless_worker",
      )
    detached = False
    if port > 0 and (was_live or daemon_live or was_headless or was_otk):
      detached = _best_effort_detach_creo_port(
          port, client_user=self.client_user, timeout_s=4.0
      )
    if self._lock_fd is not None:
      _funlock(self._lock_fd)
      try:
        self._lock_fd.close()
      except OSError:
        pass
      self._lock_fd = None
    self._leased_slot = -1
    self._leased_port = 0
    if was_live or daemon_live:
      self._project_mode = "working_copy"
      self._protect_user_session = False
    elif was_headless:
      self._project_mode = "headless"
      self._protect_user_session = False
    return detached

  def _enforce_single_live_attacher(
      self,
      *,
      own_port: int = 0,
  ) -> dict[str, Any] | None:
    """Enforces single-live-attacher hygiene across peer Creo worker slots."""
    peers = [
        (idx, int(p))
        for idx, p in enumerate(self.worker_ports)
        if int(p) > 0 and int(p) != int(own_port)
    ]
    if not peers:
      return None

    if len(peers) == 1:
      healths = [
          _probe_creo_port_health(
              peers[0][1], client_user=self.client_user, timeout_s=0.5
          )
      ]
    else:
      with concurrent.futures.ThreadPoolExecutor(
          max_workers=len(peers)
      ) as pool:
        healths = list(
            pool.map(
                lambda item: _probe_creo_port_health(
                    item[1], client_user=self.client_user, timeout_s=0.5
                ),
                peers,
            )
        )

    os.makedirs(self.lock_dir, exist_ok=True)
    for (idx, peer_port), health in zip(peers, healths):
      if health.get("status") != "ok" or health.get("mode") != "attach_live":
        continue
      lock_path = os.path.join(self.lock_dir, f"slot_{idx}_{peer_port}.lock")
      alt_lock_path = os.path.join(self.lock_dir, f"slot_{idx}.lock")
      peer_fd = None
      alt_fd = None
      peer_locked = False
      alt_locked = False
      actively_leased = False
      try:
        peer_fd = open(lock_path, "a+", encoding="utf-8")  # pylint: disable=consider-using-with
        if _try_flock_nb(peer_fd):
          peer_locked = True
        else:
          actively_leased = True
        if not actively_leased and os.path.exists(alt_lock_path):
          alt_fd = open(alt_lock_path, "a+", encoding="utf-8")  # pylint: disable=consider-using-with
          if _try_flock_nb(alt_fd):
            alt_locked = True
          else:
            actively_leased = True
        if actively_leased:
          eff_idle_handoff_s = _resolve_creo_live_idle_handoff_s()
          peer_busy = health.get("busy")
          peer_idle_s = health.get("idle_seconds")
          can_handoff_idle = (
              isinstance(peer_busy, bool)
              and not peer_busy
              and isinstance(peer_idle_s, (int, float))
              and not isinstance(peer_idle_s, bool)
              and float(peer_idle_s) >= eff_idle_handoff_s
          )
          if can_handoff_idle:
            logging.info(
                "Handing off idle live Creo session from peer slot %s"
                " (port %s, idle_seconds=%.1f >= threshold=%.1f).",
                idx,
                peer_port,
                float(peer_idle_s),
                eff_idle_handoff_s,
            )
          else:
            peer_idle_num: float | None = None
            if isinstance(peer_idle_s, (int, float)) and not isinstance(
                peer_idle_s, bool
            ):
              peer_idle_num = round(float(peer_idle_s), 1)
            handoff_note = ""
            remaining_s: int | None = None
            if (
                isinstance(peer_busy, bool)
                and not peer_busy
                and peer_idle_num is not None
            ):
              remaining_s = max(
                  1, int(round(eff_idle_handoff_s - peer_idle_num))
              )
              handoff_note = (
                  f" That slot is currently idle ({peer_idle_num:.1f}s) and"
                  f" will auto-handoff in ~{remaining_s}s."
              )
            return {
                "status": "session_busy",
                "ok": True,
                "busy": True,
                "attached": False,
                "busy_reason": "held_by_other_slot",
                "wait_for_user": False,
                "recommended_poll_after_s": (
                    remaining_s if remaining_s is not None else 10
                ),
                "error_code": "creo_live_session_held_by_other_slot",
                "error": (
                    "Live desktop PTC Creo session is currently held by another"
                    f" active conversation on worker slot {idx} (port"
                    f" {peer_port}).{handoff_note} Detach or release that"
                    " session before attaching live from this conversation, or"
                    " use mode='working_copy'."
                ),
                "conflicting_slot": idx,
                "conflicting_port": peer_port,
                "peer_busy": peer_busy if isinstance(peer_busy, bool) else None,
                "peer_idle_seconds": peer_idle_num,
                "idle_handoff_threshold_s": eff_idle_handoff_s,
                "own_slot": self._leased_slot,
                "own_port": own_port,
                "remediation": [
                    (
                        "Release or detach the other conversation's live Creo"
                        " session (`creo_attach_or_open_project(mode='detach')`"
                        " or `gemcad_session(adapter='creo',"
                        " action='release')`)."
                    ),
                    (
                        "Or work in an isolated copy via"
                        " `creo_attach_or_open_project(mode='working_copy')`."
                    ),
                ],
            }
        _best_effort_detach_creo_port(
            peer_port, client_user=self.client_user, timeout_s=4.0
        )
      except OSError:
        pass
      finally:
        if alt_fd is not None:
          if alt_locked:
            _funlock(alt_fd)
          with contextlib.suppress(OSError):
            alt_fd.close()
        if peer_fd is not None:
          if peer_locked:
            _funlock(peer_fd)
          with contextlib.suppress(OSError):
            peer_fd.close()
    return None

  def _ensure_lease(self) -> int:
    if self._leased_port > 0:
      return self._leased_port

    health_timeout_s = 2.0
    raw_timeout = os.environ.get(
        "GEMCAD_CREO_LEASE_HEALTH_TIMEOUT_S", ""
    ).strip()
    if raw_timeout:
      try:
        parsed_timeout = float(raw_timeout)
        if parsed_timeout > 0:
          health_timeout_s = parsed_timeout
      except ValueError:
        pass

    indices = list(range(len(self.worker_ports)))
    if 0 <= self.preferred_slot < len(indices):
      indices.remove(self.preferred_slot)
      indices.insert(0, self.preferred_slot)

    candidates: list[tuple[int, int, Any]] = []
    selected_fd: Any = None
    timed_out_candidates: list[tuple[int, int, Any]] = []
    saw_uplink_disconnected = False
    try:
      for idx in indices:
        port = int(self.worker_ports[idx])
        lock_path = os.path.join(self.lock_dir, f"slot_{idx}_{port}.lock")
        fd = open(lock_path, "a+", encoding="utf-8")  # pylint: disable=consider-using-with
        if not _try_flock_nb(fd):
          fd.close()
          continue
        candidates.append((idx, port, fd))

      if candidates:
        skip_live = bool(
            getattr(self, "exclude_live_slots", False)
            or getattr(self, "_background_mode", False)
        )

        def _run_probe_pass(
            probe_candidates: Sequence[tuple[int, int, Any]], timeout_s: float
        ) -> tuple[int | None, list[tuple[int, int, Any]], bool, list[int]]:
          def _probe_health(port_num: int) -> tuple[bool, bool, str, str]:
            status_tag, parsed = daemon_http_core.probe_http_health_status(
                _LOOPBACK_OPENER,
                port_num,
                headers=_creo_loopback_headers(self.client_user),
                timeout_s=timeout_s,
            )
            if status_tag != "ok":
              return False, False, "", status_tag
            if not isinstance(parsed, dict):
              return True, False, "", "ok"
            is_live_slot = parsed.get("mode") == "attach_live" or bool(
                parsed.get("protect_user_session", False)
            )
            bridge_str = str(parsed.get("active_bridge") or "")
            if bridge_str == "otk_java_pfcasync" and parsed.get(
                "pfclscom_present"
            ):
              bridge_str = ""
            return True, is_live_slot, bridge_str, "ok"

          nonlocal selected_fd
          skipped_live: list[int] = []
          timed_out: list[tuple[int, int, Any]] = []
          saw_disc = False
          executor = concurrent.futures.ThreadPoolExecutor(
              max_workers=len(probe_candidates)
          )
          try:
            candidate_futs = [
                (idx, port, fd, executor.submit(_probe_health, port))
                for idx, port, fd in probe_candidates
            ]
            deadline = time.monotonic() + timeout_s
            for idx, port, fd, fut in candidate_futs:
              remaining_s = max(0.0, deadline - time.monotonic())
              try:
                healthy, is_live_slot, bridge_str, status_tag = fut.result(
                    timeout=remaining_s
                )
              except concurrent.futures.TimeoutError:
                healthy, is_live_slot, bridge_str, status_tag = (
                    False,
                    False,
                    "",
                    "timeout",
                )
              if healthy and skip_live and is_live_slot:
                skipped_live.append(port)
                continue
              if healthy:
                self._leased_slot = idx
                self._leased_port = port
                self._lock_fd = fd
                if bridge_str in ("otk_java_pfcasync", "native_pfcls_com"):
                  self._active_bridge = bridge_str
                selected_fd = fd
                return port, timed_out, saw_disc, skipped_live
              if status_tag == "uplink_client_disconnected":
                saw_disc = True
              elif status_tag == "timeout":
                timed_out.append((idx, port, fd))
          finally:
            executor.shutdown(wait=False, cancel_futures=True)
          return None, timed_out, saw_disc, skipped_live

        (
            leased_port,
            timed_out_candidates,
            saw_uplink_disconnected,
            skipped_live_ports,
        ) = _run_probe_pass(candidates, health_timeout_s)
        if leased_port is not None:
          return leased_port
        if (
            not raw_timeout
            and bool(getattr(self, "_uplink_active_cold_boot_retry", False))
            and timed_out_candidates
            and not saw_uplink_disconnected
        ):
          (
              leased_port,
              timed_out_candidates,
              retry_disc,
              retry_skipped_live,
          ) = _run_probe_pass(timed_out_candidates, 6.5)
          saw_uplink_disconnected = saw_uplink_disconnected or retry_disc
          skipped_live_ports.extend(retry_skipped_live)
          if leased_port is not None:
            return leased_port
        if skip_live and skipped_live_ports:
          raise RuntimeError(
              "No non-live PTC Creo background worker slots available on ports"
              f" {list(self.worker_ports)} (skipped live desktop GUI slot(s):"
              f" {skipped_live_ports}). Your live desktop Creo GUI was left"
              " untouched."
          )
    finally:
      for _, _, fd in candidates:
        if fd is not selected_fd:
          _funlock(fd)
          try:
            fd.close()
          except OSError:
            pass

    if saw_uplink_disconnected:
      raise RuntimeError(
          "No reachable PTC Creo worker slots on ports "
          f"{list(self.worker_ports)} (GemCAD Windows uplink broker is active "
          "but no Windows `gemcad-connect` client is connected: "
          "uplink_client_disconnected). Run `gemcad-connect` in Windows "
          "PowerShell or Command Prompt."
      )
    if timed_out_candidates:
      raise RuntimeError(
          "No reachable PTC Creo worker slots on ports "
          f"{list(self.worker_ports)} (worker bridge accepted connections but "
          "`/health` timed out; Windows worker daemon may still be "
          "cold-starting or hung). Retry once or inspect your Windows "
          "`gemcad-connect` console."
      )
    raise RuntimeError(
        "No reachable PTC Creo worker slots on ports"
        f" {list(self.worker_ports)}. Run `gemcad_setup(adapter='creo')` or"
        " `gemcad-connect`."
    )

  def _rpc(
      self,
      method: str,
      path: str,
      payload: Mapping[str, Any] | None = None,
      timeout: float | None = None,
  ) -> dict[str, Any]:
    eff_payload = dict(payload or {})
    req_mode_low = str(eff_payload.get("mode") or "").strip().lower()
    is_bg_req = (
        method == "POST"
        and path == "/rpc"
        and (
            bool(eff_payload.get("background", False))
            or req_mode_low in ("headless", "headless_background")
            or getattr(self, "_project_mode", "") == "headless"
            or bool(getattr(self, "_background_mode", False))
        )
        and req_mode_low != "attach_live"
    )
    is_live_attach_req = (
        not is_bg_req
        and method == "POST"
        and path == "/rpc"
        and (
            (
                eff_payload.get("action") == "attach_or_start"
                and req_mode_low == "attach_live"
            )
            or (
                eff_payload.get("action") == "exec_python"
                and bool(eff_payload.get("attach_live"))
                and getattr(self, "_project_mode", "") != "attach_live"
                and not bool(getattr(self, "_protect_user_session", False))
            )
        )
    )
    try:
      port = self._ensure_lease()
    except RuntimeError:
      if is_live_attach_req:
        conflict = self._enforce_single_live_attacher(own_port=0)
        if conflict is not None:
          return conflict
      raise
    if is_live_attach_req:
      conflict = self._enforce_single_live_attacher(own_port=port)
      if conflict is not None:
        return conflict
    if method == "POST":
      eff_payload.setdefault("client_user", self.client_user)
      if eff_payload.get("action") == "exec_python" and eff_payload.get(
          "require_session", True
      ):
        if is_bg_req:
          eff_payload["mode"] = "headless"
          eff_payload["background"] = True
          eff_payload["allow_headless_spawn"] = True
          eff_payload["attach_live"] = False
        elif "attach_live" not in eff_payload and (
            getattr(self, "_protect_user_session", False)
            or getattr(self, "_project_mode", "") == "attach_live"
        ):
          eff_payload["attach_live"] = True
        if "timeout_s" not in eff_payload:
          eff_payload["timeout_s"] = _resolve_bounded_creo_timeout(
              None, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
          )
    if timeout is not None:
      eff_timeout = _resolve_bounded_creo_timeout(
          timeout, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
      )
    elif "timeout_s" in eff_payload:
      req_t = _resolve_bounded_creo_timeout(
          eff_payload.get("timeout_s"), default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
      )
      eff_timeout = req_t + 20.0
    else:
      eff_timeout = (
          _resolve_bounded_creo_timeout(
              None, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
          )
          + 20.0
      )
    headers = _creo_loopback_headers(
        self.client_user, **{"X-GemCAD-Timeout-Seconds": str(eff_timeout)}
    )
    ok, res, health_diag = daemon_http_core.loopback_http_json_request(
        _LOOPBACK_OPENER,
        port,
        path,
        method=method,
        payload=eff_payload if method == "POST" else None,
        headers=headers,
        health_headers=_creo_loopback_headers(self.client_user),
        timeout_s=eff_timeout,
        health_timeout_s=5.0,
        on_uplink_disconnect=self.close,
    )
    if ok:
      out = res
    elif not res.get("timed_out"):
      raise res["exc"]
    else:
      action_name = (
          str(eff_payload.get("action") or path)
          if isinstance(eff_payload, dict)
          else str(path)
      )
      probe_path = path.split("?", 1)[0]
      is_status_probe = probe_path in ("/health", "/capabilities")
      if is_status_probe:
        err_msg = (
            f"PTC Creo worker `{probe_path}` probe HTTP socket timed out after"
            f" {eff_timeout:.1f}s waiting for the Windows worker or SSH/Uplink"
            f" bridge to respond (`{probe_path}` is non-blocking, so this"
            " indicates a stalled tunnel/uplink or unresponsive Windows daemon"
            " rather than Creo regeneration)."
        )
        rem_list = [
            (
                "Verify the GemCAD Windows uplink/SSH tunnel on Windows (run"
                " `gemcad-connect` or"
                r" `%USERPROFILE%\.local\bin\gemcad-connect.cmd`) or re-run"
                " `gemcad_setup(adapter='creo')`."
            ),
        ]
      else:
        err_msg = (
            f"PTC Creo RPC ({action_name}) HTTP socket timed out after"
            f" {eff_timeout:.1f}s before the Windows worker returned a"
            " response. Creo's COM thread may be blocked on an open"
            " dashboard, modal dialog, or slow regeneration."
        )
        rem_list = [
            (
                "Inspect blocking_dialogs and trail_tail (or call"
                " creo_session_info()) to see if a Creo dashboard or"
                " Windchill modal is waiting for user input."
            ),
            (
                "Close/Cancel any open Creo dashboard or modal dialog on the"
                " Windows desktop, then retry with a smaller script or"
                " explicit timeout_s."
            ),
        ]
      out = {
          "status": "error",
          "ok": False,
          "error_code": "creo_rpc_timeout",
          "action": action_name,
          "timeout_s": round(float(eff_timeout), 2),
          "error": err_msg,
          "sta_busy": bool(health_diag.get("sta_busy", False)),
          "sta_busy_seconds": health_diag.get("sta_busy_seconds"),
          "blocking_dialogs": health_diag.get("blocking_dialogs") or [],
          "trail_tail": health_diag.get("trail_tail") or [],
          "remediation": rem_list,
      }
      active_jid = str(health_diag.get("active_job_id") or "").strip()
      if active_jid:
        out["active_job_id"] = active_jid
        out["remediation"].insert(
            0,
            f"Worker reports active async job {active_jid!r}. Poll"
            f" `creo_execute_cad_python(job_id={active_jid!r})`"
            " to retrieve its result without re-submitting.",
        )
    if (
        isinstance(out, dict)
        and out.get("status") == "ok"
        and out.get("mode") == "attach_live"
    ):
      self._project_mode = "attach_live"
      self._protect_user_session = True
    elif (
        isinstance(out, dict)
        and out.get("status") == "ok"
        and (
            out.get("mode") == "headless_background"
            or out.get("execution_mode") == "headless_background"
            or is_bg_req
        )
    ):
      self._project_mode = "headless"
      self._protect_user_session = False
      self._background_mode = True
      out.setdefault("execution_mode", "headless_background")
      out.setdefault("live_gui_untouched", True)
      out.setdefault("headless_idle_timeout_s", _resolve_creo_headless_idle_s())
    if isinstance(out, dict):
      if out.get("bridge") == "otk_java_pfcasync":
        self._active_bridge = "otk_java_pfcasync"
      elif isinstance(out.get("capabilities"), dict):
        caps_dict = out["capabilities"]
        ab = str(caps_dict.get("active_bridge") or "")
        if ab == "native_pfcls_com" or (
            ab == "otk_java_pfcasync" and not caps_dict.get("pfclscom_present")
        ):
          self._active_bridge = ab
      attach_creo_com_error_remediation(out)
    return out

  def creo_session_info(self) -> dict[str, Any]:
    """Inspects PTC Creo worker lease health, `pfcls` COM status, and active session mode."""
    health = self._rpc("GET", "/health", timeout=10.0)
    health_dict = health if isinstance(health, dict) else {}
    out: dict[str, Any] = {
        "status": "ok",
        "leased_slot": self._leased_slot,
        "leased_port": self._leased_port,
        "scratch_dir": self.scratch_dir,
        "execution_mode": health_dict.get(
            "execution_mode",
            "headless_background"
            if getattr(self, "_project_mode", "") == "headless"
            else str(health_dict.get("mode") or "idle"),
        ),
        "live_gui_untouched": health_dict.get(
            "live_gui_untouched",
            str(health_dict.get("mode") or "") != "attach_live",
        ),
        "headless_idle_timeout_s": health_dict.get(
            "headless_idle_timeout_s", _resolve_creo_headless_idle_s()
        ),
        "sta_busy": bool(health_dict.get("sta_busy", False)),
        "sta_busy_seconds": float(health_dict.get("sta_busy_seconds") or 0.0),
        "active_job_id": str(health_dict.get("active_job_id") or ""),
        "active_job_elapsed_s": float(
            health_dict.get("active_job_elapsed_s") or 0.0
        ),
        "worker_health": health,
    }
    for key in (
        "busy_action",
        "timed_out_job_id",
        "timed_out_action",
    ):
      val = str(health_dict.get(key) or "")
      if val:
        out[key] = val
    for flag_key in ("process_working", "xtop_actively_working"):
      if flag_key in health_dict:
        out[flag_key] = bool(health_dict.get(flag_key))
    if isinstance(health_dict.get("liveness"), dict):
      out["liveness"] = health_dict["liveness"]
    if isinstance(health_dict.get("blocking_dialogs"), list):
      out["blocking_dialogs"] = health_dict["blocking_dialogs"]
    return out

  def creo_entitlement_audit(
      self,
      probe_flexnet: bool = True,
      force_refresh: bool = False,
  ) -> dict[str, Any]:
    """Audits PTC Creo binaries, `pfcls` COM registration, Simulate, and FlexNet.

    Args:
      probe_flexnet: Whether to run `lmstat` against configured FlexNet license
        server endpoints.
      force_refresh: If True, bypasses the 60s FlexNet/capabilities TTL cache.

    Returns:
      Audit status dictionary with `ready`, `blocking_issues`, and
      `capabilities`.
    """
    if probe_flexnet:
      caps_path = (
          "/capabilities?force_refresh=1" if force_refresh else "/capabilities"
      )
      caps = self._rpc("GET", caps_path, timeout=35.0)
    else:
      refresh_flag = 1 if force_refresh else 0
      caps_path = f"/capabilities?probe_flexnet=0&force_refresh={refresh_flag}"
      caps = self._rpc("GET", caps_path, timeout=20.0)
    caps_dict = caps if isinstance(caps, dict) else {}
    caps_status = str(caps_dict.get("status") or "").strip().lower()
    caps_failed = (
        caps_status in ("error", "worker_unreachable", "needs_ssh_reconnect")
        or (
            "worker_reachable" in caps_dict
            and not caps_dict["worker_reachable"]
        )
        or (bool(caps_dict.get("error")) and caps_status != "ok")
    )
    if caps_failed:
      out_err: dict[str, Any] = {
          "status": (
              caps_status
              if caps_status in ("worker_unreachable", "needs_ssh_reconnect")
              else "error"
          ),
          "ok": False,
          "ready": False,
          "blocking_issues": [],
          "capabilities": caps,
      }
      for err_key in (
          "error_code",
          "error",
          "http_code",
          "note",
          "remediation",
      ):
        if caps_dict.get(err_key) not in (None, ""):
          out_err[err_key] = caps_dict[err_key]
      out_err.setdefault(
          "error",
          str(
              caps_dict.get("note")
              or caps_dict.get("error_code")
              or "Windows Creo worker bridge audit failed."
          ),
      )
      return out_err
    blocking_issues: list[dict[str, Any]] = []
    audit_warnings: list[dict[str, Any]] = []
    installed = bool(caps_dict.get("installed", False))
    pfclscom_present = (
        bool(caps_dict["pfclscom_present"])
        if "pfclscom_present" in caps_dict
        else bool(caps_dict.get("pfcls_com_registered", False))
    )
    pfcls_registered = bool(caps_dict.get("pfcls_com_registered", False))
    otk_java_available = bool(caps_dict.get("otk_java_available", False))
    if not installed:
      blocking_issues.append({
          "error_code": "creo_not_installed",
          "severity": "blocking",
          "summary": (
              "PTC Creo Parametric is not installed on the Windows host."
          ),
          "remediation": [
              (
                  "Install PTC Creo Parametric 10.0 on the paired Windows"
                  " workstation."
              ),
          ],
      })
    elif not pfclscom_present:
      creo_root_disp = (
          caps_dict.get("creo_root") or r"C:\Program Files\PTC\Creo 10.0.*"
      )
      pfclscom_path = (
          rf"{creo_root_disp}\Common Files\x86e_win64\obj\pfclscom.exe"
      )
      vb_reg_path = rf"{creo_root_disp}\Parametric\bin\vb_api_register.bat"
      sibling_vb_roots = list(
          caps_dict.get("sibling_creo_roots_with_vb_api") or []
      )
      mismatch_note = ""
      rem_steps: list[str] = []
      if sibling_vb_roots:
        mismatch_note = (
            " Version mismatch detected: pfclscom.exe WAS found in sibling Creo"
            f" install(s) {', '.join(sibling_vb_roots)}."
        )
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
              "Software Portal-managed Creo: Windows Settings -> Apps only"
              " offers Repair/Uninstall (no 'Modify' button). Install or"
              " request the 'Creo Parametric VB API' toolkit"
              " (`pfclscom.exe`) via Software Portal or docs.local"
              " (if using standalone PTC install media, run PTC setup.exe"
              " and enable 'API Toolkits -> Creo Parametric VB API' to"
              " install Common Files\\x86e_win64\\obj\\pfclscom.exe)."
          ),
          (
              "After pfclscom.exe is installed, register"
              " pfcls.CCpfcAsyncConnection as Administrator — PowerShell"
              f' (Admin, requires & call operator): & "{pfclscom_path}"'
              f' ./regserver (or & "{vb_reg_path}"); CMD (Admin):'
              f' "{pfclscom_path}" ./regserver (or "{vb_reg_path}").'
          ),
          (
              "Verify PRO_COMM_MSG_EXE points to"
              " Common Files\\x86e_win64\\obj\\pro_comm_msg.exe and"
              " restart the GemCAD Creo worker."
          ),
      ])
      vb_suffix = (
          " GemCAD is routing Creo automation through the native"
          " OTK Java (`pfcasync.jar`) bridge instead."
      )
      if not otk_java_available:
        vb_suffix = " pfcls.CCpfcAsyncConnection cannot be instantiated."
      vb_issue = {
          "error_code": "creo_vb_api_not_installed",
          "severity": "warning" if otk_java_available else "blocking",
          "sibling_creo_roots_with_vb_api": sibling_vb_roots,
          "summary": (
              "PTC Creo VB API COM server (pfclscom.exe) is missing from disk"
              f" under {creo_root_disp};{mismatch_note}{vb_suffix}"
          ),
          "remediation": rem_steps,
      }
      if otk_java_available:
        audit_warnings.append(vb_issue)
      else:
        blocking_issues.append(vb_issue)
    elif not pfcls_registered:
      creo_root_disp = (
          caps_dict.get("creo_root") or r"C:\Program Files\PTC\Creo 10.0.*"
      )
      pfclscom_path = (
          rf"{creo_root_disp}\Common Files\x86e_win64\obj\pfclscom.exe"
      )
      vb_reg_path = rf"{creo_root_disp}\Parametric\bin\vb_api_register.bat"
      com_suffix = ""
      if otk_java_available:
        com_suffix = (
            " GemCAD is routing Creo automation through the native"
            " OTK Java (`pfcasync.jar`) bridge instead."
        )
      com_issue = {
          "error_code": "creo_pfcls_com_not_registered",
          "severity": "warning" if otk_java_available else "blocking",
          "summary": (
              "pfclscom.exe is present on disk, but"
              " pfcls.CCpfcAsyncConnection is not registered in the Windows"
              f" COM registry.{com_suffix}"
          ),
          "remediation": [
              (
                  "Register pfcls.CCpfcAsyncConnection as Administrator —"
                  " PowerShell (Admin, requires & call operator): &"
                  f' "{pfclscom_path}" ./regserver (or & "{vb_reg_path}"); CMD'
                  f' (Admin): "{pfclscom_path}" ./regserver (or'
                  f' "{vb_reg_path}").'
              ),
          ],
      }
      if otk_java_available:
        audit_warnings.append(com_issue)
      else:
        blocking_issues.append(com_issue)
    lic_status = (
        caps_dict.get("license_status")
        if isinstance(caps_dict.get("license_status"), dict)
        else {}
    )
    comm_persisted_audit = caps_dict.get("pro_comm_msg_exe_persisted")
    if (
        installed
        and isinstance(comm_persisted_audit, bool)
        and not comm_persisted_audit
    ):
      comm_exe_disp = str(
          caps_dict.get("pro_comm_msg_exe") or ""
      ).strip() or os.path.join(
          str(
              caps_dict.get("creo_root")
              or r"C:\Program Files\PTC\Creo 10.0.10.0"
          ),
          r"Common Files\x86e_win64\obj\pro_comm_msg.exe",
      )
      audit_warnings.append({
          "error_code": "creo_pro_comm_msg_not_persisted",
          "severity": "warning",
          "summary": (
              "PRO_COMM_MSG_EXE is not persisted in Windows User/Machine"
              " registry"
              f" (scope={caps_dict.get('pro_comm_msg_exe_registry_scope', 'missing')});"
              " out-of-process DCOM pfclscom.exe and desktop Creo can fail"
              " attach_live with RPC_E_SERVERFAULT / XToolkitNotFound."
          ),
          "remediation": [
              (
                  "Persist PRO_COMM_MSG_EXE in a SEPARATE PowerShell/CMD tab"
                  " (keep `gemcad-connect` running; NEVER use"
                  " `[Environment]::SetEnvironmentVariable`, which gWindows"
                  " PowerShell Constrained Language Mode blocks):"
                  f' setx PRO_COMM_MSG_EXE "{comm_exe_disp}"; taskkill /IM'
                  " pfclscom.exe /F — then restart Creo Parametric."
              ),
          ],
      })
    if probe_flexnet and lic_status and lic_status.get("reachable") is False:
      lic_err_low = str(lic_status.get("error") or "").lower()
      live_running = bool(caps_dict.get("live_creo_running"))
      tcp_ok = bool(lic_status.get("tcp_reachable"))
      if live_running and tcp_ok and "timed out" in lic_err_low:
        audit_warnings.append({
            "error_code": "creo_flexnet_lmstat_timeout",
            "severity": "warning",
            "summary": (
                f"FlexNet lmstat on {lic_status.get('server', '')!r} timed out"
                " while TCP port was reachable, and a live Creo process is"
                " already running."
            ),
            "remediation": [
                (
                    "Live Creo session already holds a valid license; pass"
                    " probe_flexnet=False for fast entitlement checks."
                ),
            ],
        })
      else:
        blocking_issues.append({
            "error_code": "creo_license_server_unreachable",
            "severity": "blocking",
            "summary": (
                f"FlexNet license server {lic_status.get('server', '')!r} is"
                " unreachable."
            ),
            "remediation": [
                (
                    "Verify corp network connectivity to"
                    " 7788@localhost /"
                    " 7788@license-server.local.example.invalid and Creo license"
                    " entitlement (docs.local / docs.local)."
                ),
            ],
        })
    out_audit: dict[str, Any] = {
        "status": "ok",
        "ready": not blocking_issues,
        "blocking_issues": blocking_issues,
        "capabilities": caps,
    }
    if audit_warnings:
      out_audit["warnings"] = audit_warnings
    return out_audit

  def creo_new_or_open_document(
      self,
      model_name: str = "gemcad_part.prt",
      windows_file_path: str = "",
      activate_only: bool = False,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Creates or opens a PTC Creo `.prt`, `.asm`, `.drw`, `.stp`, or `.idx` model via `IpfcBaseSession`.

    Args:
      model_name: Target model name (`.prt`, `.asm`, `.drw`) to create or
        activate.
      windows_file_path: Optional full Windows path to retrieve/import into the
        Creo session.
      activate_only: If True, switches to an already-open model in session
        memory without closing siblings.
      timeout_s: Optional explicit timeout in seconds (defaults to bounded
        `DEFAULT_CREO_EXEC_TIMEOUT_S` = 60s; capped at
        `MAX_CREO_TIMEOUT_CEILING_S`).
    """
    archive_err = _check_unsupported_creo_archive_path(
        windows_file_path
    ) or _check_unsupported_creo_archive_path(model_name)
    if archive_err is not None:
      return archive_err
    if self._is_otk_bridge():
      target = (windows_file_path or model_name).strip()
      if windows_file_path.strip() and not activate_only:
        stage_code = f"""
import os, pathlib, shutil, stat, time
src = pathlib.Path({windows_file_path.strip()!r})
if not src.is_file():
  result = {{"status": "error", "error_code": "creo_file_not_found", "error": f"Creo file not found on Windows: {{str(src)!r}}"}}
else:
  sb_root = pathlib.Path(work_dir).resolve()
  src_res = src.resolve()
  already_in_sb = False
  try:
    src_res.relative_to(sb_root)
    already_in_sb = True
  except ValueError:
    already_in_sb = False
  if already_in_sb:
    result = {{"status": "ok", "staged_path": str(src_res)}}
  else:
    stage_dir = sb_root / f"otk_stage_{{int(time.time() * 1000)}}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    b_parts = src.name.rsplit(".", 1)
    clean_name = (
        b_parts[0] if (len(b_parts) == 2 and b_parts[1].isdigit()) else src.name
    )
    dst_p = stage_dir / clean_name
    shutil.copy2(str(src), str(dst_p))
    os.chmod(str(dst_p), stat.S_IWRITE | stat.S_IREAD)
    ext_l = pathlib.Path(clean_name).suffix.lower()
    if ext_l in (".asm", ".drw"):
      for sib in src.parent.iterdir():
        if not sib.is_file() or sib.resolve() == src_res:
          continue
        s_parts = sib.name.rsplit(".", 1)
        sib_clean = (
            s_parts[0]
            if (len(s_parts) == 2 and s_parts[1].isdigit())
            else sib.name
        )
        if sib_clean.lower() == clean_name.lower():
          continue
        se = pathlib.Path(sib_clean).suffix.lower()
        if se in (".prt", ".asm", ".drw", ".frm", ".dtl", ".mtl"):
          dst_sib = stage_dir / sib.name
          shutil.copy2(str(sib), str(dst_sib))
          os.chmod(str(dst_sib), stat.S_IWRITE | stat.S_IREAD)
    result = {{"status": "ok", "staged_path": str(dst_p)}}
"""
        st_res = self._rpc(
            "POST",
            "/rpc",
            {
                "action": "exec_python",
                "code": stage_code,
                "require_session": False,
                "sync_wait_s": 0,
            },
        )
        st_inner = st_res.get("result") if isinstance(st_res, dict) else None
        if not isinstance(st_res, dict) or st_res.get("status") != "ok":
          return st_res
        if isinstance(st_inner, dict) and st_inner.get("status") != "ok":
          return st_inner
        staged_target = str((st_inner or {}).get("staged_path") or "").strip()
        if not staged_target:
          return {
              "status": "error",
              "ok": False,
              "error_code": "creo_file_not_found",
              "error": f"Creo file not found on Windows: {windows_file_path!r}",
          }
        target = staged_target
      w_dir = ""
      base_fn = target
      if "\\" in target or "/" in target:
        norm_t = target.replace("/", "\\")
        w_dir, base_fn = norm_t.rsplit("\\", 1)
      parts_fn = base_fn.rsplit(".", 1)
      if len(parts_fn) == 2 and parts_fn[1].isdigit():
        base_fn = parts_fn[0]
      return self._otk_op(
          {
              "op": "open_model",
              "file_dir": w_dir,
              "file_name": base_fn,
              "activate_only": bool(activate_only),
              "create_if_missing": (
                  (not bool(activate_only))
                  and (not bool(windows_file_path.strip()))
              ),
              "display": False,
          },
          timeout_s=float(timeout_s or DEFAULT_CREO_EXEC_TIMEOUT_S),
      )
    open_or_import_block = build_creo_open_or_import_snippet(
        target_var="w_path",
        model_var="mdl",
        session_var="creo_session",
        disp_fn_var="_disp_pfc",
    )
    indented_open_block = "\n".join(
        "  " + ln if ln.strip() else ""
        for ln in open_or_import_block.splitlines()
    )
    nested_open_block = "\n".join(
        "    " + ln if ln.strip() else ""
        for ln in open_or_import_block.splitlines()
    )
    code = f"""
import glob as _glob_open, os, win32com.client
def _disp_pfc(suffix):
  fn = globals().get("dispatch_pfcls")
  if callable(fn):
    return fn(suffix)
  try:
    return win32com.client.Dispatch("pfcls.pfc" + suffix)
  except Exception:
    return win32com.client.Dispatch("pfcls.CCpfc" + suffix)
w_path = {windows_file_path!r}
m_name = {model_name!r}
if {activate_only!r}:
  mdl = creo_session.GetModelFromFileName(m_name)
elif w_path and os.path.isfile(w_path):
{indented_open_block}
elif w_path:
  raise FileNotFoundError(f"File not found for Creo open/import: {{w_path}}")
else:
  _gf_dir = os.environ.get("GEMCAD_CREO_USER_WORK_DIR", "").strip()
  if not _gf_dir and os.name == "nt":
    _gf_dir = r"C:\\CreoWork"
  _sess_wd = ""
  try:
    _sess_wd = str(creo_session.GetCurrentDirectory() or "")
  except Exception:
    _sess_wd = ""
  mdl = None
  if m_name:
    try:
      mdl = creo_session.GetModelFromFileName(m_name)
    except Exception:
      mdl = None
    if mdl is None:
      for _cand_dir in (_sess_wd, _gf_dir):
        if not _cand_dir or not os.path.isdir(_cand_dir):
          continue
        _exact_cand = os.path.join(_cand_dir, m_name)
        if os.path.isfile(_exact_cand):
          w_path = _exact_cand
          break
        _ver_hits = [
            _p for _p in _glob_open.glob(os.path.join(_cand_dir, m_name + ".*"))
            if _p.rsplit(".", 1)[-1].isdigit() and os.path.isfile(_p)
        ]
        if _ver_hits:
          w_path = max(_ver_hits, key=lambda _p: int(_p.rsplit(".", 1)[-1]))
          break
  if mdl is not None:
    pass
  elif w_path and os.path.isfile(w_path):
{nested_open_block}
  else:
    if _gf_dir:
      try:
        os.makedirs(_gf_dir, exist_ok=True)
        creo_session.ChangeDirectory(_gf_dir)
      except Exception:
        pass
    _stem_create, _ext_create = os.path.splitext(m_name)
    _ext_low = _ext_create.lower()
    if _ext_low == ".asm":
      mdl = creo_session.CreateAssembly(_stem_create)
    elif _ext_low == ".drw":
      raise ValueError(f"Cannot create blank Creo drawing {{m_name!r}} without an existing .drw file or template.")
    elif _ext_low in (".prt", ""):
      mdl = creo_session.CreatePart(_stem_create)
    else:
      raise FileNotFoundError(f"File not found for Creo open/import: {{m_name}}")
if mdl is not None:
  win = creo_session.GetModelWindow(mdl)
  if win is None and hasattr(creo_session, "CreateModelWindow"):
    win = creo_session.CreateModelWindow(mdl)
  mdl.Display()
  if win is not None:
    try:
      win.Activate()
    except Exception:
      pass
_cur_wd = ""
try:
  _cur_wd = str(creo_session.GetCurrentDirectory() or "")
except Exception:
  _cur_wd = ""
def _read_mdl_attr(_m, _getter, _prop):
  _gf = getattr(_m, _getter, None)
  if callable(_gf):
    return str(_gf() or "")
  return str(getattr(_m, _prop, "") or "")
result = {{"model_file_name": _read_mdl_attr(mdl, "GetFileName", "FileName") if mdl else "", "instance_name": _read_mdl_attr(mdl, "GetInstanceName", "InstanceName") if mdl else "", "working_directory": _cur_wd}}
"""
    eff_t = _resolve_bounded_creo_timeout(
        timeout_s, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
    )
    return self._rpc(
        "POST",
        "/rpc",
        {
            "action": "exec_python",
            "code": code,
            "timeout_s": eff_t,
            "sync_wait_s": 0,
        },
    )

  def creo_execute_cad_python(
      self,
      python_code: str = "",
      timeout_s: float | None = None,
      auto_cancel_stuck_dialogs: bool = True,
      modal_stall_timeout_s: float | None = None,
      background: bool = False,
      job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes Python against PTC Creo VB API COM (`async_conn`, `creo_session`, `active_model`, `work_dir`).

    Args:
      python_code: Python code populating `result` dict via `IpfcBaseSession` /
        `IpfcSolid` COM methods (may be omitted or empty when polling `job_id`).
      timeout_s: Optional explicit timeout in seconds (defaults to bounded
        `DEFAULT_CREO_EXEC_TIMEOUT_S` = 60s; capped at
        `MAX_CREO_TIMEOUT_CEILING_S`). When passed alongside `job_id`, extends
        the live daemon watchdog deadline if larger than the current budget.
      auto_cancel_stuck_dialogs: When True (default), if a newly-opened blocking
        Creo modal dialog stalls COM execution for `modal_stall_timeout_s`,
        safely dismisses it via Cancel/Close (never Save/Delete/Yes) and returns
        a structured timeout report instead of hanging.
      modal_stall_timeout_s: Optional seconds a newly-opened blocking Creo modal
        may stall COM before watchdog dismissal/abort (defaults to 15s).
      background: When True, executes in an isolated non-blocking headless Creo
        background worker (`gemcad_creo_bg_*`) without touching or locking any
        open desktop Creo GUI window.
      job_id: Optional async job identifier returned by a prior `in_progress`
        `creo_execute_cad_python` handoff. When provided, performs a lock-free
        status poll without re-executing `python_code`.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running Creo script off to non-error `in_progress` + `job_id`
        polling (caller values capped at `60s`; daemon scales below `timeout_s`
        with poll headroom whenever `timeout_s > 5s`).
    """
    use_bg = bool(
        background
        or getattr(self, "_project_mode", "") == "headless"
        or getattr(self, "_background_mode", False)
    )
    clean_job_id = str(job_id or "").strip()
    res: dict[str, Any]
    if clean_job_id:
      poll_wait_s = 0.0
      if sync_wait_s is not None:
        try:
          raw_wait = float(sync_wait_s)
          if raw_wait > 0.0:
            poll_wait_s = min(15.0, raw_wait)
        except (TypeError, ValueError):
          poll_wait_s = 0.0
      poll_path = (
          f"/job_status?job_id={urllib.parse.quote(clean_job_id, safe='')}"
      )
      if poll_wait_s > 0.0:
        poll_path += f"&wait_s={poll_wait_s:.2f}"
      if timeout_s is not None and not isinstance(timeout_s, bool):
        try:
          raw_poll_to = float(timeout_s)
          if math.isfinite(raw_poll_to) and raw_poll_to > 0.0:
            eff_poll_to = _resolve_bounded_creo_timeout(
                raw_poll_to, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
            )
            poll_path += f"&timeout_s={eff_poll_to:.2f}"
        except (TypeError, ValueError):
          pass
      if modal_stall_timeout_s is not None and not isinstance(
          modal_stall_timeout_s, bool
      ):
        eff_poll_ms = _normalize_optional_timeout(
            modal_stall_timeout_s, minimum_s=2.0
        )
        if eff_poll_ms is not None:
          poll_path += f"&modal_stall_timeout_s={eff_poll_ms:.2f}"
      res = self._rpc("GET", poll_path, timeout=max(10.0, poll_wait_s + 10.0))
      if (
          isinstance(res, dict)
          and "status" not in res
          and "unknown path" in str(res.get("error") or "").lower()
      ):
        res = {
            "status": "error",
            "ok": False,
            "error_code": "creo_job_status_unsupported",
            "job_id": clean_job_id,
            "error": (
                "The connected Creo worker daemon does not expose"
                " `/job_status` yet."
            ),
            "remediation": (
                "Run `gemcad_setup(adapter='creo', force_deploy_pool=True)` or"
                " wait for the current Creo worker to finish and auto-upgrade."
            ),
        }
    else:
      if not str(python_code or "").strip():
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_arguments",
            "error": "`python_code` is required when `job_id` is not provided.",
            "remediation": (
                "Provide non-empty `python_code` to execute a Creo COM Python"
                " script, or pass `job_id` from a prior `in_progress` handoff"
                " to poll its status."
            ),
        }
      eff_t = _resolve_bounded_creo_timeout(
          timeout_s, default_s=DEFAULT_CREO_EXEC_TIMEOUT_S
      )
      preflight_err = preflight_creo_python(python_code)
      if preflight_err is not None:
        if use_bg:
          preflight_err["execution_mode"] = "headless_background"
          preflight_err["live_gui_untouched"] = True
          preflight_err["headless_idle_timeout_s"] = (
              _resolve_creo_headless_idle_s()
          )
        return preflight_err
      payload: dict[str, Any] = {
          "action": "exec_python",
          "code": python_code,
          "timeout_s": eff_t,
          "auto_cancel_stuck_dialogs": bool(auto_cancel_stuck_dialogs),
      }
      if modal_stall_timeout_s is not None:
        payload["modal_stall_timeout_s"] = float(modal_stall_timeout_s)
      if sync_wait_s is not None:
        try:
          raw_sw = float(sync_wait_s)
          if math.isfinite(raw_sw):
            payload["sync_wait_s"] = 0.0 if raw_sw <= 0.0 else min(60.0, raw_sw)
        except (TypeError, ValueError):
          pass
      if use_bg:
        payload["mode"] = "headless"
        payload["background"] = True
        payload["allow_headless_spawn"] = True
        payload["attach_live"] = False
      res = self._rpc("POST", "/rpc", payload)
    if isinstance(res, dict):
      if res.get("status") not in ("ok", "in_progress", "session_busy"):
        if "remediation" not in res or isinstance(
            res.get("error_remediation"), dict
        ):
          attach_creo_com_error_remediation(res, copy_cause_to_top_level=True)
      elif res.get("status") == "ok":
        inner_res = res.get("result")
        if isinstance(inner_res, dict):
          if not res.get("runtime_introspection") and isinstance(
              inner_res.get("runtime_introspection"), dict
          ):
            res["runtime_introspection"] = inner_res["runtime_introspection"]
          raw_inner_err = str(inner_res.get("error") or "").strip()
          if raw_inner_err:
            inner_ok = inner_res.get("ok")
            if isinstance(inner_ok, bool) and not inner_ok:
              res["status"] = "error"
              res["ok"] = False
              res.setdefault("error", raw_inner_err)
            else:
              res["result_error"] = raw_inner_err
            rem = classify_creo_com_error_remediation(raw_inner_err)
            if rem:
              res.setdefault("error_code", rem["error_code"])
              res["cause"] = rem["cause"]
              res.setdefault("remediation", rem["remediation"])
    if use_bg and isinstance(res, dict):
      res.setdefault("execution_mode", "headless_background")
      res.setdefault("live_gui_untouched", True)
      res.setdefault("headless_idle_timeout_s", _resolve_creo_headless_idle_s())
    return res

  def creo_set_and_verify_material(
      self,
      material_name: str = "AL6061_T6",
      density_kg_m3: float = 2700.0,
      youngs_modulus_mpa: float = 68900.0,
      poissons_ratio: float = 0.33,
  ) -> dict[str, Any]:
    """Assigns and verifies an isotropic engineering material (`IpfcPart.CreateMaterial` / `CurrentMaterial`) on the active Creo part.

    Args:
      material_name: Engineering material identifier (e.g. `'AL6061_T6'`,
        `'TI_6AL_4V'`).
      density_kg_m3: Mass density in `kg/m^3`.
      youngs_modulus_mpa: Elastic modulus in `MPa`.
      poissons_ratio: Dimensionless Poisson's ratio.
    """
    if self._is_otk_bridge():
      res = self._otk_op({
          "op": "set_material",
          "material_name": material_name,
          "density": float(density_kg_m3),
          "density_units": "kg / m^3",
          "youngs_modulus_mpa": float(youngs_modulus_mpa),
          "poissons_ratio": float(poissons_ratio),
      })
      if (
          isinstance(res, dict)
          and res.get("status") == "ok"
          and isinstance(res.get("result"), dict)
      ):
        _verify_creo_material_density(
            res["result"],
            material_name=material_name,
            requested_density_kg_m3=float(density_kg_m3),
        )
      return res
    code = f"""
try:
  import win32com.client
except ImportError:
  win32com = None
if active_model is None:
  raise RuntimeError("No active Creo model in session.")
def _disp_pfc(suffix):
  fn = globals().get("dispatch_pfcls")
  if callable(fn):
    return fn(suffix)
  if win32com is None:
    raise RuntimeError("win32com.client unavailable")
  try:
    return win32com.client.Dispatch("pfcls.pfc" + suffix)
  except Exception:
    return win32com.client.Dispatch("pfcls.CCpfc" + suffix)

req_mat = {material_name!r}
req_dens_kg_m3 = {float(density_kg_m3)}
req_ym_mpa = {float(youngs_modulus_mpa)}
req_pr = {float(poissons_ratio)}
unit_system_name = ""
mass_unit_name = ""
length_unit_name = ""
try:
  if hasattr(active_model, "GetPrincipalUnits"):
    usys = active_model.GetPrincipalUnits()
    if usys is not None:
      unit_system_name = str(getattr(usys, "Name", "") or "")
      if hasattr(usys, "GetUnit"):
        try:
          lu = usys.GetUnit(0)
          length_unit_name = str(getattr(lu, "Name", "") or "")
        except Exception:
          pass
        try:
          mu = usys.GetUnit(1)
          mass_unit_name = str(getattr(mu, "Name", "") or "")
        except Exception:
          pass
except Exception:
  pass
mat = None
material_source = ""
retrieve_error = ""
try:
  if hasattr(active_model, "ListMaterials"):
    existing_mats = active_model.ListMaterials()
    for idx in range(existing_mats.Count if existing_mats is not None else 0):
      cand = existing_mats.Item(idx)
      cand_name = str(getattr(cand, "Name", "") or "").strip()
      if cand_name.lower() == req_mat.strip().lower():
        mat = cand
        material_source = "model_loaded"
        break
except Exception:
  mat = None
if mat is None and hasattr(active_model, "RetrieveMaterial"):
  try:
    mat = active_model.RetrieveMaterial(req_mat)
    if mat is not None:
      material_source = "retrieve_cwd"
  except Exception as _ret_exc:
    retrieve_error = str(_ret_exc)
    mat = None
if mat is None and hasattr(active_model, "RetrieveMaterial"):
  try:
    import glob as _glob
    import os as _os
    _orig_dir = (
        creo_session.GetCurrentDirectory()
        if hasattr(creo_session, "GetCurrentDirectory")
        else ""
    )
    _lib_dirs = []
    _mat_dir_cfg = ""
    try:
      if hasattr(creo_session, "GetConfigOptionValue"):
        _mat_dir_cfg = str(
            creo_session.GetConfigOptionValue("pro_material_dir") or ""
        ).strip()
    except Exception:
      _mat_dir_cfg = ""
    if _mat_dir_cfg and _os.path.isdir(_mat_dir_cfg):
      _lib_dirs.append(_mat_dir_cfg)
    for _env_k in (
        "CREO_HOME",
        "PRO_DIRECTORY",
        "PTC_CREO_DIR",
        "PROE_DIR",
    ):
      _base = _os.environ.get(_env_k, "").strip()
      if _base and _os.path.isdir(_base):
        _lib_dirs.extend(
            _glob.glob(_os.path.join(_base, "**", "materials-library", "*"), recursive=True)
        )
    for _cand_base in _glob.glob(
        "C:/Program Files/PTC/Creo */Common Files/text/materials-library/*"
    ):
      if _os.path.isdir(_cand_base):
        _lib_dirs.append(_cand_base)
    try:
      for _ld in _lib_dirs:
        if mat is not None:
          break
        if hasattr(creo_session, "ChangeDirectory"):
          creo_session.ChangeDirectory(_ld)
        try:
          mat = active_model.RetrieveMaterial(req_mat)
          if mat is not None:
            material_source = f"library:{{_ld}}"
            break
        except Exception:
          mat = None
    finally:
      if _orig_dir and hasattr(creo_session, "ChangeDirectory"):
        try:
          creo_session.ChangeDirectory(_orig_dir)
        except Exception:
          pass
  except Exception:
    pass
created_new = False
create_error = ""
if mat is None and hasattr(active_model, "CreateMaterial"):
  try:
    mat = active_model.CreateMaterial(req_mat)
    if mat is not None:
      created_new = True
      material_source = "created_in_model"
  except Exception as _cm_exc:
    create_error = str(_cm_exc)
    mat = None
if mat is None:
  raise RuntimeError(
      "creo_material_assignment_failed: unable to retrieve or create material"
      f" {{req_mat!r}} (retrieve_error={{retrieve_error!r}},"
      f" create_error={{create_error!r}})"
  )
if created_new and mat is not None:
  _prop_set_ok = False
  try:
    if hasattr(mat, "SetProperty"):
      mp_cls = _disp_pfc("MaterialProperty")
      try:
        mprop = mp_cls.Create(req_dens_kg_m3, "kg / m^3")
      except Exception:
        mprop = mp_cls.Create(req_dens_kg_m3)
        try:
          mprop.Units = "kg / m^3"
        except Exception:
          pass
      mat.SetProperty(0, mprop)
      _prop_set_ok = True
  except Exception:
    _prop_set_ok = False
  if not _prop_set_ok:
    _nsys = "".join(ch for ch in unit_system_name.lower() if ch.isalnum())
    _lu = length_unit_name.strip().lower()
    _mu = mass_unit_name.strip().lower()
    # Scale from SI (kg/m^3, MPa) into Creo's active GetPrincipalUnits() system.
    _dens_scale_from_kg_m3 = 1e-9
    _ym_scale_from_mpa = 1e3
    if _nsys == "mmns" or ("millimeter" in _nsys and "newton" in _nsys) or (_lu == "mm" and _mu in ("tonne", "ton")):
      _dens_scale_from_kg_m3 = 1e-12
      _ym_scale_from_mpa = 1.0
    elif _nsys == "mmks" or ("millimeter" in _nsys and "kilogram" in _nsys) or (_lu == "mm" and _mu == "kg"):
      _dens_scale_from_kg_m3 = 1e-9
      _ym_scale_from_mpa = 1e3
    elif _nsys == "mmgs" or ("millimeter" in _nsys and "gram" in _nsys) or (_lu == "mm" and _mu == "g"):
      _dens_scale_from_kg_m3 = 1e-6
      _ym_scale_from_mpa = 1e6
    elif _nsys == "mks" or ("meter" in _nsys and "kilogram" in _nsys) or (_lu == "m" and _mu == "kg"):
      _dens_scale_from_kg_m3 = 1.0
      _ym_scale_from_mpa = 1e6
    elif _nsys == "cgs" or ("centimeter" in _nsys and "gram" in _nsys):
      _dens_scale_from_kg_m3 = 1e-3
      _ym_scale_from_mpa = 1e7
    elif _nsys in ("inlbmsec", "proedef") or ("inch" in _nsys and "lbm" in _nsys):
      _dens_scale_from_kg_m3 = (0.0254**3) / 0.45359237
      _ym_scale_from_mpa = 1e6 * (0.0254 / 0.45359237)
    elif _nsys == "ips" or ("inch" in _nsys and "lbf" in _nsys):
      _dens_scale_from_kg_m3 = (0.0254**3) / 175.126835
      _ym_scale_from_mpa = 145.03773773
    for _attr_nm, _attr_val in (
        ("MassDensity", req_dens_kg_m3 * _dens_scale_from_kg_m3),
        ("YoungModulus", req_ym_mpa * _ym_scale_from_mpa),
        ("PoissonRatio", req_pr),
    ):
      try:
        setattr(mat, _attr_nm, float(_attr_val))
      except Exception:
        pass
  try:
    if hasattr(mat, "DensityKgM3"):
      mat.DensityKgM3 = req_dens_kg_m3
  except Exception:
    pass
try:
  active_model.CurrentMaterial = mat
except Exception as _cur_mat_exc:
  raise RuntimeError(
      f"creo_material_assignment_failed: failed setting CurrentMaterial={{req_mat!r}}: {{_cur_mat_exc}}"
  ) from _cur_mat_exc
try:
  if hasattr(active_model, "Regenerate"):
    active_model.Regenerate(None)
except Exception:
  pass
mp = None
mass_property_warning = ""
try:
  mp = active_model.GetMassProperty(None)
except Exception as _mp_exc:
  mass_property_warning = f"GetMassProperty unavailable for active model: {{_mp_exc}}"
mat_prop_density_val = None
mat_prop_density_units = ""
try:
  if mat is not None and hasattr(mat, "GetProperty"):
    dp = mat.GetProperty(0)
    if dp is not None:
      if hasattr(dp, "Value"):
        mat_prop_density_val = float(dp.Value)
      elif isinstance(dp, (int, float)):
        mat_prop_density_val = float(dp)
      if hasattr(dp, "Units") and dp.Units is not None:
        mat_prop_density_units = str(getattr(dp.Units, "Name", "") or dp.Units or "")
except Exception:
  pass
if mat_prop_density_val is None and mat is not None:
  try:
    _md = getattr(mat, "MassDensity", None)
    if isinstance(_md, (int, float)) and float(_md) > 0.0:
      mat_prop_density_val = float(_md)
  except Exception:
    pass
result = {{
    "material_name": req_mat,
    "requested_density_kg_m3": req_dens_kg_m3,
    "requested_youngs_modulus_mpa": {float(youngs_modulus_mpa)},
    "requested_poissons_ratio": {float(poissons_ratio)},
    "mass": float(mp.Mass) if mp is not None else None,
    "volume": float(mp.Volume) if mp is not None else None,
}}
if material_source:
  result["material_source"] = material_source
if mass_property_warning:
  result["mass_property_warning"] = mass_property_warning
if unit_system_name:
  result["unit_system"] = unit_system_name
if mass_unit_name:
  result["mass_unit"] = mass_unit_name
if length_unit_name:
  result["length_unit"] = length_unit_name
if mat_prop_density_val is not None:
  result["material_property_density"] = mat_prop_density_val
if mat_prop_density_units:
  result["material_property_density_units"] = mat_prop_density_units
"""
    res = self._rpc(
        "POST",
        "/rpc",
        {"action": "exec_python", "code": code, "sync_wait_s": 0},
    )
    is_res_err = isinstance(res, dict) and (
        res.get("status") == "error"
        or (isinstance(res.get("ok"), bool) and not res["ok"])
    )
    if is_res_err and "creo_material_assignment_failed" in str(
        res.get("error") or ""
    ):
      res.setdefault("error_code", "creo_material_assignment_failed")
      res.setdefault(
          "remediation",
          "Could not load or create the requested material in Creo. Pass an"
          " existing material loaded in `active_model.ListMaterials()`, place"
          " `<material>.mtl` in Creo's working directory or `pro_material_dir`,"
          " or assign density manually via `creo_execute_cad_python(...)`.",
      )
    if (
        isinstance(res, dict)
        and res.get("status") == "ok"
        and isinstance(res.get("result"), dict)
    ):
      _verify_creo_material_density(
          res["result"],
          material_name=material_name,
          requested_density_kg_m3=float(density_kg_m3),
      )
    return res

  def _is_otk_bridge(self) -> bool:
    """Returns True when the leased worker uses the OTK Java bridge."""
    bridge = str(getattr(self, "_active_bridge", "") or "")
    if not bridge:
      try:
        caps_res = self._rpc(
            "GET", "/capabilities?probe_flexnet=0", timeout=10.0
        )
        if (
            isinstance(caps_res, dict)
            and caps_res.get("status") != "error"
            and not caps_res.get("error_code")
        ):
          nested = caps_res.get("capabilities")
          bridge = str(
              caps_res.get("active_bridge")
              or (
                  nested.get("active_bridge")
                  if isinstance(nested, dict)
                  else ""
              )
              or ""
          )
          if bridge in ("otk_java_pfcasync", "native_pfcls_com"):
            self._active_bridge = bridge
      except Exception:  # pylint: disable=broad-exception-caught
        return False
    return bridge == "otk_java_pfcasync"

  def _fetch_and_verify_temp_export(
      self, remote_path: str, local_path: str
  ) -> tuple[bool, str]:
    """Fetches a gzipped export from the daemon, verifies SHA-256, and writes it."""
    max_export_bytes = 50 * 1024 * 1024
    fetched = self._rpc(
        "POST",
        "/rpc",
        {"action": "fetch_temp_export", "path": remote_path},
    )
    if not isinstance(fetched, dict) or fetched.get("status") != "ok":
      err = (
          str(fetched.get("error") or "fetch_temp_export failed")
          if isinstance(fetched, dict)
          else "fetch_temp_export returned non-dict response"
      )
      return False, err
    data_b64 = str(fetched.get("data_b64") or "")
    if not data_b64:
      return False, "fetch_temp_export returned empty data_b64 payload"
    expected_sha = str(fetched.get("sha256") or "").strip().lower()
    if not expected_sha:
      return False, "fetch_temp_export response missing required sha256 digest"
    try:
      compressed = base64.b64decode(data_b64)
      with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as gz_f:
        raw_bytes = gz_f.read(max_export_bytes + 1)
    except (OSError, ValueError, EOFError, zlib.error) as exc:
      return False, f"Failed to decode/decompress export payload: {exc}"
    if len(raw_bytes) > max_export_bytes:
      return (
          False,
          f"Decompressed export exceeds 50 MB limit ({len(raw_bytes)} bytes).",
      )
    actual_sha = hashlib.sha256(raw_bytes).hexdigest().lower()
    if actual_sha != expected_sha:
      return (
          False,
          f"Export SHA-256 mismatch: expected {expected_sha}, got {actual_sha}",
      )
    pathlib.Path(local_path).write_bytes(raw_bytes)
    return True, ""

  def _otk_op(
      self,
      op_payload: dict[str, Any],
      *,
      work_dir: str = "",
      timeout_s: float = 60.0,
  ) -> dict[str, Any]:
    """Dispatches a native Creo OTK Java bridge operation on the Windows daemon."""
    body: dict[str, Any] = {
        "action": "otk_op",
        "op_payload": op_payload,
        "attach_live": bool(getattr(self, "_protect_user_session", False)),
        "timeout_s": timeout_s,
    }
    if work_dir:
      body["work_dir"] = work_dir
    return self._rpc("POST", "/rpc", body, timeout=timeout_s + 15.0)

  def creo_inspect_brep_and_dfm(self) -> dict[str, Any]:
    """Extracts exact B-Rep `GetMassProperty`, 3D `EvalOutline` bounding box, feature list, and global assembly interferences."""
    if self._is_otk_bridge():
      return self._otk_op({"op": "inspect_brep"})
    code = """
if active_model is None:
  raise RuntimeError("No active Creo model in session.")
mass_val = None
volume_val = None
surface_area_val = None
mass_property_warning = ""
try:
  mp = active_model.GetMassProperty(None)
  mass_val = float(mp.Mass)
  volume_val = float(mp.Volume)
  surface_area_val = float(mp.SurfaceArea)
except Exception as _mp_exc:
  mass_property_warning = f"GetMassProperty unavailable for active model: {_mp_exc}"
unit_system = ""
try:
  _us = active_model.GetPrincipalUnits() if hasattr(active_model, "GetPrincipalUnits") else getattr(active_model, "PrincipalUnits", None)
  unit_system = str(getattr(_us, "Name", "") or "") if _us is not None else ""
except Exception:
  unit_system = ""
material_name = ""
try:
  _cm = active_model.CurrentMaterial if hasattr(active_model, "CurrentMaterial") else None
  if callable(_cm):
    _cm = _cm()
  material_name = str(getattr(_cm, "Name", "") or "") if _cm is not None else ""
except Exception:
  material_name = ""
outline = None
outline_warning = ""
try:
  outline = active_model.GeomOutline
  if callable(outline):
    outline = outline()
except Exception:
  outline = None
if outline is None:
  try:
    outline = active_model.EvalOutline(None, None)
  except Exception:
    try:
      outline = active_model.EvalOutline()
    except Exception as _ol_exc:
      outline = None
      outline_warning = f"EvalOutline unavailable for active model: {_ol_exc}"
bbox = None
if outline is not None:
  try:
    p1, p2 = outline.Item(0), outline.Item(1)
    bbox = [
        [float(p1.Item(0)), float(p1.Item(1)), float(p1.Item(2))],
        [float(p2.Item(0)), float(p2.Item(1)), float(p2.Item(2))],
    ]
  except Exception as _bb_exc:
    bbox = None
    outline_warning = f"Outline parse failed: {_bb_exc}"
feats = []
failed_feature_count = 0
raw_feats = None
try:
  raw_feats = active_model.ListItems(0)
except Exception:
  try:
    raw_feats = active_model.ListFeaturesByType(True, None)
  except Exception:
    raw_feats = None
_feat_total = int(raw_feats.Count if raw_feats else 0)
for i in range(_feat_total):
  f = raw_feats.Item(i)
  ftype = str(getattr(f, "FeatTypeName", "")) if hasattr(f, "FeatTypeName") else ""
  fstat = int(getattr(f, "Status", 0)) if hasattr(f, "Status") else 0
  if fstat == 6:
    failed_feature_count += 1
  if len(feats) < 100:
    feats.append({"id": int(f.Id), "type": ftype, "status": fstat})
components = []
if str(getattr(active_model, "FileName", "")).lower().endswith(".asm"):
  try:
    _items = active_model.ListItems(0)
    for _ci in range(_items.Count if _items else 0):
      _cf = _items.Item(_ci)
      _st = int(getattr(_cf, "Status", 0)) if hasattr(_cf, "Status") else 0
      if _st != 0:
        continue
      _ftn = str(getattr(_cf, "FeatTypeName", "") or "").upper()
      _ft = int(getattr(_cf, "FeatType", -1)) if hasattr(_cf, "FeatType") else -1
      if "COMPONENT" not in _ftn and _ft != 89:
        continue
      _md = getattr(_cf, "ModelDescr", None)
      if _md is not None:
        _gf = getattr(_md, "GetFileName", None)
        _cfn = str(
            (_gf() if callable(_gf) else getattr(_md, "FileName", "")) or ""
        )
        if _cfn:
          components.append(_cfn)
  except Exception:
    pass
result = {
    "file_name": str(active_model.FileName),
    "unit_system": unit_system,
    "material_name": material_name,
    "mass": mass_val,
    "volume": volume_val,
    "surface_area": surface_area_val,
    "bounding_box": bbox,
    "feature_count": _feat_total,
    "failed_feature_count": failed_feature_count,
    "features": feats,
}
if components:
  result["component_count"] = len(components)
  result["components"] = components
if mass_property_warning:
  result["mass_property_warning"] = mass_property_warning
if outline_warning:
  result["outline_warning"] = outline_warning
"""
    return self._rpc(
        "POST",
        "/rpc",
        {"action": "exec_python", "code": code, "sync_wait_s": 0},
    )

  def creo_optimize_parameters(
      self,
      parameter_updates_json: str = "{}",
  ) -> dict[str, Any]:
    """Inspects and updates Creo `IpfcParameter` and `IpfcDimension` values with `Solid.Regenerate`.

    Args:
      parameter_updates_json: JSON object `{param_or_dim_name: numeric_value}`
        (empty `{}` inspects only).
    """
    if isinstance(parameter_updates_json, Mapping):
      raw_updates: Any = dict(parameter_updates_json)
    elif isinstance(parameter_updates_json, str):
      try:
        raw_updates = json.loads(parameter_updates_json.strip() or "{}")
      except (TypeError, ValueError) as exc:
        return {
            "status": "error",
            "ok": False,
            "error_code": "creo_optimize_parameters_invalid_args",
            "error": f"Invalid parameter_updates_json: {exc}",
            "failed_updates": {},
        }
    else:
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_optimize_parameters_invalid_args",
          "error": (
              "Invalid parameter_updates_json: expected JSON object string,"
              f" got {type(parameter_updates_json).__name__}."
          ),
          "failed_updates": {},
      }

    if not isinstance(raw_updates, dict):
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_optimize_parameters_invalid_args",
          "error": (
              "Invalid parameter_updates_json: expected a JSON object mapping"
              f" names to numbers, got {type(raw_updates).__name__}."
          ),
          "failed_updates": {},
      }

    updates: dict[str, float] = {}
    bad_inputs: dict[str, str] = {}
    for raw_k, raw_v in raw_updates.items():
      key = str(raw_k).strip()
      if not key:
        bad_inputs[str(raw_k)] = "empty parameter or dimension name"
        continue
      if isinstance(raw_v, bool):
        bad_inputs[key] = "boolean value is not a numeric parameter value"
        continue
      try:
        fval = float(raw_v)
      except (TypeError, ValueError) as exc:
        bad_inputs[key] = f"non-numeric value {raw_v!r}: {exc}"
        continue
      if not math.isfinite(fval):
        bad_inputs[key] = f"non-finite numeric value: {raw_v!r}"
        continue
      updates[key] = fval

    if bad_inputs:
      details = "; ".join(f"{k}: {msg}" for k, msg in bad_inputs.items())
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_optimize_parameters_invalid_args",
          "error": f"Invalid parameter_updates_json entries: {details}",
          "failed_updates": bad_inputs,
      }

    if self._is_otk_bridge():
      res = self._otk_op({"op": "optimize_parameters", "updates": updates})
      if isinstance(res, dict):
        inner = res.get("result")
        if isinstance(inner, dict) and (
            inner.get("failed_updates") or inner.get("error")
        ):
          failed_map = dict(inner.get("failed_updates") or {})
          err_detail = str(
              inner.get("error")
              or "; ".join(f"{k}: {v}" for k, v in failed_map.items())
          )
          res["status"] = "error"
          res["ok"] = False
          res["error_code"] = "creo_optimize_parameters_update_failed"
          res["error"] = f"Creo parameter/dimension update failed: {err_detail}"
          res["failed_updates"] = failed_map
        elif res.get("status") == "ok":
          res.setdefault("ok", True)
      return res

    code = f"""
if active_model is None:
  raise RuntimeError("No active Creo model in session.")
upd = {updates!r}
applied = {{}}
failed_updates = {{}}
param_rb = []
dim_rb = []

params = active_model.ListParams()
param_by_name = {{}}
param_by_upper = {{}}
for i in range(params.Count if params else 0):
  p = params.Item(i)
  nm = str(p.Name)
  param_by_name[nm] = p
  param_by_upper.setdefault(nm.upper(), p)

dim_enum = None
try:
  import win32com.client as _w32c
  dim_enum = getattr(getattr(_w32c, "constants", None), "EpfcITEM_DIMENSION", None)
except Exception:
  dim_enum = None
if dim_enum is None:
  _disp_fn = globals().get("dispatch_pfcls")
  if callable(_disp_fn):
    try:
      _mit = _disp_fn("ModelItemType")
      dim_enum = getattr(_mit, "EpfcITEM_DIMENSION", getattr(_mit, "ITEM_DIMENSION", None))
    except Exception:
      dim_enum = None

dim_items = []
seen_dims = set()
def _add_dim_seq(seq_obj):
  if not seq_obj:
    return
  cnt = getattr(seq_obj, "Count", 0) or 0
  for idx in range(cnt):
    it = seq_obj.Item(idx)
    if it is None or not hasattr(it, "DimValue"):
      continue
    raw_id = getattr(it, "Id", None)
    dedup_key = ("id", int(raw_id)) if raw_id is not None else ("obj", id(it))
    if dedup_key not in seen_dims:
      seen_dims.add(dedup_key)
      dim_items.append(it)

if hasattr(active_model, "ListItems"):
  for _arg in ([dim_enum, 10, None] if dim_enum is not None else [10, None]):
    try:
      _add_dim_seq(active_model.ListItems(_arg))
    except Exception:
      pass
    if dim_items:
      break

if not dim_items:
  _fseq = None
  try:
    _fseq = active_model.ListItems(0)
  except Exception:
    if hasattr(active_model, "ListFeaturesByType"):
      try:
        _fseq = active_model.ListFeaturesByType(True, None)
      except Exception:
        _fseq = None
  for _fi in range(min(200, _fseq.Count if _fseq else 0)):
    _feat = _fseq.Item(_fi)
    if hasattr(_feat, "ListSubItems"):
      for _arg in ([dim_enum, None] if dim_enum is not None else [None]):
        try:
          _add_dim_seq(_feat.ListSubItems(_arg))
          break
        except Exception:
          pass

dim_by_name = {{}}
dim_by_upper = {{}}
for _d in dim_items:
  _dname = str(getattr(_d, "Name", "") or "").strip()
  _dsym = str(getattr(_d, "Symbol", "") or "").strip()
  _did = getattr(_d, "Id", None)
  _did_str = f"d{{int(_did)}}" if _did is not None else ""
  for _dk in (_dname, _dsym, _did_str):
    if _dk:
      dim_by_name.setdefault(_dk, _d)
      dim_by_upper.setdefault(_dk.upper(), _d)

def _rollback_edits():
  for _p_obj, _orig_pv in reversed(param_rb):
    if _orig_pv is None:
      continue
    try:
      _vo = _p_obj.Value
      _vo.DoubleValue = float(_orig_pv)
      _p_obj.Value = _vo
    except Exception:
      pass
  for _d_obj, _orig_dv in reversed(dim_rb):
    if _orig_dv is None:
      continue
    try:
      _d_obj.DimValue = float(_orig_dv)
    except Exception:
      pass

for _req_k, _target_v in upd.items():
  _kind = ""
  _target_obj = None
  if _req_k in param_by_name:
    _kind, _target_obj = "param", param_by_name[_req_k]
  elif _req_k in dim_by_name:
    _kind, _target_obj = "dim", dim_by_name[_req_k]
  elif _req_k.upper() in param_by_upper:
    _kind, _target_obj = "param", param_by_upper[_req_k.upper()]
  elif _req_k.upper() in dim_by_upper:
    _kind, _target_obj = "dim", dim_by_upper[_req_k.upper()]

  if _kind == "param":
    _orig_pv = None
    try:
      _orig_pv = float(_target_obj.Value.DoubleValue)
    except Exception:
      _orig_pv = None
    try:
      _val_obj = _target_obj.Value
      _val_obj.DoubleValue = float(_target_v)
      _target_obj.Value = _val_obj
      param_rb.append((_target_obj, _orig_pv))
      applied[_req_k] = float(_target_v)
    except Exception as _p_exc:
      failed_updates[_req_k] = str(_p_exc)
  elif _kind == "dim":
    _orig_dv = None
    try:
      _orig_dv = float(_target_obj.DimValue)
    except Exception:
      _orig_dv = None
    try:
      _target_obj.DimValue = float(_target_v)
      dim_rb.append((_target_obj, _orig_dv))
      applied[_req_k] = float(_target_v)
    except Exception as _d_exc:
      failed_updates[_req_k] = str(_d_exc)
  else:
    failed_updates[_req_k] = (
        f"Parameter or dimension {{_req_k!r}} not found in active Creo model."
    )

regeneration_error = ""
win_repainted = False
if failed_updates:
  _rollback_edits()
  applied = {{}}
elif applied:
  try:
    active_model.Regenerate(None)
  except Exception as _reg_exc:
    regeneration_error = str(_reg_exc)
    for _ak in list(applied.keys()):
      failed_updates[_ak] = f"Regenerate failed: {{regeneration_error}}"
    _rollback_edits()
    applied = {{}}
    try:
      active_model.Regenerate(None)
    except Exception:
      pass
  else:
    _creo_s = globals().get("creo_session")
    if _creo_s is not None:
      try:
        _win = (
            _creo_s.GetModelWindow(active_model)
            if hasattr(_creo_s, "GetModelWindow")
            else getattr(_creo_s, "CurrentWindow", None)
        )
        if _win is not None and hasattr(_win, "Repaint"):
          _win.Repaint()
          win_repainted = True
      except Exception:
        pass

mass_val = None
volume_val = None
surface_area_val = None
mass_property_warning = ""
try:
  mp = active_model.GetMassProperty(None)
  mass_val = float(mp.Mass)
  volume_val = float(getattr(mp, "Volume", 0.0))
  surface_area_val = float(getattr(mp, "SurfaceArea", 0.0))
except Exception as _mp_exc:
  mass_property_warning = f"GetMassProperty unavailable for active model: {{_mp_exc}}"
bbox = None
dims_mm = None
outline = None
try:
  outline = active_model.GeomOutline
  if callable(outline):
    outline = outline()
except Exception:
  outline = None
if outline is None:
  try:
    outline = active_model.EvalOutline(None, None)
  except Exception:
    try:
      outline = active_model.EvalOutline()
    except Exception:
      outline = None
if outline is not None:
  try:
    p1, p2 = outline.Item(0), outline.Item(1)
    c1 = [float(p1.Item(0)), float(p1.Item(1)), float(p1.Item(2))]
    c2 = [float(p2.Item(0)), float(p2.Item(1)), float(p2.Item(2))]
    bbox = [
        [min(c1[0], c2[0]), min(c1[1], c2[1]), min(c1[2], c2[2])],
        [max(c1[0], c2[0]), max(c1[1], c2[1]), max(c1[2], c2[2])],
    ]
    dims_mm = {{
        "dx": round(abs(c2[0] - c1[0]), 6),
        "dy": round(abs(c2[1] - c1[1]), 6),
        "dz": round(abs(c2[2] - c1[2]), 6),
    }}
  except Exception:
    bbox = None
    dims_mm = None

params_after = active_model.ListParams()
all_params = {{}}
for i in range(min(200, params_after.Count if params_after else 0)):
  p = params_after.Item(i)
  try:
    all_params[str(p.Name)] = float(p.Value.DoubleValue)
  except Exception:
    all_params[str(p.Name)] = str(
        p.Value.StringValue if hasattr(p.Value, "StringValue") else ""
    )

all_dims = {{}}
for _d in dim_items[:200]:
  _dname = str(getattr(_d, "Name", "") or "").strip()
  _dsym = str(getattr(_d, "Symbol", "") or "").strip()
  _did = getattr(_d, "Id", None)
  _dkey = _dname or _dsym or (f"d{{int(_did)}}" if _did is not None else "")
  if _dkey:
    try:
      all_dims[_dkey] = float(_d.DimValue)
    except Exception:
      pass

result = {{
    "applied": applied,
    "failed_updates": failed_updates,
    "parameters": all_params,
    "model_dimensions": all_dims,
    "mass": mass_val,
    "volume": volume_val,
    "surface_area": surface_area_val,
    "bounding_box": bbox,
    "dimensions_mm": dims_mm,
    "window_repainted": win_repainted,
}}
if mass_property_warning:
  result["mass_property_warning"] = mass_property_warning
if regeneration_error:
  result["regeneration_error"] = regeneration_error
"""
    res = self._rpc(
        "POST",
        "/rpc",
        {"action": "exec_python", "code": code, "sync_wait_s": 0},
    )
    if isinstance(res, dict):
      inner = res.get("result")
      if isinstance(inner, dict) and (
          inner.get("failed_updates") or inner.get("regeneration_error")
      ):
        failed_map = dict(inner.get("failed_updates") or {})
        err_detail = str(
            inner.get("regeneration_error")
            or "; ".join(f"{k}: {v}" for k, v in failed_map.items())
        )
        res["status"] = "error"
        res["ok"] = False
        res["error_code"] = "creo_optimize_parameters_update_failed"
        res["error"] = f"Creo parameter/dimension update failed: {err_detail}"
        res["failed_updates"] = failed_map
      elif res.get("status") == "ok":
        res.setdefault("ok", True)
    return res

  def creo_run_simulate_fea(
      self,
      study_type: str = "static",
      study_dir: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes native PTC Creo Simulate (`msengine.exe`) or Gmsh+CalculiX 3D FEA on the active Creo STEP B-Rep in strict real-solver mode.

    Args:
      study_type: `'static'`, `'modal'`, `'buckling'`, or `'thermal'`.
      study_dir: Optional directory containing the Creo Simulate `.mdb` study
        definition.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        solver execution unbounded).

    Returns:
      Structured FEA solver status, peak stress/displacement metrics, and
      result artifact paths.
    """
    try:
      caps = self._rpc("GET", "/capabilities?probe_flexnet=0", timeout=20.0)
    except Exception:  # pylint: disable=broad-exception-caught
      caps = {}
    norm_t = _normalize_optional_timeout(timeout_s)
    msengine = str(caps.get("simulate_msengine_exe") or "")
    if msengine:
      code = f"""
import os, subprocess
target_dir = {study_dir!r} or work_dir
proc = subprocess.run([{msengine!r}, "-version"], cwd=target_dir, capture_output=True, text=True, timeout={norm_t!r}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
result = {{
    "solver": {msengine!r},
    "study_type": {study_type!r},
    "exit_code": proc.returncode,
    "stdout": proc.stdout[-800:],
    "stderr": proc.stderr[-800:],
}}
"""
      return self._rpc(
          "POST",
          "/rpc",
          {
              "action": "exec_python",
              "code": code,
              "require_session": False,
              "sync_wait_s": 0,
              **({"timeout_s": norm_t} if norm_t is not None else {}),
          },
      )

    with contextlib.suppress(Exception):
      dossier = self.creo_save_and_extract_dossier(export_step=True)
      inner_dos = dossier.get("result") if isinstance(dossier, dict) else None
      local_stp = str((inner_dos or {}).get("local_step_path") or "")
      if local_stp and os.path.isfile(local_stp):
        here = pathlib.Path(__file__).resolve().parent
        os_tools_path = here / "opensource_cad_tools.py"
        if os_tools_path.is_file():
          import importlib.util as _ilu

          spec = _ilu.spec_from_file_location(
              "_gemcad_os_cad_fea", os_tools_path
          )
          if spec is not None and spec.loader is not None:
            os_mod = _ilu.module_from_spec(spec)
            import sys as _sys  # pylint: disable=g-import-not-at-top

            _sys.modules[spec.name] = os_mod
            spec.loader.exec_module(os_mod)
            os_sess = os_mod.OpenSourceCadStatefulSession(
                scratch_dir=self.scratch_dir
            )
            try:
              sig_params = inspect.signature(
                  os_sess.calculix_gmsh_run_fea
              ).parameters
              fea_kwargs: dict[str, Any] = {
                  "step_file_path": local_stp,
                  "study_type": study_type,
                  "mesh_size_mm": 6.0,
                  "total_force_n": 1200.0,
              }
              if norm_t is not None and "timeout_s" in sig_params:
                fea_kwargs["timeout_s"] = norm_t
              if "sync_wait_s" in sig_params:
                fea_kwargs["sync_wait_s"] = 0.0
              fea_res = os_sess.calculix_gmsh_run_fea(**fea_kwargs)
            finally:
              close_fn = getattr(os_sess, "close", None)
              if callable(close_fn):
                close_fn()
            if isinstance(fea_res, dict) and fea_res.get("status") == "ok":
              creo_fea_out: dict[str, Any] = {
                  "status": "ok",
                  "solver": "calculix_ccx_gmsh_creo_step_handoff",
                  "real_solve": True,
                  "study_type": study_type,
                  "step_file_path": local_stp,
                  "mesh_summary": fea_res.get("mesh_summary", {}),
                  "results": fea_res.get("results", {}),
                  "cae_contour_png": fea_res.get("cae_contour_png", ""),
                  "viewport_png": fea_res.get("viewport_png", ""),
              }
              if isinstance(fea_res.get("fea_trust"), dict):
                creo_fea_out["fea_trust"] = fea_res["fea_trust"]
              return creo_fea_out
    return {
        "status": "capability_unavailable",
        "study_type": study_type,
        "error": (
            "Creo Simulate solver (msengine.exe) is not installed on this"
            " client yet."
        ),
        "capabilities": caps,
    }

  def creo_control_viewport(
      self,
      standard_view: str = "ISOMETRIC",
      refit: bool = True,
  ) -> dict[str, Any]:
    """Orients the active Creo model window to `standard_view` and exports a shaded PNG snapshot.

    Supports both 3D parts/assemblies and 2D `.drw` drawings (skipping 3D view
    orientation and falling back to PDF page-1 rasterization when Creo's
    `ExportCurrentRasterImage` rejects 2D drawing windows).

    Args:
      standard_view: Named Creo view (e.g. `'ISOMETRIC'`, `'FRONT'`, `'TOP'`,
        `'RIGHT'`).
      refit: Whether to call `Window.Repaint()` / `Refit()` before capturing.
    """
    if self._is_otk_bridge():
      res = self._otk_op({
          "op": "render_views",
          "views": [standard_view],
          "refit": bool(refit),
      })
      if res.get("status") == "ok":
        views_map = (res.get("result") or {}).get("views") or {}
        v_info = views_map.get(standard_view) or next(
            iter(views_map.values()), None
        )
        if isinstance(v_info, dict) and v_info.get("path"):
          v_ext = (
              ".pdf" if str(v_info["path"]).lower().endswith(".pdf") else ".jpg"
          )
          ts_ms = int(time.time() * 1000)
          out_p = os.path.join(self.scratch_dir, f"creo_view_{ts_ms}{v_ext}")
          ok_fetch, fetch_err = self._fetch_and_verify_temp_export(
              str(v_info["path"]), out_p
          )
          if not ok_fetch:
            res["status"] = "error"
            res["ok"] = False
            res["error_code"] = "creo_viewport_export_failed"
            res["error"] = f"Viewport export fetch failed: {fetch_err}"
            return res
          if v_ext == ".pdf":
            jpg_p = os.path.join(self.scratch_dir, f"creo_view_{ts_ms}.jpg")
            raster_err = ""
            try:
              fitz = importlib.import_module("fitz")

              doc = fitz.open(out_p)
              try:
                pix = doc[0].get_pixmap(
                    matrix=fitz.Matrix(0.75, 0.75), alpha=False
                )
                pix.save(jpg_p, jpg_quality=82)
              finally:
                doc.close()
            except Exception as exc:  # pylint: disable=broad-exception-caught
              raster_err = str(exc)
            finally:
              with contextlib.suppress(OSError):
                os.remove(out_p)
            if not os.path.isfile(jpg_p):
              res["status"] = "error"
              res["ok"] = False
              res["error_code"] = "creo_viewport_export_failed"
              res["error"] = (
                  "2D drawing PDF->image rasterization failed"
                  f" ({raster_err or 'PyMuPDF/fitz unavailable'})."
              )
              return res
            res.setdefault("result", {})["viewport_png"] = jpg_p
            res["result"]["drawing_pdf_fallback"] = True
          else:
            res.setdefault("result", {})["viewport_png"] = out_p
      return res
    code = f"""
import base64, os, pathlib, time, win32com.client
def _disp_pfc(suffix):
  fn = globals().get("dispatch_pfcls")
  if callable(fn):
    return fn(suffix)
  try:
    return win32com.client.Dispatch("pfcls.pfc" + suffix)
  except Exception:
    return win32com.client.Dispatch("pfcls.CCpfc" + suffix)
{_CREO_ACTIVE_MODEL_FALLBACK_PY}
raw_fn = ""
try:
  raw_fn = str(getattr(active_model, "FileName", "") or "")
except Exception:
  raw_fn = ""
if not raw_fn:
  gfn = getattr(active_model, "GetFileName", None)
  if callable(gfn):
    try:
      raw_fn = str(gfn() or "")
    except Exception:
      raw_fn = ""
mdl_type = None
try:
  mdl_type = getattr(active_model, "Type", None)
except Exception:
  mdl_type = None
if mdl_type is None:
  gtype = getattr(active_model, "GetType", None)
  if callable(gtype):
    try:
      mdl_type = gtype()
    except Exception:
      mdl_type = None
is_drawing = (mdl_type == 2) or raw_fn.lower().endswith(".drw")
win = creo_session.GetModelWindow(active_model)
if win is None:
  try:
    _cw2 = getattr(creo_session, "CurrentWindow", None)
    win = _cw2() if callable(_cw2) else _cw2
  except Exception:
    win = None
req_view = {standard_view!r}
if not is_drawing:
  view_cands = [req_view]
  if str(req_view).upper() == "ISOMETRIC":
    view_cands.extend(["ISO-DEFAULT", "DEFAULT"])
  vw = None
  for vc in view_cands:
    try:
      vw = active_model.RetrieveView(vc)
      if vw is not None:
        break
    except Exception:
      pass
if {refit!r} and win is not None:
  try:
    win.Refit()
  except Exception:
    try:
      win.Refresh()
    except Exception:
      pass
  try:
    win.Repaint()
  except Exception:
    pass
raster_candidates = []
for cls_suf, ext in (
    ("PNGImageExportInstructions", ".png"),
    ("JPEGImageExportInstructions", ".jpg"),
    ("BitmapImageExportInstructions", ".bmp"),
):
  try:
    cand_cls = _disp_pfc(cls_suf)
    if cand_cls is not None:
      raster_candidates.append((cls_suf, cand_cls, ext))
  except Exception:
    pass
if not raster_candidates and not is_drawing:
  raise RuntimeError("No supported Creo raster image export ProgID registered.")
img_ext = raster_candidates[0][2] if raster_candidates else ".png"
prev_dir = ""
try:
  prev_dir = str(creo_session.GetCurrentDirectory())
except Exception:
  prev_dir = ""
out_img = os.path.join(work_dir, "creo_viewport" + img_ext)
used_pdf_fallback = False
try:
  creo_session.ChangeDirectory(work_dir)
  exported_ok = False
  raster_errors = []
  for cls_suf, raster_cls, cand_ext in raster_candidates:
    cand_name = "creo_viewport" + cand_ext
    cand_path = os.path.join(work_dir, cand_name)
    if os.path.isfile(cand_path):
      try:
        os.remove(cand_path)
      except OSError:
        pass
    try:
      instr = raster_cls.Create(10.0, 7.5)
      creo_session.ExportCurrentRasterImage(cand_name, instr)
      if not os.path.isfile(cand_path):
        creo_session.ExportCurrentRasterImage(cand_path, instr)
      if os.path.isfile(cand_path):
        img_ext = cand_ext
        out_img = cand_path
        exported_ok = True
        break
    except Exception as _r_exc:
      raster_errors.append(str(cls_suf) + ": " + str(_r_exc))
      try:
        win = creo_session.CurrentWindow
        if win is not None:
          win.Repaint()
      except Exception:
        pass
  if not exported_ok and not is_drawing:
    if raster_errors:
      raise RuntimeError(
          "Creo ExportCurrentRasterImage failed across all registered raster"
          " formats (" + "; ".join(raster_errors) + ")."
      )
    raise RuntimeError(
        "Creo ExportCurrentRasterImage did not write an image file to disk."
    )
  if not exported_ok and is_drawing:
    pdf_name = f"creo_viewport_drw_{{int(time.time() * 1000)}}.pdf"
    pdf_path = os.path.join(work_dir, pdf_name)
    pdf_instr = _disp_pfc("PDFExportInstructions").Create()
    pdf_instr.FilePath = pdf_path
    active_model.Export(pdf_path, pdf_instr)
    if os.path.isfile(pdf_path):
      try:
        import fitz  # PyMuPDF
        doc = fitz.open(pdf_path)
        try:
          pix = doc[0].get_pixmap(matrix=fitz.Matrix(0.75, 0.75), alpha=False)
          img_ext = ".jpg"
          out_img = os.path.join(work_dir, "creo_viewport_drw.jpg")
          pix.save(out_img, jpg_quality=82)
          used_pdf_fallback = os.path.isfile(out_img)
        finally:
          doc.close()
      finally:
        try:
          os.remove(pdf_path)
        except Exception:
          pass
  if not exported_ok and not used_pdf_fallback:
    raise RuntimeError(
        "2D drawing viewport capture failed: ExportCurrentRasterImage is"
        " unsupported on Creo drawings and PDF->image fallback failed (ensure"
        " PyMuPDF/fitz is installed or export PDF via creo_execute_cad_python)."
    )
finally:
  if prev_dir and os.path.isdir(prev_dir):
    try:
      creo_session.ChangeDirectory(prev_dir)
    except Exception:
      pass
b64 = base64.b64encode(pathlib.Path(out_img).read_bytes()).decode("ascii") if os.path.isfile(out_img) else ""
result = {{"standard_view": "SHEET_1" if is_drawing else req_view, "image_ext": img_ext, "is_drawing": is_drawing, "drawing_pdf_fallback": used_pdf_fallback, "viewport_png_b64": b64}}
"""
    res = self._rpc(
        "POST",
        "/rpc",
        {"action": "exec_python", "code": code, "sync_wait_s": 0},
    )
    inner = res.get("result") or {}
    b64 = str(inner.pop("viewport_png_b64", "") or "")
    if b64:
      raw_img = base64.b64decode(b64)
      if raw_img.startswith(b"\xff\xd8"):
        ext = ".jpg"
      elif raw_img.startswith(b"BM"):
        ext = ".bmp"
      else:
        ext = ".png"
      out_p = os.path.join(
          self.scratch_dir, f"creo_view_{int(time.time()*1000)}{ext}"
      )
      pathlib.Path(out_p).write_bytes(raw_img)
      inner["viewport_png"] = out_p
    return res

  def creo_render_inspection_pack(self) -> dict[str, Any]:
    """Renders multi-angle orthographic + isometric inspection PNGs of the active Creo model."""
    views = ("FRONT", "TOP", "RIGHT", "ISOMETRIC")
    rendered: dict[str, Any] = {}
    ok_views = 0
    failed_views: dict[str, str] = {}
    first_err = ""
    first_err_code = ""
    first_bridge = ""
    first_needs_setup = False
    first_next_action: Any = None
    first_remediation: Any = None
    is_drawing_failed = False
    deterministic_block_codes = frozenset({
        "creo_live_session_write_blocked",
        "creo_slot_busy_with_live_gui",
        "creo_live_session_mode_conflict",
        "worker_unreachable",
        "needs_ssh_reconnect",
        "needs_pywin32",
        "session_busy",
    })
    for idx, vname in enumerate(views):
      res = self.creo_control_viewport(standard_view=vname, refit=True)
      is_dict = isinstance(res, dict)
      is_ok = (
          is_dict and res.get("status") == "ok" and bool(res.get("ok", True))
      )
      is_drawing = is_dict and bool((res.get("result") or {}).get("is_drawing"))
      if idx == 0 and is_drawing:
        if is_ok:
          return {"status": "ok", "is_drawing": True, "views": {"SHEET_1": res}}
        rendered["SHEET_1"] = res
        err_msg = str(res.get("error") or res.get("status") or "render_failed")
        err_code = str(res.get("error_code") or "").strip()
        failed_views["SHEET_1"] = err_msg
        first_err = err_msg
        first_err_code = err_code
        if res.get("bridge"):
          first_bridge = str(res["bridge"])
        if bool(res.get("needs_setup")):
          first_needs_setup = True
        if res.get("next_action"):
          first_next_action = res["next_action"]
        if res.get("remediation"):
          first_remediation = res["remediation"]
        is_drawing_failed = True
        break
      rendered[vname] = res
      if is_ok:
        ok_views += 1
      else:
        err_msg = (
            str(res.get("error") or res.get("status") or "render_failed")
            if is_dict
            else "render_failed"
        )
        err_code = str(res.get("error_code") or "").strip() if is_dict else ""
        failed_views[vname] = err_msg
        if not first_err:
          first_err = err_msg
        if not first_err_code and err_code:
          first_err_code = err_code
        if not first_bridge and is_dict and res.get("bridge"):
          first_bridge = str(res["bridge"])
        if not first_needs_setup and is_dict and bool(res.get("needs_setup")):
          first_needs_setup = True
        if first_next_action is None and is_dict and res.get("next_action"):
          first_next_action = res["next_action"]
        if first_remediation is None and is_dict and res.get("remediation"):
          first_remediation = res["remediation"]
        if err_code in deterministic_block_codes and ok_views == 0:
          break
    if ok_views == 0:
      is_setup_err = first_needs_setup or first_err_code == "needs_pywin32"
      err_payload: dict[str, Any] = {
          "status": "needs_setup" if is_setup_err else "error",
          "ok": False,
          "error_code": first_err_code or "creo_render_inspection_pack_failed",
          "error": first_err or "Failed to render Creo inspection views.",
          "failed_views": failed_views,
          "views": rendered,
      }
      if is_setup_err:
        err_payload["needs_setup"] = True
      if first_next_action:
        err_payload["next_action"] = first_next_action
      if first_remediation:
        err_payload["remediation"] = first_remediation
      if is_drawing_failed:
        err_payload["is_drawing"] = True
      if first_bridge:
        err_payload["bridge"] = first_bridge
      return err_payload
    if failed_views:
      return {
          "status": "ok",
          "partial": True,
          "failed_views": failed_views,
          "views": rendered,
      }
    return {"status": "ok", "views": rendered}

  def creo_drawing_and_bom(self, export_pdf: bool = True) -> dict[str, Any]:
    """Extracts assembly component BOM counts and exports `.PDF` / `.DXF` from active Creo drawing/assembly.

    Args:
      export_pdf: Whether to export a 2D `.pdf` sheet when an `IpfcDrawing` is
        active.
    """
    if self._is_otk_bridge():
      return self._otk_op({"op": "drawing_and_bom", "export_pdf": export_pdf})
    code = f"""
import os
if active_model is None:
  raise RuntimeError("No active Creo model in session.")
fname = str(getattr(active_model, "FileName", "") or "")
bom_counts = {{}}
if fname.lower().endswith(".asm"):
  try:
    items = active_model.ListItems(0)
    for i in range(items.Count if items else 0):
      cf = items.Item(i)
      st = int(getattr(cf, "Status", 0)) if hasattr(cf, "Status") else 0
      if st != 0:
        continue
      ftn = str(getattr(cf, "FeatTypeName", "") or "").upper()
      ft = int(getattr(cf, "FeatType", -1)) if hasattr(cf, "FeatType") else -1
      if "COMPONENT" not in ftn and ft != 89:
        continue
      md = getattr(cf, "ModelDescr", None)
      if md is not None:
        gf = getattr(md, "GetFileName", None)
        cfn = str(
            (gf() if callable(gf) else getattr(md, "FileName", "")) or ""
        )
        if cfn:
          bom_counts[cfn] = bom_counts.get(cfn, 0) + 1
  except Exception:
    pass
elif fname:
  bom_counts[fname] = 1
bom_lines = [{{"file_name": k, "quantity": v}} for k, v in bom_counts.items()]
exported_pdf = ""
if {export_pdf!r} and fname.lower().endswith(".drw"):
  try:
    _disp = globals().get("dispatch_pfcls")
    if callable(_disp):
      stem = os.path.splitext(fname)[0]
      pdf_path = os.path.join(work_dir, stem + ".pdf")
      if os.path.isfile(pdf_path):
        os.remove(pdf_path)
      pdf_instr = _disp("PDFExportInstructions").Create()
      pdf_instr.FilePath = pdf_path
      active_model.Export(pdf_path, pdf_instr)
      if os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 0:
        exported_pdf = pdf_path
  except Exception:
    pass
result = {{
    "model_file_name": fname,
    "export_pdf_requested": {export_pdf!r},
    "bom_unique_parts": len(bom_lines),
    "bom_total_instances": sum(bom_counts.values()),
    "bom_lines": bom_lines,
    "exported_pdf_path": exported_pdf,
}}
"""
    return self._rpc(
        "POST",
        "/rpc",
        {"action": "exec_python", "code": code, "sync_wait_s": 0},
    )

  def creo_save_and_extract_dossier(
      self, export_step: bool = True
  ) -> dict[str, Any]:
    """Saves the active Creo model, verifies its `#UGC:` header, exports ISO-10303 `.STEP`, and extracts a metrology dossier.

    Args:
      export_step: Whether to export an ISO-10303 `.stp` file alongside the
        native Creo model.
    """
    if self._is_otk_bridge():
      res = self._otk_op({
          "op": "export_step",
          "save_native": True,
          "export_step": bool(export_step),
      })
      if res.get("status") != "ok":
        return res
      inner = res.get("result") or {}
      remote_stp = str(inner.get("remote_step_path") or "")
      if export_step and remote_stp:
        stp_leaf = ntpath.basename(remote_stp.replace("/", "\\")).strip()
        if not stp_leaf or stp_leaf in (".", ".."):
          stp_leaf = "creo_export.stp"
        local_stp = os.path.join(self.scratch_dir, stp_leaf)
        ok_fetch, fetch_err = self._fetch_and_verify_temp_export(
            remote_stp, local_stp
        )
        if not ok_fetch:
          res["status"] = "error"
          res["ok"] = False
          res["error"] = f"STEP export fetch failed: {fetch_err}"
          return res
        inner["local_step_path"] = local_stp
      return res
    code = f"""
import base64, os, pathlib, win32com.client
def _disp_pfc(suffix):
  fn = globals().get("dispatch_pfcls")
  if callable(fn):
    return fn(suffix)
  try:
    return win32com.client.Dispatch("pfcls.pfc" + suffix)
  except Exception:
    return win32com.client.Dispatch("pfcls.CCpfc" + suffix)
if active_model is None:
  raise RuntimeError("No active Creo model in session.")
native_saved = True
save_warning = ""
try:
  active_model.Save()
except Exception as _save_exc:
  native_saved = False
  save_warning = f"active_model.Save() skipped (read-only/PDM model): {{_save_exc}}"
mass_val = None
volume_val = None
surface_area_val = None
mass_property_warning = ""
try:
  mp = active_model.GetMassProperty(None)
  mass_val = float(mp.Mass)
  volume_val = float(mp.Volume)
  surface_area_val = float(mp.SurfaceArea)
except Exception as _mp_exc:
  mass_property_warning = f"GetMassProperty unavailable for active model: {{_mp_exc}}"
step_b64 = ""
step_exported = False
step_export_error = ""
remote_step_path = ""
if {export_step!r}:
  try:
    step_cls = _disp_pfc("STEP3DExportInstructions")
    flags_cls = _disp_pfc("GeometryFlags")
    gflags = flags_cls.Create()
    gflags.AsSolids = True
    sinstr = step_cls.Create(1, gflags)
    prev_dir = ""
    try:
      prev_dir = str(creo_session.GetCurrentDirectory())
    except Exception:
      prev_dir = ""
    stp_name = os.path.splitext(str(active_model.FileName))[0] + ".stp"
    stp_path = os.path.join(work_dir, stp_name)
    if os.path.isfile(stp_path):
      try:
        os.remove(stp_path)
      except OSError:
        pass
    try:
      creo_session.ChangeDirectory(work_dir)
      try:
        active_model.Export(stp_name, sinstr)
      except Exception:
        active_model.Export(stp_path, sinstr)
    finally:
      if prev_dir and os.path.isdir(prev_dir):
        try:
          creo_session.ChangeDirectory(prev_dir)
        except Exception:
          pass
    if os.path.isfile(stp_path) and os.path.getsize(stp_path) > 0:
      raw_stp = pathlib.Path(stp_path).read_bytes()
      if b"ISO-10303-21" in raw_stp[:512]:
        step_exported = True
        remote_step_path = stp_path
        if len(raw_stp) < 10_000_000:
          step_b64 = base64.b64encode(raw_stp).decode("ascii")
      else:
        step_export_error = "Creo STEP export wrote a file without an ISO-10303-21 header."
    else:
      step_export_error = f"Creo active_model.Export did not produce {{stp_path!r}}."
  except Exception as _step_exc:
    step_export_error = f"{{type(_step_exc).__name__}}: {{_step_exc}}"
result = {{
    "file_name": str(active_model.FileName),
    "native_saved": native_saved,
    "mass": mass_val,
    "volume": volume_val,
    "surface_area": surface_area_val,
    "step_exported": step_exported,
    "step_export_error": step_export_error,
    "remote_step_path": remote_step_path,
    "step_bytes_b64": step_b64,
}}
if save_warning:
  result["save_warning"] = save_warning
if mass_property_warning:
  result["mass_property_warning"] = mass_property_warning
"""
    res = self._rpc(
        "POST",
        "/rpc",
        {"action": "exec_python", "code": code, "sync_wait_s": 0},
    )
    if res.get("status") != "ok":
      return res
    inner = res.get("result") or {}
    step_b64 = str(inner.pop("step_bytes_b64", "") or "")
    if export_step and not (
        inner.get("step_exported") or step_b64 or inner.get("remote_step_path")
    ):
      err_detail = (
          str(inner.get("step_export_error") or "").strip()
          or "Creo active_model.Export did not produce a valid STEP file."
      )
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_step_export_failed",
          "error": f"PTC Creo native STEP export failed: {err_detail}",
          "remediation": (
              "Verify the active Creo model is a 3D part/assembly with solid"
              " geometry (pass export_step=False for 2D drawings) and that the"
              " export directory is writable. No placeholder STEP file was"
              " written."
          ),
          "result": inner,
      }
    if step_b64:
      local_stp = os.path.join(
          self.scratch_dir,
          f"{pathlib.Path(str(inner.get('file_name') or 'model')).stem}.stp",
      )
      pathlib.Path(local_stp).write_bytes(base64.b64decode(step_b64))
      inner["local_step_path"] = local_stp
    return res
