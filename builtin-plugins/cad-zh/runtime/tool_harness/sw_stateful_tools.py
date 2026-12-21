"""Stateful SOLIDWORKS 2024/2025 + COSMOSWorks tool suite for the Antigravity harness.

Provides a dedicated worker lease (`SolidWorksStatefulSession`) against live
`SLDWORKS.exe` pools on Windows Cloudtops (`127.0.0.1:18766..18771`),
Windows-on-XBox VMs (`127.0.0.1:28766+`), or attached GemCAD desktop sessions,
with dynamic per-client version/TypeLib/FlexNet license discovery and 13
multi-turn CAD/CAE/drawing/kinematics/metrology/viewport/rendering tools via
`types.CustomizationSpec(provider_name="solidworks", ...)`.
"""

import ast
import base64
import binascii
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import dataclasses
import hashlib
import http.client
import importlib
import importlib.util
import io
import json
import math
import ntpath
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
import time
from typing import Any
import urllib.error
import urllib.request
import zlib

# pylint: disable=g-import-not-at-top
try:
  from absl import logging  # type: ignore[import-not-found]
except ImportError:
  import logging as std_logging

  logging = std_logging.getLogger("gemcad.sw")  # type: ignore[assignment]

try:
  from cad_checks import fea_trust as _fea_trust
except ImportError:
  try:
    from cad_checks import fea_trust as _fea_trust  # type: ignore[no-redef]
  except ImportError:
    _fea_trust = None  # type: ignore[assignment]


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


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  """Resolves Antigravity function_call_timeout_seconds from env or default."""
  raw = os.environ.get("GEMCAD_FUNCTION_CALL_TIMEOUT_SECONDS", "").strip()
  if raw:
    try:
      val = int(float(raw))
      if val > 0:
        return val
    except ValueError:
      pass
  return default


DEFAULT_COM_EXEC_TIMEOUT_S = 240.0
MIN_COM_EXEC_TIMEOUT_S = 30.0
MAX_COM_EXEC_TIMEOUT_S = 3600.0
DEFAULT_SESSION_INFO_TIMEOUT_S = 35.0
DEFAULT_AUDIT_TIMEOUT_S = 40.0
DEFAULT_AUDIT_ACTIVE_DOC_TIMEOUT_S = 60.0
DEFAULT_FLEXNET_PROBE_TIMEOUT_S = 10.0
DEFAULT_VIEWPORT_TIMEOUT_S = 90.0
DEFAULT_VIEWPORT_PLOT_TIMEOUT_S = 120.0
DEFAULT_RENDER_TIMEOUT_S = 150.0
DEFAULT_EXPORT_TIMEOUT_S = 180.0

_WORKER_DIAG_PROPAGATED_KEYS: tuple[str, ...] = (
    "busy",
    "busy_reason",
    "wait_for_user",
    "retryable",
    "recommended_poll_after_s",
    "job_elapsed_s",
    "error_code",
    "error_category",
    "error_remediation",
    "remediation",
    "missing_dependency",
    "com_progid",
    "hresult",
    "hresult_hex",
    "stop_retrying_ask_user",
    "do_not_retry",
    "non_destructive_timeout",
    "preexisting_modal_blocked",
    "blocking_dialogs",
    "preserved_user_pid",
    "user_session_preserved",
    "daemon_spawned_pid",
    "sw_pid",
    "worker_id",
    "sta_wedged",
    "wedged_op",
    "wedged_for_s",
    "retry_after_s",
    "do_not_poll_in_loop",
)


class SwWorkersRespawningError(RuntimeError):
  """All candidate SolidWorks workers are actively warming up or respawning.

  Attributes:
    ports: Candidate worker ports checked while attempting to acquire a lease.
    states: Mapping from worker port to the last observed health payload.
    elapsed_s: Wall time in seconds spent polling before failing fast.
  """

  def __init__(
      self,
      ports: Sequence[int],
      states: Mapping[int, Mapping[str, Any]],
      elapsed_s: float = 0.0,
  ) -> None:
    """Initializes the respawning-workers error.

    Args:
      ports: Candidate worker ports inspected during lease acquisition.
      states: Last observed health payloads keyed by worker port.
      elapsed_s: Elapsed wait time in seconds before raising.
    """
    self.ports = tuple(int(p) for p in ports)
    self.states = {int(k): dict(v) for k, v in states.items()}
    self.elapsed_s = float(elapsed_s)
    super().__init__(
        "All SolidWorks workers across ports"
        f" {self.ports} are currently warming up or respawning"
        f" (checked for {self.elapsed_s:.1f}s)."
    )


class SwWorkerInitError(RuntimeError):
  """Worker lease initialization `/exec` failed, timed out, or was busy.

  Attributes:
    port: Loopback port of the SolidWorks worker whose init failed.
    response: Structured error or busy payload returned by the worker.
  """

  def __init__(self, port: int, response: Mapping[str, Any]) -> None:
    """Initializes the worker initialization error.

    Args:
      port: Loopback port of the worker that failed initialization.
      response: Worker JSON response describing the failure or busy state.
    """
    self.port = int(port)
    self.response = dict(response)
    err_msg = str(
        self.response.get("error")
        or self.response.get("status")
        or "SolidWorks worker initialization failed"
    )
    super().__init__(err_msg)


def _is_transient_job_poll_error(resp: Any) -> bool:
  """Returns True when `/job_status` failed due to a transient transport error."""
  if not isinstance(resp, Mapping):
    return True
  st = str(resp.get("status") or "").strip().lower()
  if st in ("timeout", "unreachable"):
    return True
  err_code = str(resp.get("error_code") or "").strip().lower()
  if err_code in (
      "sw_worker_http_timeout",
      "uplink_worker_http_timeout",
  ):
    return True
  http_code = _safe_int(resp.get("http_code"), 0)
  if http_code in (502, 503, 504):
    return True
  err_txt = str(resp.get("error") or "").strip().lower()
  if st == "error" and (
      err_txt.startswith("worker connection error:")
      or err_txt.startswith("worker http timeout")
      or err_txt == "unreachable worker"
  ):
    return True
  return False


def copy_worker_diag_fields(src: Any, dst: dict[str, Any]) -> dict[str, Any]:
  """Copies actionable worker diagnostic/modal/retry fields into tool output."""
  if not isinstance(src, Mapping):
    return dst
  src_ok_val = src.get("ok")
  src_ok_explicit_false = isinstance(src_ok_val, bool) and not src_ok_val
  src_status = str(src.get("status") or "").strip().lower()
  if src_status == "session_busy":
    if str(dst.get("status") or "").strip().lower() in (
        "error",
        "session_busy",
        "",
    ):
      dst["status"] = "session_busy"
      dst["ok"] = True
      dst["busy"] = True
  elif src_status == "capability_unavailable":
    if str(dst.get("status") or "").strip().lower() in (
        "error",
        "capability_unavailable",
        "",
    ):
      dst["status"] = "capability_unavailable"
      if src_ok_explicit_false:
        dst["ok"] = False
  if (
      src_ok_explicit_false
      and "ok" not in dst
      and str(dst.get("status") or "").strip().lower() != "ok"
  ):
    dst["ok"] = False
  for key in _WORKER_DIAG_PROPAGATED_KEYS:
    if key == "recommended_poll_after_s" and key in src and src[key] is None:
      if key not in dst:
        dst[key] = None
      continue
    val = src.get(key)
    if val is None or (isinstance(val, (str, list)) and not val):
      continue
    cur = dst.get(key)
    if (
        key not in dst
        or cur is None
        or (isinstance(cur, (str, list)) and not cur)
    ):
      dst[key] = val
  if src.get("non_destructive_timeout"):
    dst["non_destructive_timeout"] = True
    usp = src.get("user_session_preserved")
    if usp is None or usp:
      dst.setdefault("user_session_preserved", True)
  if dst.get("status") == "ok" and dst.get("stop_retrying_ask_user"):
    # Never leak stale stop-retry directives if the outer call actually passed.
    dst.pop("stop_retrying_ask_user", None)
  return dst


def preflight_sw_python(python_code: str) -> dict[str, Any] | None:
  """Runs <1 ms local Python AST validation before leasing a SolidWorks worker."""
  if not (python_code or "").strip():
    return {
        "status": "error",
        "ok": False,
        "error_code": "missing_python_code",
        "stdout": "",
        "stderr": "",
        "result": None,
        "error": (
            "Provide non-empty `python_code` to execute in SolidWorks, or"
            " pass `job_id` to poll an in-flight execution."
        ),
    }
  try:
    tree = ast.parse(python_code or "", filename="<sw_exec>")
    compile(tree, "<sw_exec>", "exec")
  except SyntaxError as exc:
    return {
        "status": "error",
        "ok": False,
        "preflight_lint_failed": True,
        "error_code": "syntax_error",
        "stdout": "",
        "stderr": "",
        "result": None,
        "error": (
            f"Python SyntaxError at line {exc.lineno}, col {exc.offset}:"
            f" {exc.msg}"
        ),
        "traceback": "",
        "remediation": (
            "Fix Python syntax errors locally before sending code to the"
            " SolidWorks STA COM worker."
        ),
    }
  return None


def _build_bounded_flexnet_snippet(
    max_timeout_s: float = DEFAULT_FLEXNET_PROBE_TIMEOUT_S,
) -> str:
  """Returns an exec snippet bounding `lmutil` FlexNet probes to `max_timeout_s`."""
  bound_s = max(2.0, float(max_timeout_s))
  return f"""
import inspect as _fn_inspect
import sys as _fn_sys
import threading as _fn_thr

def _call_client_caps_bounded(**_caps_kw):
  _caps_mod = _fn_sys.modules.get("sw_client_capabilities")
  if _caps_mod is None:
    try:
      import sw_client_capabilities as _caps_mod  # pylint: disable=g-import-not-at-top
    except Exception:
      _caps_mod = None
  _skip_com = bool(_caps_kw.pop("skip_com_bind", False))
  _direct_discover = (
      getattr(_caps_mod, "discover_client_capabilities", None)
      if _caps_mod is not None
      else None
  )
  _use_direct = (_skip_com and callable(_direct_discover)) or (
      "sw_get_client_capabilities" not in globals()
  )

  def _supports_flexnet_timeout(_fn):
    try:
      return (
          callable(_fn)
          and "flexnet_timeout_s" in _fn_inspect.signature(_fn).parameters
      )
    except Exception:
      return False

  if _use_direct:
    if not callable(_direct_discover):
      return {{"ok": False, "error": "sw_client_capabilities module unavailable"}}
    _inc_docs = bool(_caps_kw.pop("include_api_docs_catalog", False))
    if _supports_flexnet_timeout(_direct_discover):
      _caps_res = _direct_discover(
          sw_app=None,
          probe_flexnet=bool(_caps_kw.get("probe_flexnet", True)),
          auto_load_simulation=False,
          auto_load_motion=False,
          flexnet_timeout_s={bound_s!r},
      )
      if _inc_docs and hasattr(_caps_mod, "CANONICAL_API_DOCS_CATALOG"):
        _caps_res["canonical_api_docs_catalog"] = (
            _caps_mod.CANONICAL_API_DOCS_CATALOG
        )
      return _caps_res
  else:
    _get_caps_fn = globals().get("sw_get_client_capabilities")
    if _supports_flexnet_timeout(_get_caps_fn):
      return _get_caps_fn(**_caps_kw, flexnet_timeout_s={bound_s!r})

  # Legacy fallback for older remote `sw_client_capabilities` modules or test
  # stubs without an explicit `flexnet_timeout_s` parameter.
  _flex_lock = None
  if _caps_mod is not None:
    _flex_lock = getattr(_caps_mod, "_gemcad_flexnet_lock", None)
    if _flex_lock is None:
      _flex_lock = _fn_thr.Lock()
      try:
        setattr(_caps_mod, "_gemcad_flexnet_lock", _flex_lock)
      except Exception:
        pass
  _lock_ctx = _flex_lock if _flex_lock is not None else _fn_thr.Lock()
  with _lock_ctx:
    _orig_flex = (
        getattr(_caps_mod, "discover_flexnet_licenses", None)
        if _caps_mod is not None
        else None
    )
    _bounded_flex = None
    if _caps_mod is not None and callable(_orig_flex):
      def _bounded_flex(sw_dir="", timeout_s={bound_s!r}):
        _eff_t = min(float(timeout_s or {bound_s!r}), {bound_s!r})
        _box = {{}}
        def _run_flex():
          try:
            _box["res"] = _orig_flex(sw_dir=sw_dir, timeout_s=_eff_t)
          except Exception as _fe:
            _box["res"] = {{
                "probed": False,
                "reason": f"flexnet_probe_error:{{_fe}}",
                "features": {{}},
                "checked_out_by_this_host": [],
            }}
        _ft = _fn_thr.Thread(target=_run_flex, daemon=True)
        _ft.start()
        _ft.join(timeout=_eff_t)
        if _ft.is_alive() or "res" not in _box:
          return {{
              "probed": False,
              "reason": "flexnet_probe_timeout_{int(bound_s)}s",
              "features": {{}},
              "checked_out_by_this_host": [],
          }}
        return _box["res"]
      _caps_mod.discover_flexnet_licenses = _bounded_flex
    try:
      if _use_direct:
        _caps_res = _direct_discover(
            sw_app=None,
            probe_flexnet=bool(_caps_kw.get("probe_flexnet", True)),
            auto_load_simulation=False,
            auto_load_motion=False,
        )
        if _inc_docs and hasattr(_caps_mod, "CANONICAL_API_DOCS_CATALOG"):
          _caps_res["canonical_api_docs_catalog"] = (
              _caps_mod.CANONICAL_API_DOCS_CATALOG
          )
        return _caps_res
      return sw_get_client_capabilities(**_caps_kw)
    finally:
      if (
          _caps_mod is not None
          and _bounded_flex is not None
          and getattr(_caps_mod, "discover_flexnet_licenses", None) is _bounded_flex
      ):
        _caps_mod.discover_flexnet_licenses = _orig_flex
"""


def _safe_float(val: Any, default: float = 0.0) -> float:
  """Safely converts `val` to a finite float, returning `default` on None/NaN/Inf/invalid."""
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, (int, float)):
    f_val = float(val)
    return f_val if math.isfinite(f_val) else default
  if isinstance(val, str):
    stripped = val.strip()
    if not stripped:
      return default
    try:
      f_val = float(stripped)
      return f_val if math.isfinite(f_val) else default
    except (ValueError, OverflowError):
      return default
  try:
    f_val = float(val)
    return f_val if math.isfinite(f_val) else default
  except (TypeError, ValueError, OverflowError):
    return default


def _opt_float(val: Any, default: float | None = None) -> float | None:
  """Converts `val` to a finite float if present, or returns `default` when None/NaN/Inf."""
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, str) and not val.strip():
    return default
  try:
    f_val = float(val)
    return f_val if math.isfinite(f_val) else default
  except (TypeError, ValueError, OverflowError):
    return default


def _safe_int(val: Any, default: int = 0) -> int:
  """Safely converts `val` to int, returning `default` on None/NaN/Inf/invalid."""
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, int):
    return val
  if isinstance(val, float):
    return int(val) if math.isfinite(val) else default
  if isinstance(val, str):
    stripped = val.strip()
    if not stripped:
      return default
    try:
      f_val = float(stripped)
      return int(f_val) if math.isfinite(f_val) else default
    except (ValueError, OverflowError):
      return default
  try:
    f_val = float(val)
    return int(f_val) if math.isfinite(f_val) else default
  except (TypeError, ValueError, OverflowError):
    return default


def _parse_vec3_floats(
    val: Any, default: tuple[float, float, float]
) -> list[float]:
  """Parses a 3D numeric vector from a sequence or comma/JSON string."""
  items: list[Any] = []
  if isinstance(val, str):
    stripped = val.strip()
    if stripped:
      parsed_json: Any = None
      if stripped.startswith("[") and stripped.endswith("]"):
        try:
          parsed_json = json.loads(stripped)
        except ValueError:
          parsed_json = None
      if isinstance(parsed_json, (list, tuple)):
        items = list(parsed_json)
      else:
        inner = stripped.strip("()[]")
        if "," in inner:
          items = [tok.strip() for tok in inner.split(",") if tok.strip()]
        else:
          items = [tok.strip() for tok in inner.split() if tok.strip()]
  elif isinstance(val, Sequence) and not isinstance(val, (bytes, bytearray)):
    items = list(val)
  out: list[float] = []
  for i in range(3):
    if i < len(items):
      out.append(_safe_float(items[i], default[i]))
    else:
      out.append(default[i])
  return out


def _normalize_optional_timeout(
    raw: Any, minimum_s: float = 5.0
) -> float | None:
  """Parses optional positive timeout_s, returning None for unbounded/default runs."""
  if isinstance(raw, str) and raw.strip().lower() == "none":
    return None
  val = _opt_float(raw, None)
  if val is None or val <= 0.0:
    return None
  return max(minimum_s, val)


def _resolve_com_exec_timeout_s(
    raw: Any, default_s: float = DEFAULT_COM_EXEC_TIMEOUT_S
) -> float:
  """Resolves SolidWorks COM execution watchdog timeout (`240s` default, `[30s, 3600s]` explicit)."""
  parsed = _normalize_optional_timeout(raw, minimum_s=MIN_COM_EXEC_TIMEOUT_S)
  if parsed is None:
    return float(default_s)
  return min(MAX_COM_EXEC_TIMEOUT_S, parsed)


def _resolve_windows_host_and_mux_socket() -> tuple[str, str]:
  """Resolves the configured Windows host and SSH ControlMaster socket dynamically."""
  win_host = ""
  sock_path = ""
  for env_key in ("GEMCAD_WINDOWS_HOST", "SW_REMOTE_HOST"):
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
      win_host = env_val
      break
  if os.name == "nt":
    if not win_host:
      try:
        win_host = (socket.gethostname() or "").strip()
      except OSError:
        win_host = ""
    return (
        win_host
        or os.environ.get("COMPUTERNAME", "").strip()
        or "<your-windows-host>",
        "",
    )
  cfg_path = os.path.expanduser("~/.gemini/config/gemcad.json")
  if os.path.isfile(cfg_path):
    try:
      with open(cfg_path, "r", encoding="utf-8") as cfg_f:
        cfg_data = json.load(cfg_f)
      if isinstance(cfg_data, dict):
        if not win_host:
          win_host = str(cfg_data.get("windows_host") or "").strip()
        raw_sock = str(cfg_data.get("ssh_control_socket") or "").strip()
        if raw_sock:
          sock_path = os.path.expanduser(raw_sock)
    except (OSError, ValueError):
      pass
  if win_host and not sock_path:
    short_h = win_host.split(".", 1)[0]
    for cand_s in (
        os.path.expanduser(f"~/.ssh/sockets/gemcad-{short_h}"),
        os.path.expanduser(f"~/.ssh/sockets/gemcad-{win_host}"),
        os.path.expanduser(f"~/.ssh/sockets/{short_h}"),
    ):
      if os.path.exists(cand_s):
        sock_path = cand_s
        break
    if not sock_path:
      sock_path = os.path.expanduser(f"~/.ssh/sockets/gemcad-{short_h}")
  return (win_host or "<your-windows-host>", sock_path)


def _is_protected_live_session() -> bool:
  """Returns True when running inside a protected live user SOLIDWORKS session."""
  if bool(globals().get("_GEMCAD_PROTECT_CLOSE", False)):
    return True
  if bool(getattr(sys, "_gemcad_hosting_user_doc", False)):
    return True
  try:
    frame = sys._getframe(1)  # pylint: disable=protected-access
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
    preserve_user_session: bool | None = None,
) -> Iterator[Any]:
  """Temporarily suspends FeatureManager tree & OpenGL redraws during batch assembly edits."""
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
      ad_attr = getattr(app_obj, "ActiveDoc", None)
      target_doc = ad_attr() if callable(ad_attr) else ad_attr
    except Exception:  # pylint: disable=broad-exception-caught
      target_doc = None
  effective_preserve = (
      bool(preserve_user_session)
      if preserve_user_session is not None
      else _is_protected_live_session()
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
    av_attr = getattr(target_doc, "ActiveView", None)
    mod_view = av_attr() if callable(av_attr) else av_attr
    if mod_view is not None:
      raw_gfx = getattr(mod_view, "EnableGraphicsUpdate", True)
      raw_gfx = raw_gfx() if callable(raw_gfx) else raw_gfx
      prev_gfx = True if raw_gfx is None else bool(raw_gfx)
      mod_view.EnableGraphicsUpdate = False
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    fm_attr = getattr(target_doc, "FeatureManager", None)
    feat_mgr = fm_attr() if callable(fm_attr) else fm_attr
    if feat_mgr is not None:
      raw_ft = getattr(feat_mgr, "EnableFeatureTree", True)
      raw_ft = raw_ft() if callable(raw_ft) else raw_ft
      prev_ft = True if raw_ft is None else bool(raw_ft)
      feat_mgr.EnableFeatureTree = False
      try:
        raw_ftw = getattr(feat_mgr, "EnableFeatureTreeWindow", True)
        raw_ftw = raw_ftw() if callable(raw_ftw) else raw_ftw
        prev_ftw = True if raw_ftw is None else bool(raw_ftw)
        feat_mgr.EnableFeatureTreeWindow = False
      except Exception:  # pylint: disable=broad-exception-caught
        pass
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  ok_exit = False
  try:
    yield target_doc
    ok_exit = True
  finally:
    if feat_mgr is not None:
      try:
        feat_mgr.EnableFeatureTree = prev_ft
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      try:
        feat_mgr.EnableFeatureTreeWindow = prev_ftw
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if mod_view is not None:
      try:
        mod_view.EnableGraphicsUpdate = prev_gfx
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if rebuild_on_exit and ok_exit and target_doc is not None:
      try:
        target_doc.ForceRebuild3(False)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      try:
        target_doc.GraphicsRedraw2()
      except Exception:  # pylint: disable=broad-exception-caught
        pass


def _safe_b64decode(raw: str | bytes, context: str = "payload") -> bytes:
  """Decodes base64 safely by stripping whitespace and padding missing `=`."""
  if isinstance(raw, bytes):
    cleaned_b = re.sub(rb"\s+", b"", raw)
    if not cleaned_b:
      return b""
    pad_len = (-len(cleaned_b)) % 4
    if pad_len == 3:
      raise ValueError(
          f"Invalid base64 {context}: truncated length"
          f" ({len(cleaned_b)} bytes, len % 4 == 1)."
      )
    padded: str | bytes = cleaned_b + (b"=" * pad_len)
  elif isinstance(raw, str):
    cleaned_s = re.sub(r"\s+", "", raw)
    if not cleaned_s:
      return b""
    pad_len = (-len(cleaned_s)) % 4
    if pad_len == 3:
      raise ValueError(
          f"Invalid base64 {context}: truncated length"
          f" ({len(cleaned_s)} chars, len % 4 == 1)."
      )
    padded = cleaned_s + ("=" * pad_len)
  else:
    raise ValueError(
        f"Invalid base64 {context}: expected str or bytes, got"
        f" {type(raw).__name__}."
    )
  try:
    return base64.b64decode(padded, validate=True)
  except (binascii.Error, ValueError) as exc:
    raise ValueError(
        f"Failed to decode base64 {context} (len={len(padded)}): {exc}"
    ) from exc


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
  return (
      struct.pack(">I", len(data))
      + chunk_type
      + data
      + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
  )


def _bmp_bytes_to_png_bytes(raw: bytes) -> bytes:
  """Converts raw Windows BMP bytes (24-bit or 32-bit BI_RGB) to PNG bytes.

  Uses Pillow when available, falling back to a pure-stdlib `struct`/`zlib`
  encoder so BMP payloads from SolidWorks `SaveBMP` or raw GDI captures are
  always materialized as native PNGs even without PIL.
  """
  if not raw or raw.startswith(_PNG_SIGNATURE):
    return raw
  if not raw.startswith(b"BM"):
    return raw
  try:
    _pil_image: Any = importlib.import_module("PIL.Image")
    with _pil_image.open(io.BytesIO(raw)) as im:
      buf = io.BytesIO()
      im.convert("RGB").save(buf, format="PNG")
      return buf.getvalue()
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  if len(raw) < 54:
    return raw
  pixel_offset = struct.unpack_from("<I", raw, 10)[0]
  dib_size = struct.unpack_from("<I", raw, 14)[0]
  if dib_size < 40 or pixel_offset >= len(raw):
    return raw
  width, height_signed = struct.unpack_from("<ii", raw, 18)
  bpp = struct.unpack_from("<H", raw, 28)[0]
  compression = struct.unpack_from("<I", raw, 30)[0]
  if width <= 0 or height_signed == 0 or compression != 0 or bpp not in (24, 32):
    return raw
  height = abs(height_signed)
  top_down = height_signed < 0
  bytes_per_px = bpp // 8
  row_stride = ((width * bytes_per_px + 3) // 4) * 4
  if pixel_offset + row_stride * height > len(raw):
    return raw
  scanlines = bytearray()
  row_indices = range(height) if top_down else range(height - 1, -1, -1)
  for y in row_indices:
    row_start = pixel_offset + y * row_stride
    scanlines.append(0)  # PNG filter type 0 (None)
    row_data = raw[row_start : row_start + width * bytes_per_px]
    if bytes_per_px == 3:
      # BGR -> RGB
      rgb_row = bytearray(width * 3)
      rgb_row[0::3] = row_data[2::3]
      rgb_row[1::3] = row_data[1::3]
      rgb_row[2::3] = row_data[0::3]
      scanlines.extend(rgb_row)
    else:
      # BGRA/BGRX -> RGB
      rgb_row = bytearray(width * 3)
      rgb_row[0::3] = row_data[2::4]
      rgb_row[1::3] = row_data[1::4]
      rgb_row[2::3] = row_data[0::4]
      scanlines.extend(rgb_row)
  ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
  idat = zlib.compress(bytes(scanlines), level=6)
  return (
      _PNG_SIGNATURE
      + _png_chunk(b"IHDR", ihdr)
      + _png_chunk(b"IDAT", idat)
      + _png_chunk(b"IEND", b"")
  )


def _ensure_png_bytes(raw: bytes) -> bytes:
  """Ensures image bytes are native PNG (auto-converting raw BMP if needed)."""
  if raw and raw.startswith(b"BM"):
    return _bmp_bytes_to_png_bytes(raw)
  return raw


def _ensure_png_file(path: str) -> bool:
  """Converts a file on disk in-place from BMP to PNG if it has BMP magic."""
  if not path or not os.path.isfile(path):
    return False
  try:
    with open(path, "rb") as rf:
      head = rf.read(8)
    if head.startswith(_PNG_SIGNATURE):
      return True
    if head.startswith(b"BM"):
      with open(path, "rb") as rf:
        raw = rf.read()
      png_bytes = _bmp_bytes_to_png_bytes(raw)
      if png_bytes.startswith(_PNG_SIGNATURE):
        with open(path, "wb") as wf:
          wf.write(png_bytes)
        return True
  except OSError:
    return False
  return False


def _materialize_embedded_images_to_pngs(
    payload: Any,
    renders_dir: str,
    prefix: str,
) -> list[str]:
  """Decodes embedded base64 BMP/PNG values in a result dict to native PNG files.

  Replaces large raw `*_bmp_b64` / `*_png_b64` / `bmp_b64` blobs with clean
  on-disk `.png` paths so callers never need inline `bmp24_to_png` scripts.
  """
  if not isinstance(payload, dict) or not payload:
    return []
  saved_paths: list[str] = []
  keys_to_check = [
      k
      for k, v in list(payload.items())
      if isinstance(k, str)
      and isinstance(v, str)
      and len(v) >= 64
      and (
          k.lower().endswith(("_b64", "_base64", "_bmp", "_png"))
          or "bmp" in k.lower()
          or "image_b64" in k.lower()
          or "viewport" in k.lower()
          or "render" in k.lower()
      )
  ]
  for key in keys_to_check:
    raw_val = payload.get(key)
    if not isinstance(raw_val, str):
      continue
    try:
      decoded = _safe_b64decode(raw_val, context=f"embedded image {key}")
    except ValueError:
      continue
    if not (decoded.startswith(b"BM") or decoded.startswith(_PNG_SIGNATURE)):
      continue
    png_bytes = _ensure_png_bytes(decoded)
    if not png_bytes.startswith(_PNG_SIGNATURE):
      continue
    os.makedirs(renders_dir, exist_ok=True)
    stem = re.sub(
        r"(_bmp_b64|_png_b64|_b64|_base64|_bmp|_png)$",
        "",
        key,
        flags=re.IGNORECASE,
    )
    safe_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_") or "image"
    out_path = os.path.join(renders_dir, f"{prefix}_{safe_stem}.png")
    try:
      with open(out_path, "wb") as wf:
        wf.write(png_bytes)
    except OSError:
      continue
    saved_paths.append(out_path)
    png_key = f"{safe_stem}_png"
    payload[png_key] = out_path
    if key != png_key:
      payload.pop(key, None)
  return saved_paths


def classify_sw_com_error_remediation(
    error_text: str,
    traceback_text: str = "",
    native_com_error: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
  """Returns structured remediation hints for SolidWorks COM infra errors."""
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

  return None


_LOW_DENSITY_MATERIAL_RE = re.compile(
    r"(?:(?:^|[^a-z0-9])"
    r"(?:air|gas|gases|nitrogen|oxygen|helium|argon|hydrogen|co2|"
    r"steam|vapor|vapour|vacuum)"
    r"(?:$|[^a-z0-9])|foam|aerogel)",
    re.IGNORECASE,
)
_MIN_SOLID_DENSITY_KG_M3 = 10.0


def is_low_density_material_name(material_name: str) -> bool:
  """Returns True when `material_name` explicitly names a gas, air, foam, or aerogel."""
  return bool(_LOW_DENSITY_MATERIAL_RE.search(str(material_name or "")))


def _apply_material_density_sanity_check(
    res: dict[str, Any],
    *,
    requested_material: str = "",
) -> dict[str, Any]:
  """Evaluates material-match and density sanity checks in-place on `res`.

  Marks `material_verified = True` only when the `.sldmat` material name
  matched and, for non-empty geometry (`verified_volume_mm3 > 0`),
  `verified_density_kg_m3 > 10.0` unless the requested material is explicitly a
  gas, air, foam, or aerogel.

  Args:
    res: Material verification dictionary returned by the Windows worker.
    requested_material: Fallback requested material name if absent from `res`.

  Returns:
    The updated `res` dictionary.
  """
  req_mat = str(
      res.get("requested_material") or requested_material or ""
  ).strip()
  applied_name = str(res.get("applied_material_name") or "").strip()
  if "applied_material_matched" in res:
    applied_matched = bool(res["applied_material_matched"])
  else:
    applied_matched = bool(applied_name)

  vol_mm3 = _safe_float(res.get("verified_volume_mm3"), 0.0)
  density = _safe_float(res.get("verified_density_kg_m3"), 0.0)
  has_volume = vol_mm3 > 0.0
  low_density_allowed = is_low_density_material_name(req_mat) or (
      applied_matched and is_low_density_material_name(applied_name)
  )
  density_implausible = (
      has_volume
      and (density <= _MIN_SOLID_DENSITY_KG_M3)
      and (not low_density_allowed)
  )
  material_verified = bool(applied_matched and not density_implausible)
  res["material_verified"] = material_verified

  if density_implausible or (
      not applied_matched
      and density <= _MIN_SOLID_DENSITY_KG_M3
      and not low_density_allowed
  ):
    res["density_warning"] = (
        f"Suspiciously low verified density ({density} kg/m^3) for solid "
        f"material {req_mat!r} (matched={applied_matched}). SolidWorks likely "
        "failed to resolve the .sldmat entry or raw CreateMassProperty2() "
        "defaulted to 1.0 kg/m^3 without UseSystemUnits. Verify the exact "
        '.sldmat database and material name (e.g. "6061-T6 (SS)" in '
        '"solidworks materials.sldmat") and inspect mass/density via '
        "sw_inspect_mass_and_inertia(doc) rather than raw mp.Density."
    )
  else:
    res.pop("density_warning", None)
  return res


@dataclasses.dataclass
class _FallbackCustomizationSpec:
  provider_name: str = ""
  tools: Sequence[Callable[..., Any]] = ()
  strict_argument_validation: bool = False
  function_call_timeout_seconds: int = _resolve_function_call_timeout_seconds()


class _FallbackTypesNamespace:
  CustomizationSpec = _FallbackCustomizationSpec  # pylint: disable=invalid-name


try:
  from _unused_pkg.third_party.host_sdk.sdk.py import types  # type: ignore[import-not-found]
except ImportError:
  types = _FallbackTypesNamespace()  # type: ignore[assignment]
# pylint: enable=g-import-not-at-top

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_posix_fcntl: Any = None
_win_msvcrt: Any = None
try:
  _posix_fcntl = importlib.import_module("fcntl")
except ImportError:
  pass

try:
  _win_msvcrt = importlib.import_module("msvcrt")
except ImportError:
  pass


def _try_flock_nb(fd_obj: Any) -> bool:
  """Acquires a non-blocking exclusive file lock on POSIX or Windows."""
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
  """Releases an advisory file lock on POSIX or Windows."""
  if fd_obj is None or getattr(fd_obj, "closed", False):
    return
  if _posix_fcntl is not None:
    try:
      _posix_fcntl.flock(fd_obj.fileno(), _posix_fcntl.LOCK_UN)
    except (OSError, ValueError):
      pass
  elif _win_msvcrt is not None:
    try:
      fd_obj.seek(0)
      _win_msvcrt.locking(fd_obj.fileno(), _win_msvcrt.LK_UNLCK, 1)
    except (OSError, ValueError):
      pass


DEFAULT_WORKER_PORTS: tuple[int, ...] = (18766, 18767, 18768, 18769)
LOCK_DIR = (
    "/tmp/sw_worker_pool_locks"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "sw_worker_pool_locks")
)
_SYNCED_RUNTIME_SIGNATURES: dict[int, str] = {}

SW_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
SW_V4_STREAM_MARKER = b"\x00\x00\x00\x04\x14\x00\x06\x00\x08\x00"
SW_STREAM_VERSION_TAGS: tuple[bytes, ...] = (
    b"\x00\x00\x00\x04",
    b"\x00\x00\x00\x05",
    b"\x00\x00\x00\x06",
    b"\x00\x00\x00\x07",
)


def verify_native_solidworks_bytes(raw_bytes: bytes) -> tuple[bool, str]:
  """Verifies that `raw_bytes` is a genuine SOLIDWORKS 2024/2025 or OLE2 binary.

  Args:
    raw_bytes: File bytes pulled from the SolidWorks worker.

  Returns:
    Tuple of `(is_valid, reason_string)`.
  """
  size_b = len(raw_bytes)
  if size_b < 8_192:
    return False, f"File too small ({size_b} bytes < 8192 bytes minimum)."
  if raw_bytes[:8] == SW_OLE2_MAGIC:
    return True, f"Valid OLE2 Compound Document ({size_b} bytes)."
  if (
      raw_bytes[4:14] == SW_V4_STREAM_MARKER
      or raw_bytes[4:8] in SW_STREAM_VERSION_TAGS
      or b"\x14\x00\x06\x00\x08\x00" in raw_bytes[8:64]
  ):
    return (
        True,
        f"Valid SOLIDWORKS 2024/2025 Stream Container ({size_b} bytes).",
    )
  return (
      False,
      f"Unrecognized header magic {raw_bytes[:14].hex()} ({size_b} bytes).",
  )


_SW_BORE_OBSTRUCTION_HELPER_CODE = """
def _audit_cylindrical_bores_detailed(doc, component_name=""):
  import math
  if "_iter_doc_solid_bodies_and_world" in globals():
    body_pairs = _iter_doc_solid_bodies_and_world(
        doc, include_world_copy=True, component_filter=component_name
    )
  elif "sw_full_toolkit" in globals() and hasattr(sw_full_toolkit, "_iter_doc_solid_bodies"):
    body_pairs = sw_full_toolkit._iter_doc_solid_bodies(
        doc, include_world_copy=True, component_filter=component_name
    )
  else:
    raw_bs = _get_solid_bodies(doc) if "_get_solid_bodies" in globals() else (doc.GetBodies2(0, False) or [])
    if not isinstance(raw_bs, (list, tuple)):
      raw_bs = []
    body_pairs = [(b, b, None, "") for b in raw_bs]
  cyl_groups = {}
  def _bore_sf(_v, _d=0.0):
    if _v is None or isinstance(_v, bool):
      return _d
    try:
      return float(_v)
    except (TypeError, ValueError):
      return _d
  for _orig_b, b, _comp_obj, comp_nm in body_pairs:
    comp_tag = str(comp_nm or "")
    try:
      faces_raw = b.GetFaces()
    except Exception:
      faces_raw = None
    faces = list(faces_raw) if isinstance(faces_raw, (list, tuple)) else []
    for f in faces:
      try:
        s = f.GetSurface()
        if s is None or not s.IsCylinder():
          continue
        cp_raw = s.CylinderParams
        if not isinstance(cp_raw, (list, tuple)):
          continue
        cp = list(cp_raw)
        if len(cp) < 7:
          continue
        ox_mm, oy_mm, oz_mm = _bore_sf(cp[0]) * 1000.0, _bore_sf(cp[1]) * 1000.0, _bore_sf(cp[2]) * 1000.0
        ax, ay, az = _bore_sf(cp[3]), _bore_sf(cp[4]), _bore_sf(cp[5])
        r_mm = _bore_sf(cp[6]) * 1000.0
        d_mm = 2.0 * r_mm
        norm = math.sqrt(ax * ax + ay * ay + az * az) or 1.0
        ax, ay, az = ax / norm, ay / norm, az / norm
        for c in (ax, ay, az):
          if abs(c) > 1e-4:
            if c < 0:
              ax, ay, az = -ax, -ay, -az
            break
        sense_raw = f.FaceInSurfaceSense
        is_concave = bool(sense_raw() if callable(sense_raw) else sense_raw)
        area_m2 = _bore_sf(f.GetArea(), 0.0)
        area_mm2 = area_m2 * 1e6
        fbox_raw = f.GetBox()
        if not isinstance(fbox_raw, (list, tuple)):
          continue
        fbox = list(fbox_raw)
        if len(fbox) < 6:
          continue
        dx = (_bore_sf(fbox[3]) - _bore_sf(fbox[0])) * 1000.0
        dy = (_bore_sf(fbox[4]) - _bore_sf(fbox[1])) * 1000.0
        dz = (_bore_sf(fbox[5]) - _bore_sf(fbox[2])) * 1000.0
        axial_len_mm = max(1e-3, abs(ax) * dx + abs(ay) * dy + abs(az) * dz)
        rad_spans = []
        if abs(ax) < 0.5:
          rad_spans.append(dx)
        if abs(ay) < 0.5:
          rad_spans.append(dy)
        if abs(az) < 0.5:
          rad_spans.append(dz)
        min_rad_span_mm = min(rad_spans) if rad_spans else d_mm
        full_cyl_area_mm2 = 2.0 * math.pi * r_mm * axial_len_mm
        arc_fraction = area_mm2 / max(1e-6, full_cyl_area_mm2)
        arc_angle_deg = min(360.0, round(arc_fraction * 360.0, 1))
        lc_raw = f.GetLoopCount
        lc_val = lc_raw() if callable(lc_raw) else lc_raw
        loop_count = int(lc_val or 0)
        if is_concave and loop_count == 2 and min_rad_span_mm >= 0.95 * d_mm:
          arc_angle_deg = 360.0
        dot = ox_mm * ax + oy_mm * ay + oz_mm * az
        px_mm = ox_mm - dot * ax
        py_mm = oy_mm - dot * ay
        pz_mm = oz_mm - dot * az
        corners_s = [
            (cx_b * ax + cy_b * ay + cz_b * az) * 1000.0
            for cx_b in (_bore_sf(fbox[0]), _bore_sf(fbox[3]))
            for cy_b in (_bore_sf(fbox[1]), _bore_sf(fbox[4]))
            for cz_b in (_bore_sf(fbox[2]), _bore_sf(fbox[5]))
        ]
        s_lo_mm, s_hi_mm = round(min(corners_s), 2), round(max(corners_s), 2)
        key = (
            comp_tag,
            is_concave,
            round(r_mm, 2),
            (round(ax, 2), round(ay, 2), round(az, 2)),
            (round(px_mm, 1), round(py_mm, 1), round(pz_mm, 1)),
        )
        cyl_groups.setdefault(key, []).append({
            "component_name": comp_tag,
            "diameter_mm": round(d_mm, 3),
            "radius_mm": round(r_mm, 3),
            "is_concave_inner_surface": is_concave,
            "axis": [round(ax, 4), round(ay, 4), round(az, 4)],
            "origin_mm": [round(ox_mm, 2), round(oy_mm, 2), round(oz_mm, 2)],
            "axial_length_mm": round(axial_len_mm, 2),
            "s_lo_mm": s_lo_mm,
            "s_hi_mm": s_hi_mm,
            "area_mm2": round(area_mm2, 2),
            "arc_angle_deg": arc_angle_deg,
            "loop_count": loop_count,
        })
      except Exception:
        pass

  def _cluster_by_axial_station(f_items):
    sorted_f = sorted(f_items, key=lambda x: (x["s_lo_mm"], x["s_hi_mm"]))
    stations = []
    for it in sorted_f:
      if not stations or it["s_lo_mm"] > stations[-1][1] + 0.5:
        stations.append([it["s_lo_mm"], it["s_hi_mm"], [it]])
      else:
        stations[-1][1] = max(stations[-1][1], it["s_hi_mm"])
        stations[-1][2].append(it)
    return [st[2] for st in stations]

  unobstructed_bores = []
  obstructed_or_partial_bores = []
  fillet_Only_cylinders = []
  convex_bosses = []
  for key, faces_list in cyl_groups.items():
    comp_tag, is_concave, r_mm, axis_t, perp_t = key
    total_arc_deg = round(min(360.0, sum(x["arc_angle_deg"] for x in faces_list)), 1)
    max_axial_mm = max(x["axial_length_mm"] for x in faces_list)
    total_loops = sum(x["loop_count"] for x in faces_list)
    entry = {
        "diameter_mm": round(2.0 * r_mm, 3),
        "radius_mm": r_mm,
        "axis": list(axis_t),
        "axis_anchor_mm": list(perp_t),
        "face_count": len(faces_list),
        "total_arc_deg": total_arc_deg,
        "axial_length_mm": max_axial_mm,
        "total_loops": total_loops,
    }
    if comp_tag:
      entry["component_name"] = comp_tag
    if not is_concave:
      convex_bosses.append(entry)
    else:
      stations = _cluster_by_axial_station(faces_list)
      coaxial_closed_boss = False
      for k2, fl2 in cyl_groups.items():
        if (
            k2[0] == comp_tag
            and (not k2[1])
            and k2[3] == axis_t
            and sum((k2[4][i] - perp_t[i]) ** 2 for i in range(3)) <= 4.0
        ):
          for st2 in _cluster_by_axial_station(fl2):
            if sum(x["arc_angle_deg"] for x in st2) >= 350.0:
              coaxial_closed_boss = True
              break
      all_stations_full_360 = bool(stations) and all(
          sum(x["arc_angle_deg"] for x in st) >= 350.0
          and len(st) == 1
          and sum(x["loop_count"] for x in st) >= 2
          for st in stations
      )
      bisected_station = None
      for st in stations:
        st_arc = round(min(360.0, sum(x["arc_angle_deg"] for x in st)), 1)
        st_loops = sum(x["loop_count"] for x in st)
        if (len(st) >= 2 and 180.0 <= st_arc < 350.0) or (
            coaxial_closed_boss and (st_arc < 350.0 or st_loops < 2)
        ):
          bisected_station = (st, st_arc, st_loops)
          break
      if all_stations_full_360:
        entry["status"] = "UNOBSTRUCTED_360_BORE"
        entry["coaxial_ear_count"] = len(stations)
        unobstructed_bores.append(entry)
      elif bisected_station is not None:
        st_f, st_arc, st_loops = bisected_station
        entry["status"] = "OBSTRUCTED_OR_BISECTED_BORE"
        comp_lbl = f" on component {comp_tag}" if comp_tag else ""
        entry["remediation"] = (
            f"Bore Dia {entry['diameter_mm']} mm{comp_lbl} at {entry['axis_anchor_mm']} is split into "
            f"{len(st_f)} partial cylindrical face(s) spanning {st_arc} deg "
            f"(loops={st_loops}) at a single axial station because a rib, web, or boss "
            f"intersects the hole interior. Reorder or re-execute Cut-Extrude "
            f"(tfm.FeatureCut4 Through-All Both Directions, T1=1, T2=1) AFTER all ribs/webs/bosses "
            f"so the bore is an unobstructed 360-deg cylinder."
        )
        obstructed_or_partial_bores.append(entry)
      else:
        entry["status"] = "PARTIAL_CONCAVE_FILLET_OR_RELIEF"
        fillet_Only_cylinders.append(entry)
  return {
      "unobstructed_360_bores": unobstructed_bores,
      "obstructed_or_bisected_bores": obstructed_or_partial_bores,
      "concave_fillets_or_reliefs_count": len(fillet_Only_cylinders),
      "concave_fillets_or_reliefs": fillet_Only_cylinders[:8],
      "convex_cylindrical_bosses": convex_bosses[:12],
  }
"""

_SW_WORKSPACE_REFERENCE_DOC = '''"""SolidWorks 2024/2025 COM Runtime Quick Reference (Pre-loaded in `sw_execute_cad_python`).

All functions below are ALREADY imported in the global namespace of
`sw_execute_cad_python`.
IMPORTANT EFFICIENCY RULE: All exact signatures and arguments are listed below.
Do NOT waste turns calling `inspect.getsource(...)` or `sw_session_info(query=...)`
before building — create your Part/Assembly and geometry directly in your first
`sw_execute_cad_python` call!

0. Document Creation, Multi-File Project Discovery & Tab Switching:
   - `doc = create_part_mmgs()` or `doc = new_part_doc()` -> creates a new `.SLDPRT` in MMGS units (`mm`, `g`, `s`).
   - `asm_doc = create_assembly_mmgs()` or `asm_doc = new_asm_doc()` -> creates a new `.SLDASM` in MMGS units.
   - `tree = sw_inspect_project_assembly_tree(project_dir_or_files)` -> uses `ISldWorks.GetDocumentDependencies2` without opening files to return `root_assemblies`, `sub_assemblies`, `referenced_parts`, `standalone_parts`, `drawings`, `missing_references`, and `recommended_entry_file`.
   - `open_docs = sw_list_open_documents()` -> enumerates all open documents (`title`, `path`, `doc_kind`, `is_active`, `component_count`).
   - `sw_activate_doc(doc_name_or_path)` / `sw_close_doc(doc_name_or_path)` -> switches or closes individual project tabs via `ActivateDoc3` / `CloseDoc` without closing sibling files (or pass `activate_doc=...` to `sw_new_or_open_document`, or `target_doc=...` to any stateful tool!).
   - `sw_set_material(material_name="6061 Alloy", doc=doc, component_name="")` -> assigns material on `.SLDPRT` or across all / selected child parts of an `.SLDASM` (`sw_set_and_verify_material(material_name=..., component_name=...)`).
   - `sw_get_material_properties(doc=doc, component_name="")` (alias `sw_get_material_and_mass_properties`) -> returns assigned material name(s) and live `mass_properties` (`sw_inspect_mass_and_inertia`) on a part or assembly.
   - `bbox = sw_get_exact_bounding_box(doc)` -> returns world-space `{"dx_mm": float, "dy_mm": float, "dz_mm": float, "min_mm": [x,y,z], "max_mm": [x,y,z]}` for both Parts and Assemblies.
   - `state = snapshot_brep_state(doc)` -> returns world-space `{"mass_g": float, "volume_mm3": float, "surface_area_mm2": float, "com_mm": [x,y,z], "bbox_mm": [...], "solid_body_count": int, "face_count": int, "edge_count": int}`.
   - `audit = run_inprocess_preflight_audit(doc, work_dir=WORK_DIR)` -> returns full B-Rep + feature tree + bore obstruction + DFM audit dict.

1. Coordinate Units & Sketch Plane UV Mapping:
   - Raw SolidWorks COM APIs (`CreateCircleByRadius`, `CreateLine`, `FeatureExtrusion2`,
     `FeatureCut4`, `FeatureFillet3`) take METERS (`0.001` = `1 mm`).
   - High-level helpers ending in `_mm` (or `draw_filleted_rectangle`, `draw_stadium_slot`)
     take MILLIMETERS.
   - Standard planes: `"Front Plane"` (`Z=0`), `"Top Plane"` (`Y=0`), `"Right Plane"` (`X=0`).
   - Offset planes: `pl_name = create_offset_plane(doc, "Top Plane", offset_m)`
   - Selecting planes: `select_plane(doc, plane_name, append=False, mark=0)`
   - IMPORTANT: On `"Top Plane"`, SolidWorks maps `sketch_v = -world_Z`!
     Always call `u, v, _ = world_xyz_to_active_sketch_uv(doc, x_m, y_m, z_m)` while a
     sketch is open so your 2D sketch entities land at exact 3D world `(X, Y, Z)`.

2. High-Level Band Extrude/Cut & 2D Sketch Helpers:
   ```python
   # Extrude a solid boss on `plane_name` from normal coordinate n_lo_m to n_hi_m (in meters):
   # TIP: Prefer `draw_filleted_rectangle` or `draw_stadium_slot` over raw `SketchManager.CreateFillet`,
   # as `draw_filleted_rectangle` builds exact tangent lines+arcs without modal corner-constraint popups.
   extrude_band_on_plane(doc, "Front Plane", -0.020, 0.020, lambda sm: (
       draw_filleted_rectangle(sm, x1_mm, y1_mm, x2_mm, y2_mm, r_mm)
   ), merge=True)

   # Cut a pocket/window on `plane_name` from n_lo_m to n_hi_m (in meters):
   cut_band_on_plane(doc, "Front Plane", -0.025, 0.025, lambda sm: (
       draw_stadium_slot(sm, cx_mm, cy_mm, length_mm, width_mm, horizontal=True)
   ))

   # Cut Through-All Both Directions (T1=1, T2=1) from `plane_name`:
   cut_through_both(doc, "Right Plane", lambda sm: (
       sm.CreateCircleByRadius(u_m, v_m, 0.0, r_m)
   ))
   ```

3. Creating Features with `TransactionalFeatureManagerProxy(doc)`:
   ```python
   tfm = TransactionalFeatureManagerProxy(doc)
   # Boss-Extrude (23 args):
   # Sd=True (single-dir) or False (midplane/2-dir), Flip=False, Dir=False,
   # T1=0 (Blind) or 1 (ThroughAll) or 6 (MidPlane), T2=0, D1=depth_m, D2=0.0
   feat = tfm.FeatureExtrusion2(
       True, False, False, 0, 0, depth_m, 0.0,
       False, False, False, False, 0.0, 0.0,
       False, False, False, False, True, True, True, 0, 0.0, False
   )

   # Cut-Extrude Through-All Both Directions (27 args):
   # Sd=False, Flip=False, Dir=False, T1=1 (ThroughAll), T2=1 (ThroughAll)
   cut_feat = tfm.FeatureCut4(
       False, False, False, 1, 1, 0.01, 0.01,
       False, False, False, False, 0.0, 0.0,
       False, False, False, False, False, True, True, True, True, False, 0, 0.0, False, False
   )
   ```

4. Feature Ordering Rule (Preventing Rib-Through-Hole Obstructions):
   - Always create all solid additive features FIRST (base plates, flanges, cylindrical
     bosses, stiffening webs/ribs/gussets) with `Merge=True` (`solid_body_count == 1`).
   - Always cut all mounting holes and load-pin bores LAST using `cut_through_both` or
     `tfm.FeatureCut4` with `Sd=False, T1=1, T2=1` (Through-All Both Directions) so ribs
     or webs never bisect or plug a cylindrical bore.
   - B-Rep Entity Query & Fillets/Chamfers (works on both `.SLDPRT` and `.SLDASM` in world coords):
     `edges = query_brep_entities(doc, kind="edge", bbox_mm=[xmin,ymin,zmin,xmax,ymax,zmax], tol_mm=2.5, component_name="")`
     Items returned by `query_brep_entities` support BOTH dict keys (`e["bbox_mm"]`,
     `e["center_mm"]`, `e["sw_obj"]`, `e["diameter_mm"]`, `e["normal_vec"]`, `e["component_name"]`) AND direct
     COM usage (`apply_fillet_edges(doc, edges, r_m)`, `apply_chamfer_edges(doc, edges, w_m)`).

5. Batch Rebuild Performance (`sw_batch_rebuild_guard`) & COM Pitfalls + Assemblies (`.SLDASM`):
   - `with sw_batch_rebuild_guard(doc):` -> MANDATORY for ANY `>3`-feature SolidWorks build (multi-body parts, die/hotspot/TIM stacks, or multi-component assemblies)! Temporarily suspends `EnableGraphicsUpdate`, `EnableFeatureTree`, and `EnableFeatureTreeWindow` during bulk COM edits and restores them + executes one clean rebuild in `finally:` (pass `rebuild_on_exit=False` when solved COSMOSWorks FEA meshes must not be invalidated).
   - COM Pitfalls: (a) For `IModeler` array methods like `CreateBodyFromBox3`, always pass a by-value double SAFEARRAY `win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(x) for x in vals])` (never `VT_BYREF`, which triggers `0x8002000D DISP_E_ARRAYISLOCKED`), or prefer sketch+extrude inside `with sw_batch_rebuild_guard(doc):`; (b) In `win32com` late binding, `EnableFeatureTree`, `EnableFeatureTreeWindow`, `EnableGraphicsUpdate`, `AddToDB`, `DisplayWhenAdded`, and `Visible` are boolean **properties** (`= False` / `= True`), NOT callable methods (`(...)` raises `TypeError: 'bool' object is not callable`).
   - `asm_doc = new_asm_doc()`
   - `comp = place_and_mate_component(asm_doc, part_or_subasm_path, x_m=0.0, y_m=0.0, z_m=0.0, rot_z_rad=0.0, rot_y_rad=0.0, apply_mates=True)` (supports both `.SLDPRT` parts and nested `.SLDASM` sub-assemblies!)
   - `mate_coaxial_or_coplanar_faces(asm_doc, comp_a, comp_b, mate_kind="concentric"|"coincident"|"distance", diameter_mm=..., normal_vec=..., distance_mm=0.0)`
   - `sw_create_exploded_view(steps=[{"component": "Pin-1", "direction": [0,0,1], "distance_mm": 40.0}], asm_doc=asm_doc)` and `sw_pack_and_go_assembly(target_zip_or_folder, asm_doc=asm_doc)`
   - `audit_assembly_kinematics_and_clashes(asm_doc)`, `sw_check_interference_matrix(asm_doc)`, and `sw_measure_clearance_between_components(comp_a, comp_b, asm_doc=asm_doc)`
   - `sw_assembly_motion_and_kinematics(study_name="Motion_Analysis_1", study_type="motion_analysis"|"basic_motion"|"animation", duration_s=1.0, n_samples=9, crank_comp_name="", sweep_deg=90.0, motion_features_json='[{"type": "rotary_motor", ...}, {"type": "spring", ...}, {"type": "contact", ...}]')` or `sw_run_motion_study(...)` inside Python: auto-loads the SOLIDWORKS Motion add-in for rigid-body `motion_analysis` (`swMotionStudyTypeAnalysis = 4`), inserts motors/springs/contacts/forces, runs `IMotionStudy.Calculate()`, and checks multi-step `IInterferenceDetectionMgr` clashes.

6. Multi-Physics COSMOSWorks FEA & Fluid/Topology Solvers (`Static`, `CTE`, `Buckling`, `Modal`, `Thermal`, `Nonlinear`, `Fluid`/`CFD`, `Topology` on Parts & Assemblies):
   - Prefer calling the native `sw_run_cosmos_fea` tool (`study_type="static"|"buckling"|"modal"|"thermal"|"nonlinear"|"fluid"|"topology"|"all"`):
     - Supports both `.SLDPRT` Parts and multi-component, multi-material `.SLDASM` Assemblies (automatically preserves per-component CAD materials, sets global bonded contact via `ICWContactManager.SetGlobalContact`, and selects faces in assembly world coordinates with optional `"component_name"` filtering in `restraint_spec_json` / `load_spec_json`; note `Topology` `StudyType=13` is `.SLDPRT`-only per SOLIDWORKS API).
     - Dynamically verifies client Simulation license tier (`Standard`, `Professional`, `Premium`) and installed solver binaries/add-ins (`sw_addin_and_entitlement_audit`), running genuine native `COSMOSWorks` (`SldWorks.Simulation.<major-15>`) solvers (`"solver_backend": "native_cosmosworks"`) with OLE2 `.CWR` `"OUT"`/`"TEM"` solver verification, AND native SOLIDWORKS Flow Simulation (`study_type="fluid"`, `floworks.tlb` + `efdsolver.exe` 3D Navier-Stokes CHT) when installed!
     - For `study_type="fluid"` (or `sw_run_flow_simulation_cfd(...)` inside `sw_execute_cad_python`): pass `load_spec_json='{"volume_flow_lpm": 2.0, "inlet_temp_c": 35.0, "outlet_pressure_pa": 101325.0, "heat_power_w": 350.0, "fluid_name": "Water"}'`. It automatically creates a `"CFD_Sealed"` configuration with thin boundary port lids (keeping `"Default"` open-ported!), solves `efdsolver.exe`, and returns `temp_max_C`, `delta_p_kpa`, `delta_t_die_c`, `velocity_max_m_s`, and `cells_total`. Run `study_type="fluid"` BEFORE COSMOSWorks `static` so port-lid creation in `"CFD_Sealed"` never invalidates solved COSMOSWorks meshes! If Flow Simulation MSI is not installed on the host, the tool returns the verbatim COM/API return code and `capability_status` so you can use installed native COSMOSWorks `thermal` (`hstar.exe`) + `static`/`cte` (`star.exe`) solvers cleanly.
     - Passing `study_type="all"` automatically solves Static, Coupled Thermo-Structural (when `delta_t_celsius` is non-zero), Linear Buckling, Modal Frequency, and Steady-State Thermal (when `heat_power_w > 0`) in one pass while preserving all solved `.CWR` databases!
     - `restraint_spec_json` and `load_spec_json` support co-planar extremal face selection (`{"axis": "Z", "target": "min"}`), cylindrical bore selection (`{"surface_type": "cylinder", "diameter_mm": 12.0}`), component filtering (`{"component_name": "BaseClevis"}`), and coordinate bounds (`z_min_mm`, `z_max_mm`, etc.).
     - CRITICAL FEA PRESERVATION RULE: Never call `doc.ForceRebuild3(...)` or `doc.EditRebuild3()` AFTER solving COSMOSWorks studies, as a model rebuild invalidates solved FEA meshes in SolidWorks! Always complete all geometry edits, material assignment, and `study_type="fluid"` Flow Simulation BEFORE running COSMOSWorks `static`/`modal`/`buckling`, then call `sw_render_inspection_pack` and `sw_save_and_extract_dossier`.
   - Or call inside `sw_execute_cad_python`:
     - `run_native_cosmos_static_or_cte(doc, part_path, study_name, mat_name, restraint_faces, mesh_sizes_mm=[4.5, 3.2], force_faces=..., force_n=..., force_axis="-Y", force_vector_n=(fx, fy, fz), restraint_type="fixed"|"roller_slider", slider_faces=..., pressure_mpa=..., torque_nm=..., delta_t_celsius=...)`
     - `run_native_cosmos_buckling(...)`, `run_native_cosmos_modal_frequency(...)`, `sw_run_cosmos_thermal_native(...)`, `sw_run_cosmos_nonlinear_native(...)`, `sw_run_cosmos_topology_native(...)`, `sw_run_flow_simulation_cfd(...)` (note: if using raw `floworks.tlb` COM directly, `fs = sw_app.GetAddInObject("{D08D09B9-5944-48DF-9269-936C312A2FEE}"); api = fs.GetAPI()`, `proj.UpdateFeatureTopolReferenciesFromSelection(0, feat)` uses `0`, and `GetNGPInterface()` returns `None` without optional SDK; NEVER substitute custom Python FEM/FV PDE solvers or `CreateImportedResultsPlot` surrogates).

7. Geometry & Parametric Optimization (`sw_optimize_parameters`, `sw_get_parameters`, `sw_set_parameters`, `run_parametric_design_study_optimization`):
   - Call `sw_optimize_parameters` (or `sw_get_parameters(doc)` / `sw_set_parameters(doc, ...)` inside `sw_execute_cad_python`) on both Parts and Assemblies! On `.SLDASM` assemblies, child component dimensions are exposed and editable directly as `"<D1@Boss-Extrude1>@<PartStem>"` with automatic child + assembly rebuild.

8. 2D Engineering Drawings & BOM, Ray-Casting, DimXpert MBD GD&T, Sustainability & Dynamic License Audit:
   - `sw_drawing_and_bom(filename="drawing.SLDDRW", export_pdf=True, export_dxf=False, insert_bom=True)`: creates ASME 3rd-angle orthographic + `*Isometric` views, imports model dimensions, inserts multi-row assembly `bom-standard.sldbomtbt` (`InsertBomTable4`), and exports `.SLDDRW` + `.PDF` + `.DXF`.
   - `sw_addin_and_entitlement_audit(...)` (`sw_get_client_capabilities`, `sw_cast_rays` with exact assembly world-to-part ray transforms returning `component_name`, `sw_dimxpert_auto_dimension_and_audit`, `sw_run_sustainability_audit`).

9. Interactive Viewport, Camera, Exploded View, Section Cutaway, Component Isolation & Simulation Plot Control (`sw_control_viewport` & `sw_navigate_viewport`):
   - Call tool `sw_control_viewport(...)` (or `sw_navigate_viewport(...)` inside Python) as a direct COM passthrough on Parts and Assemblies:
     - Multi-doc & assembly state: `target_doc="MainActuatorAssy.SLDASM"` (switches active tab via `ActivateDoc3`), `exploded_view=True|False` (`IAssemblyDoc.ShowExploded2`), `section_exclude_components_json='["LoadPin"]'` (`ISectionViewData.ExcludeComponents`, e.g. keep fasteners/pins uncut inside a sectioned housing!).
     - Standard views (`named_view`), continuous orbit/roll/pan/zoom (`rotate_xy_deg`, `rotate_point_mm`, `roll_deg`, `pan_xy_mm`, `zoom_factor`, `zoom_box_mm`, `zoom_to_fit`, `zoom_to_selection`), `display_mode`, section cutaway (`section_plane`, `section_offset_mm`, `section_rot_xy_deg`, `section_reverse`, `clear_section`).
     - Body & component visibility/isolation (`visibility_json`): `'{"hide_components": ["..."], "show_components": ["..."], "show_only_components": ["..."], "isolate_components": ["..."], "exit_isolate": true, "transparent_components": ["..."], "hide_bodies": ["..."], "show_only_bodies": ["..."]}'`.
     - COSMOSWorks simulation post-processing (`study_name`, `plot_name`, `create_plot_json`, `plot_options_json`, `activate_model_tab=True`), returning `simulation.plot_min_max` (`min_node_xyz_mm`, `max_node_xyz_mm`).
   - `sw_execute_cad_python` preserves any custom camera orientation/zoom or active simulation plot set by your code instead of snapping back to `*Isometric`.
"""
'''


def _build_target_doc_snippet(target_doc: str) -> str:
  """Builds COM snippet to switch `sw_app.ActiveDoc` via `sw_activate_doc` when `target_doc` is set."""
  td = str(target_doc or "").strip()
  if not td:
    return ""
  return (
      f"_td_req = {td!r}\nif _td_req and 'sw_activate_doc' in globals():\n "
      " _act_info = sw_activate_doc(_td_req, open_if_needed=True,"
      " sw_app=sw_app)\n  if isinstance(_act_info, dict) and not"
      " _act_info.get('activated', False):\n    raise RuntimeError(f\"Could"
      ' not activate target_doc {_td_req!r}: {_act_info}")\n'
  )


@dataclasses.dataclass
class SolidWorksStatefulSession:
  """Manages a dedicated stateful SolidWorks 2024 worker lease for one rollout.

  Keeps `sw_app.ActiveDoc` open across multi-turn tool calls by defaulting to
  `close_all_before=False` after session initialization, and synchronizes
  rendered PNGs and `.SLDPRT`/`.SLDASM` binaries into `local_workspace_dir` so
  Antigravity's built-in `view_file` and `run_command` tools can inspect them.

  Attributes:
    run_id: Unique identifier for the rollout session.
    local_workspace_dir: Local scratch directory on Cloudtop outside CitC.
    worker_ports: Candidate forwarded worker ports (`127.0.0.1:18766..18770`).
    preferred_slot: Optional preferred 0-based worker slot index.
  """

  run_id: str
  local_workspace_dir: str
  worker_ports: Sequence[int] = DEFAULT_WORKER_PORTS
  preferred_slot: int | None = None

  _copy_worker_diag_fields = staticmethod(copy_worker_diag_fields)

  _leased_slot: int | None = dataclasses.field(default=None, init=False)
  _leased_port: int | None = dataclasses.field(default=None, init=False)
  _last_leased_slot: int | None = dataclasses.field(default=None, init=False)
  _lock_fd: Any = dataclasses.field(default=None, init=False)
  _remote_work_dir: str = dataclasses.field(default="", init=False)
  _remote_session_dir: str = dataclasses.field(default="", init=False)
  _sw_pid: int = dataclasses.field(default=0, init=False)
  _sw_revision: str = dataclasses.field(default="32.5.0", init=False)
  _step_counter: int = dataclasses.field(default=0, init=False)
  _last_cosmos_telemetry: dict[str, Any] = dataclasses.field(
      default_factory=dict, init=False
  )
  _cosmos_studies_history: dict[str, dict[str, Any]] = dataclasses.field(
      default_factory=dict, init=False
  )
  _saved_cosmos_studies_snapshot: dict[str, dict[str, Any]] = dataclasses.field(
      default_factory=dict, init=False
  )
  _saved_cosmos_telemetry_snapshot: dict[str, Any] = dataclasses.field(
      default_factory=dict, init=False
  )
  _last_material_telemetry: dict[str, Any] = dataclasses.field(
      default_factory=dict, init=False
  )
  _last_saved_remote_cad_path: str = dataclasses.field(default="", init=False)
  _last_saved_remote_asm_path: str = dataclasses.field(default="", init=False)
  _last_saved_local_cad_path: str = dataclasses.field(default="", init=False)
  _last_saved_local_stl_path: str = dataclasses.field(default="", init=False)
  _last_saved_local_ref_paths: list[str] = dataclasses.field(
      default_factory=list, init=False
  )
  _last_saved_local_cwr_paths: list[str] = dataclasses.field(
      default_factory=list, init=False
  )
  _last_saved_local_flowsim_paths: list[str] = dataclasses.field(
      default_factory=list, init=False
  )
  _last_cae_contour_png: str = dataclasses.field(default="", init=False)
  _cae_contour_png_history: dict[str, str] = dataclasses.field(
      default_factory=dict, init=False
  )
  _cycle_all_cae_contour_pngs: dict[str, str] = dataclasses.field(
      default_factory=dict, init=False
  )
  _last_viewport_png: str = dataclasses.field(default="", init=False)
  _executed_code_history: list[str] = dataclasses.field(
      default_factory=list, init=False
  )
  _stdout_history: list[str] = dataclasses.field(
      default_factory=list, init=False
  )
  _stderr_history: list[str] = dataclasses.field(
      default_factory=list, init=False
  )
  _builder_claimed_metrics: dict[str, Any] = dataclasses.field(
      default_factory=dict, init=False
  )
  _quarantined_ports: dict[int, float] = dataclasses.field(
      default_factory=dict, init=False
  )
  _failover_restore_needed: bool = dataclasses.field(default=False, init=False)
  _cycle_saved_fresh: bool = dataclasses.field(default=False, init=False)
  _active_cycle_id: str = dataclasses.field(default="", init=False)
  _cached_client_capabilities: dict[str, Any] = dataclasses.field(
      default_factory=dict, init=False
  )

  def begin_new_cycle(self, cycle_id: str = "") -> None:
    """Resets per-cycle submission & CAE render state so prior-cycle artifacts never bleed."""
    prev_cyc = self._active_cycle_id or "prior"
    self._active_cycle_id = str(cycle_id or "")
    self._cycle_saved_fresh = False
    self._cycle_all_cae_contour_pngs.clear()
    self._cae_contour_png_history.clear()
    self._last_cae_contour_png = ""
    self._last_viewport_png = ""
    self._cosmos_studies_history.clear()
    self._last_cosmos_telemetry.clear()
    self._saved_cosmos_studies_snapshot.clear()
    self._saved_cosmos_telemetry_snapshot.clear()
    self._last_saved_local_cwr_paths.clear()
    self._last_saved_local_flowsim_paths.clear()
    self._executed_code_history.clear()
    self._stdout_history.clear()
    self._stderr_history.clear()
    self._builder_claimed_metrics.clear()
    # Archive prior-cycle PNGs in shared workspace/renders so mtime/name scans never bleed across cycles
    renders_dir = os.path.join(self.local_workspace_dir, "renders")
    if os.path.isdir(renders_dir):
      arch_dir = os.path.join(renders_dir, f"_archive_{prev_cyc}")
      try:
        for rfn in list(os.listdir(renders_dir)):
          rfp = os.path.join(renders_dir, rfn)
          if os.path.isfile(rfp) and rfn.lower().endswith(".png"):
            os.makedirs(arch_dir, exist_ok=True)
            shutil.move(rfp, os.path.join(arch_dir, rfn))
      except OSError:
        pass

  def __post_init__(self) -> None:
    pathlib.Path(self.local_workspace_dir).mkdir(parents=True, exist_ok=True)
    (pathlib.Path(self.local_workspace_dir) / "renders").mkdir(
        parents=True, exist_ok=True
    )
    pathlib.Path(LOCK_DIR).mkdir(parents=True, exist_ok=True)
    ref_path = (
        pathlib.Path(self.local_workspace_dir) / "sw_runtime_reference.py"
    )
    agents_md_path = pathlib.Path(self.local_workspace_dir) / "AGENTS.md"
    try:
      ref_path.write_text(_SW_WORKSPACE_REFERENCE_DOC, encoding="utf-8")
      agents_md_path.write_text(_SW_WORKSPACE_REFERENCE_DOC, encoding="utf-8")
    except OSError:
      pass

  def _record_saved_remote_cad_path(self, dp_str: str) -> None:
    """Records remote CAD path while preventing sub-part .SLDPRT from clobbering .SLDASM."""
    s = str(dp_str or "").strip()
    if not s or not s.lower().endswith((".sldprt", ".sldasm")):
      return
    if s.lower().endswith(".sldasm"):
      self._last_saved_remote_asm_path = s
      self._last_saved_remote_cad_path = s
    elif self._last_saved_remote_asm_path:
      self._last_saved_remote_cad_path = self._last_saved_remote_asm_path
    else:
      self._last_saved_remote_cad_path = s

  def _reset_document_cae_state(self) -> None:
    """Clears cached CAE study telemetry when a fresh document replaces ActiveDoc."""
    if self._cosmos_studies_history:
      self._saved_cosmos_studies_snapshot = dict(self._cosmos_studies_history)
    if self._last_cosmos_telemetry:
      self._saved_cosmos_telemetry_snapshot = dict(self._last_cosmos_telemetry)
    self._cosmos_studies_history.clear()
    self._last_cosmos_telemetry.clear()
    self._cae_contour_png_history.clear()
    self._last_cae_contour_png = ""

  def _prune_cae_history_to_live_studies(
      self, live_study_names: Sequence[str]
  ) -> None:
    """Prunes cached CAE history to studies actually present on `sw_app.ActiveDoc`."""
    live_set = {str(s).strip() for s in live_study_names if str(s).strip()}
    if not live_set:
      return
    flowsim_names: set[str] = set()
    for sname, st_rec in list(self._cosmos_studies_history.items()):
      if isinstance(st_rec, dict) and (
          int(st_rec.get("study_type_enum") or 0) == 101
          or str(st_rec.get("solver_backend") or "")
          == "native_flow_simulation_efdsolver"
      ):
        flowsim_names.add(sname)
      elif sname not in live_set:
        self._cosmos_studies_history.pop(sname, None)
    keep_set = live_set | flowsim_names
    for sname in list(self._cae_contour_png_history.keys()):
      if sname not in keep_set:
        self._cae_contour_png_history.pop(sname, None)
    for sname in list(self._cycle_all_cae_contour_pngs.keys()):
      if sname not in keep_set:
        self._cycle_all_cae_contour_pngs.pop(sname, None)
    if (
        self._last_cae_contour_png
        and self._cae_contour_png_history
        and self._last_cae_contour_png
        not in self._cae_contour_png_history.values()
    ):
      self._last_cae_contour_png = next(
          iter(reversed(list(self._cae_contour_png_history.values()))), ""
      )
    if (
        isinstance(self._last_cosmos_telemetry, dict)
        and self._last_cosmos_telemetry.get("study_name")
        and str(self._last_cosmos_telemetry.get("study_name")) not in keep_set
    ):
      self._last_cosmos_telemetry.clear()
      for st_dict in self._cosmos_studies_history.values():
        if isinstance(st_dict, dict):
          self._last_cosmos_telemetry.update(st_dict)

  def _merge_worker_cae_studies(self, cae_studies: Any) -> None:
    """Merges `_LAST_CAE_STUDIES` from the worker globals into host history."""
    if not isinstance(cae_studies, list):
      return
    for st in cae_studies:
      if isinstance(st, dict) and st.get("study_name"):
        sname = str(st["study_name"])
        prev = self._cosmos_studies_history.get(sname)
        if isinstance(prev, dict):
          merged_st = dict(prev)
          merged_st.update(st)
          self._cosmos_studies_history[sname] = merged_st
        else:
          self._cosmos_studies_history[sname] = dict(st)
        self._last_cosmos_telemetry.update(st)
    if self._cosmos_studies_history:
      self._saved_cosmos_studies_snapshot = dict(self._cosmos_studies_history)
    if self._last_cosmos_telemetry:
      self._saved_cosmos_telemetry_snapshot = dict(self._last_cosmos_telemetry)

  def _ensure_ssh_port_forwards(self) -> None:
    """Re-establishes SSH local port forwards (`18766..18770`) to the configured Windows host."""
    win_host, sock_path = _resolve_windows_host_and_mux_socket()
    if (
        not win_host
        or win_host == "<your-windows-host>"
        or not sock_path
        or not os.path.exists(sock_path)
    ):
      return
    for p in self.worker_ports:
      try:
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
                f"127.0.0.1:{p}:127.0.0.1:{p - 10000 if p >= 18766 else p}",
                win_host,
            ],
            check=False,
            capture_output=True,
            timeout=5.0,
        )
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  def _loopback_auth_headers(self, port: int) -> dict[str, str]:
    """Returns extra auth headers for requests to the worker on `port`.

    Reads configured daemon token environment variables
    (`GEMCAD_SW_DAEMON_TOKEN`, `GEMCAD_DAEMON_TOKEN`, `GEMCAD_LOOPBACK_TOKEN`,
    or `GEMCAD_LOOPBACK_TOKEN_PATH`). Subclasses override this for per-process
    bridges or transport-managed token files.

    Args:
      port: Loopback worker port the request targets.

    Returns:
      Header names mapped to values; empty when no token is configured.
    """
    del port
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

  def _http_get_json(self, port: int, path: str, timeout_s: float = 8.0) -> Any:
    url = f"http://127.0.0.1:{port}{path}"
    eff_get_timeout = max(1.0, _safe_float(timeout_s, 8.0))
    for attempt in range(2):
      req = urllib.request.Request(
          url, headers=self._loopback_auth_headers(port), method="GET"
      )
      try:
        with _LOOPBACK_OPENER.open(req, timeout=eff_get_timeout) as resp:
          return json.loads(resp.read().decode("utf-8"))
      except urllib.error.HTTPError:
        # HTTP errors (e.g. 503 warming_up/respawning) prove the daemon is
        # reachable; do not retry port-forward setup.
        raise
      except (
          urllib.error.URLError,
          http.client.RemoteDisconnected,
          ConnectionError,
      ):
        if attempt == 0:
          self._ensure_ssh_port_forwards()
          time.sleep(0.3)
          continue
        raise

  def _http_post_json(
      self,
      port: int,
      path: str,
      payload: dict[str, Any],
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    url = f"http://127.0.0.1:{port}{path}"
    eff_payload = dict(payload)
    eff_http_timeout = _normalize_optional_timeout(timeout_s)
    header_timeout: str
    socket_timeout: float
    if path == "/exec" and "timeout_s" not in eff_payload:
      if eff_http_timeout is None:
        eff_payload["timeout_s"] = DEFAULT_COM_EXEC_TIMEOUT_S
        header_timeout = str(DEFAULT_COM_EXEC_TIMEOUT_S + 20.0)
        socket_timeout = DEFAULT_COM_EXEC_TIMEOUT_S + 20.0
      else:
        inner_timeout = max(MIN_COM_EXEC_TIMEOUT_S, eff_http_timeout - 10.0)
        eff_payload["timeout_s"] = inner_timeout
        socket_timeout = max(eff_http_timeout, inner_timeout + 10.0)
        header_timeout = str(socket_timeout)
    elif path == "/exec" and eff_http_timeout is None:
      req_inner = _normalize_optional_timeout(
          eff_payload.get("timeout_s"), minimum_s=MIN_COM_EXEC_TIMEOUT_S
      )
      if req_inner is not None:
        eff_inner = min(MAX_COM_EXEC_TIMEOUT_S, req_inner)
      else:
        eff_inner = DEFAULT_COM_EXEC_TIMEOUT_S
      eff_payload["timeout_s"] = eff_inner
      header_timeout = str(eff_inner + 20.0)
      socket_timeout = eff_inner + 20.0
    elif path == "/exec" and eff_http_timeout is not None:
      req_inner = _normalize_optional_timeout(
          eff_payload.get("timeout_s"),
          minimum_s=min(MIN_COM_EXEC_TIMEOUT_S, eff_http_timeout),
      )
      if req_inner is not None:
        req_inner = min(MAX_COM_EXEC_TIMEOUT_S, req_inner)
      if req_inner is not None and (
          eff_http_timeout >= MIN_COM_EXEC_TIMEOUT_S
          or req_inner >= MIN_COM_EXEC_TIMEOUT_S
      ):
        socket_timeout = max(eff_http_timeout, req_inner + 10.0)
      else:
        socket_timeout = eff_http_timeout
      header_timeout = str(socket_timeout)
    else:
      header_timeout = (
          "none" if eff_http_timeout is None else str(eff_http_timeout)
      )
      socket_timeout = (
          MAX_COM_EXEC_TIMEOUT_S
          if eff_http_timeout is None
          else eff_http_timeout
      )
    body = json.dumps(eff_payload).encode("utf-8")
    for attempt in range(2):
      req = urllib.request.Request(
          url,
          data=body,
          headers={
              "Content-Type": "application/json",
              "X-GemCAD-Timeout-Seconds": header_timeout,
              **self._loopback_auth_headers(port),
          },
          method="POST",
      )
      try:
        with _LOOPBACK_OPENER.open(req, timeout=socket_timeout) as resp:
          parsed = json.loads(resp.read().decode("utf-8"))
          if isinstance(parsed, dict):
            self._maybe_evict_dead_leased_worker(port, parsed)
          return parsed
      except urllib.error.HTTPError as e:
        raw_err = e.read().decode("utf-8", errors="replace")
        try:
          parsed_err = json.loads(raw_err)
          if isinstance(parsed_err, dict):
            parsed_err.setdefault("http_code", e.code)
            self._maybe_evict_dead_leased_worker(port, parsed_err)
          return parsed_err
        except json.JSONDecodeError:
          err_dict = {"status": "error", "http_code": e.code, "error": raw_err}
          self._maybe_evict_dead_leased_worker(port, err_dict)
          return err_dict
      except TimeoutError as e:
        eff_timeout_disp = (
            eff_http_timeout if eff_http_timeout is not None else socket_timeout
        )
        return {
            "status": "error",
            "error_code": "sw_worker_http_timeout",
            "error": f"Worker HTTP timeout after {eff_timeout_disp}s: {e}",
        }
      except (
          urllib.error.URLError,
          http.client.RemoteDisconnected,
          ConnectionError,
      ) as e:
        if attempt == 0:
          self._ensure_ssh_port_forwards()
          time.sleep(0.4)
          continue
        return {"status": "error", "error": f"Worker connection error: {e}"}
    return {"status": "error", "error": "Unreachable worker"}

  def _maybe_evict_dead_leased_worker(
      self, port: int, resp: Mapping[str, Any]
  ) -> None:
    """Quarantines a dead/unspawnable multi-worker slot and releases its lease."""
    if port != self._leased_port or len(self.worker_ports) <= 1:
      return
    attached_pid = int(getattr(self, "_attached_sw_pid", 0) or 0)
    if getattr(self, "_protect_user_session", False) or attached_pid > 0:
      return
    err_txt = str(resp.get("error") or "")
    err_code = str(resp.get("error_code") or "")
    dead_markers = (
        "Failed to bind or spawn dedicated SldWorks.Application",
        "wedged PID 0 recycled",
        "XboxWindowsGuest stream is not open",
        "Stream closed by server",
    )
    if err_code != "sw_worker_respawning" and not any(
        marker in err_txt for marker in dead_markers
    ):
      return
    self._quarantined_ports[port] = time.monotonic() + 180.0
    self._failover_restore_needed = True
    if self._lock_fd is not None:
      _funlock(self._lock_fd)
      try:
        self._lock_fd.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    self._lock_fd = None
    self._leased_port = None
    self._leased_slot = None
    self._last_leased_slot = None
    self._remote_session_dir = ""
    logging.warning(
        "Quarantined dead SolidWorks worker port %d for 180s (%s); next tool "
        "call will fail over to a healthy sibling worker.",
        port,
        err_txt[:160],
    )

  def _stage_failover_cad_files(self, port: int) -> None:
    """Re-stages saved local CAD/reference binaries onto a newly leased worker."""
    if not self._failover_restore_needed:
      return
    self._failover_restore_needed = False
    for ref_local in list(self._last_saved_local_ref_paths):
      if ref_local and os.path.isfile(ref_local):
        try:
          with open(ref_local, "rb") as rf:
            ref_b64 = base64.b64encode(rf.read()).decode("ascii")
          self._http_post_json(
              port,
              "/write_file",
              {
                  "path": (
                      f"{self._remote_session_dir}\\{os.path.basename(ref_local)}"
                  ),
                  "data_b64": ref_b64,
              },
              timeout_s=30.0,
          )
        except OSError:
          pass
    if self._last_saved_local_cad_path and os.path.isfile(
        self._last_saved_local_cad_path
    ):
      try:
        with open(self._last_saved_local_cad_path, "rb") as rf:
          cad_b64 = base64.b64encode(rf.read()).decode("ascii")
        staged_cad = (
            f"{self._remote_session_dir}\\"
            f"{os.path.basename(self._last_saved_local_cad_path)}"
        )
        w_resp = self._http_post_json(
            port,
            "/write_file",
            {"path": staged_cad, "data_b64": cad_b64},
            timeout_s=45.0,
        )
        if w_resp.get("status") == "ok":
          self._record_saved_remote_cad_path(staged_cad)
      except OSError:
        pass

  def _maybe_hot_sync_remote_runtime_files(self, port: int) -> None:
    """Ensures `C:\\sw_pool\\sw_client_capabilities.py`, `sw_com_helpers_runtime.py`, and `sw_full_toolkit.py` match local sources."""
    caps_bytes = b""
    sdk_bytes = b""
    helpers_bytes = b""
    toolkit_bytes = b""
    introspect_bytes = b""
    bench_candidates = [pathlib.Path(__file__).resolve().parent.parent]
    env_bench = os.environ.get("GEMCAD_BENCHMARK_DIR", "").strip()
    if env_bench:
      bench_candidates.insert(0, pathlib.Path(env_bench).expanduser())
    for bench_root in bench_candidates:
      try:
        if (
            not introspect_bytes
            and (
                bench_root
                / "tool_harness"
                / "runtime_scripts"
                / "runtime_introspect.py"
            ).is_file()
        ):
          introspect_bytes = (
              bench_root
              / "tool_harness"
              / "runtime_scripts"
              / "runtime_introspect.py"
          ).read_bytes()
        if (
            not caps_bytes
            and (bench_root / "harness" / "sw_client_capabilities.py").is_file()
        ):
          caps_bytes = (
              bench_root / "harness" / "sw_client_capabilities.py"
          ).read_bytes()
        if (
            not sdk_bytes
            and (bench_root / "harness" / "solidworks_sdk.py").is_file()
        ):
          sdk_bytes = (
              bench_root / "harness" / "solidworks_sdk.py"
          ).read_bytes()
        if (
            not toolkit_bytes
            and (bench_root / "harness" / "sw_full_toolkit.py").is_file()
        ):
          toolkit_bytes = (
              bench_root / "harness" / "sw_full_toolkit.py"
          ).read_bytes()
        for hlp_cand in (
            bench_root / "harness" / "sw_com_helpers.py",
            bench_root
            / "autojudge_v3"
            / "datasets"
            / "defg_generators"
            / "sw_com_helpers.py",
        ):
          if not helpers_bytes and hlp_cand.is_file():
            spec_hlp = importlib.util.spec_from_file_location(
                "_sw_com_helpers_hot_sync", str(hlp_cand)
            )
            if spec_hlp is not None and spec_hlp.loader is not None:
              sw_hlp_mod = importlib.util.module_from_spec(spec_hlp)
              spec_hlp.loader.exec_module(sw_hlp_mod)
              hlp_src = "\n".join([
                  sw_hlp_mod.COMMON_SW_PREAMBLE,
                  sw_hlp_mod.COSMOS_NATIVE_STATIC_HELPER,
                  sw_hlp_mod.COSMOS_3D_THERMAL_AND_CFD_SOLVER,
                  sw_hlp_mod.ASM_COMPONENT_AND_GEAR_HELPER,
                  sw_hlp_mod.DFM_AND_DIMXPERT_COM_HELPER,
              ])
              helpers_bytes = hlp_src.encode("utf-8")
              break
      except Exception:  # pylint: disable=broad-exception-caught
        continue

    plugin_rt_candidates: list[pathlib.Path] = []
    env_plugin_root = os.environ.get("GEMCAD_PLUGIN_ROOT", "").strip()
    if env_plugin_root:
      plugin_rt_candidates.append(
          pathlib.Path(env_plugin_root).expanduser() / "runtime"
      )
    here_rt = pathlib.Path(__file__).resolve().parent.parent
    if here_rt not in plugin_rt_candidates:
      plugin_rt_candidates.append(here_rt)
    for plugin_dir_name in ("cad", "gemcad"):
      cand_rt = (
          pathlib.Path.home()
          / ".gemini"
          / "config"
          / "plugins"
          / plugin_dir_name
          / "runtime"
      )
      if cand_rt not in plugin_rt_candidates:
        plugin_rt_candidates.append(cand_rt)

    for plugin_rt in plugin_rt_candidates:
      for sub_dir in (plugin_rt, plugin_rt / "harness"):
        if not caps_bytes:
          try:
            cand = sub_dir / "sw_client_capabilities.py"
            if cand.is_file():
              caps_bytes = cand.read_bytes()
          except OSError:
            pass
        if not sdk_bytes:
          try:
            cand = sub_dir / "solidworks_sdk.py"
            if cand.is_file():
              sdk_bytes = cand.read_bytes()
          except OSError:
            pass
        if not helpers_bytes:
          try:
            cand = sub_dir / "sw_com_helpers_runtime.py"
            if cand.is_file():
              helpers_bytes = cand.read_bytes()
          except OSError:
            pass
        if not helpers_bytes:
          try:
            cand = sub_dir / "sw_com_helpers.py"
            if cand.is_file():
              spec_hlp = importlib.util.spec_from_file_location(
                  "_sw_com_helpers_plugin_sync", str(cand)
              )
              if spec_hlp is not None and spec_hlp.loader is not None:
                sw_hlp_mod = importlib.util.module_from_spec(spec_hlp)
                spec_hlp.loader.exec_module(sw_hlp_mod)
                hlp_src = "\n".join([
                    sw_hlp_mod.COMMON_SW_PREAMBLE,
                    sw_hlp_mod.COSMOS_NATIVE_STATIC_HELPER,
                    sw_hlp_mod.COSMOS_3D_THERMAL_AND_CFD_SOLVER,
                    sw_hlp_mod.ASM_COMPONENT_AND_GEAR_HELPER,
                    sw_hlp_mod.DFM_AND_DIMXPERT_COM_HELPER,
                ])
                helpers_bytes = hlp_src.encode("utf-8")
          except Exception:  # pylint: disable=broad-exception-caught
            pass
        if not toolkit_bytes:
          try:
            cand = sub_dir / "sw_full_toolkit.py"
            if cand.is_file():
              toolkit_bytes = cand.read_bytes()
          except OSError:
            pass
    if not introspect_bytes:
      introspect_cands = [
          pathlib.Path(__file__).resolve().parent
          / "runtime_scripts"
          / "runtime_introspect.py",
      ]
      for plugin_rt in plugin_rt_candidates:
        introspect_cands.extend([
            plugin_rt / "runtime_scripts" / "runtime_introspect.py",
            plugin_rt
            / "tool_harness"
            / "runtime_scripts"
            / "runtime_introspect.py",
            plugin_rt
            / "tool_harness"
            / "runtime_scripts"
            / "runtime_introspect.py",
        ])
      for _rt_cand in introspect_cands:
        try:
          if _rt_cand.is_file():
            introspect_bytes = _rt_cand.read_bytes()
            break
        except OSError:
          continue

    if (
        not caps_bytes
        and not sdk_bytes
        and not helpers_bytes
        and not toolkit_bytes
        and not introspect_bytes
    ):
      return
    cap_sha = hashlib.sha256(caps_bytes).hexdigest() if caps_bytes else ""
    sdk_sha = hashlib.sha256(sdk_bytes).hexdigest() if sdk_bytes else ""
    hlp_sha = hashlib.sha256(helpers_bytes).hexdigest() if helpers_bytes else ""
    ftk_sha = hashlib.sha256(toolkit_bytes).hexdigest() if toolkit_bytes else ""
    int_sha = (
        hashlib.sha256(introspect_bytes).hexdigest() if introspect_bytes else ""
    )
    combined_sig = f"{cap_sha}:{sdk_sha}:{hlp_sha}:{ftk_sha}:{int_sha}"
    if _SYNCED_RUNTIME_SIGNATURES.get(port) == combined_sig:
      return

    cap_b64 = base64.b64encode(caps_bytes).decode("ascii") if caps_bytes else ""
    sdk_b64 = base64.b64encode(sdk_bytes).decode("ascii") if sdk_bytes else ""
    hlp_b64 = (
        base64.b64encode(helpers_bytes).decode("ascii") if helpers_bytes else ""
    )
    ftk_b64 = (
        base64.b64encode(toolkit_bytes).decode("ascii") if toolkit_bytes else ""
    )
    int_b64 = (
        base64.b64encode(introspect_bytes).decode("ascii")
        if introspect_bytes
        else ""
    )
    sync_code = (
        "import base64, hashlib, os\n"
        "if globals().get('GEMCAD_LOCAL_INPROC_BRIDGE'):\n"
        "  result = {'updated_capabilities': False, 'updated_sdk': False,"
        " 'updated_helpers': False, 'updated_toolkit': False,"
        " 'skipped_local_inproc': True}\n"
        "else:\n"
        "  def _sync_one(dst_p, exp_sha, b64_s):\n"
        "    if not exp_sha or not b64_s:\n"
        "      return False\n"
        "    os.makedirs(os.path.dirname(dst_p), exist_ok=True)\n"
        "    if os.path.isfile(dst_p):\n"
        "      try:\n"
        "        with open(dst_p, 'rb') as rf:\n"
        "          if hashlib.sha256(rf.read()).hexdigest() == exp_sha:\n"
        "            return False\n"
        "      except OSError:\n"
        "        pass\n"
        "    raw = base64.b64decode(b64_s)\n"
        "    tmp_p = f'{dst_p}.tmp.{os.getpid()}'\n"
        "    with open(tmp_p, 'wb') as wf:\n"
        "      wf.write(raw)\n"
        "    os.replace(tmp_p, dst_p)\n"
        "    return True\n"
        "  u_cap = _sync_one(r'C:\\sw_pool\\sw_client_capabilities.py',"
        f" {cap_sha!r}, {cap_b64!r})\n"
        "  u_sdk = _sync_one(r'C:\\sw_pool\\solidworks_sdk.py',"
        f" {sdk_sha!r}, {sdk_b64!r})\n"
        "  u_hlp = _sync_one(r'C:\\sw_pool\\sw_com_helpers_runtime.py',"
        f" {hlp_sha!r}, {hlp_b64!r})\n"
        "  u_ftk = _sync_one(r'C:\\sw_pool\\sw_full_toolkit.py',"
        f" {ftk_sha!r}, {ftk_b64!r})\n"
        "  u_int = _sync_one(r'C:\\sw_pool\\runtime_introspect.py',"
        f" {int_sha!r}, {int_b64!r})\n"
        "  import importlib, sys\n"
        "  if u_hlp or 'ensure_active_cae_contour_visible' not in globals():\n"
        "    try:\n"
        "      if os.path.isfile(r'C:\\sw_pool\\sw_com_helpers_runtime.py'):\n"
        "        exec(open(r'C:\\sw_pool\\sw_com_helpers_runtime.py', 'r',"
        " encoding='utf-8').read(), globals())\n"
        "    except Exception:\n"
        "      pass\n"
        "  for _mname in ('sw_client_capabilities', 'solidworks_sdk',"
        " 'sw_full_toolkit', 'runtime_introspect'):\n"
        "    if _mname in sys.modules:\n"
        "      try:\n"
        "        importlib.reload(sys.modules[_mname])\n"
        "      except Exception:\n"
        "        pass\n"
        "  if u_ftk:\n"
        "    try:\n"
        "      from sw_full_toolkit import *\n"
        "    except Exception:\n"
        "      pass\n"
        "  result = {'updated_capabilities': u_cap, 'updated_sdk': u_sdk,"
        " 'updated_helpers': u_hlp, 'updated_toolkit': u_ftk}\n"
    )
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": sync_code,
            "close_all_before": False,
            "preload_sw_helpers": False,
        },
        timeout_s=30.0,
    )
    if resp.get("status") == "ok":
      _SYNCED_RUNTIME_SIGNATURES[port] = combined_sig

  def ensure_leased(self, lease_timeout_s: float | None = None) -> int:
    """Acquires an exclusive lock on a healthy idle SolidWorks worker port.

    Args:
      lease_timeout_s: Optional wall-clock deadline in seconds for acquiring a
        worker slot (`None` uses `GEMCAD_SW_LEASE_TIMEOUT_S` or 30.0s).

    Returns:
      The leased local port (`18766..18770`).

    Raises:
      RuntimeError: If no healthy SolidWorks worker can be leased within the
        deadline or if all worker ports are unreachable.
    """
    if self._leased_port is not None:
      return self._leased_port

    if lease_timeout_s is not None and lease_timeout_s > 0:
      eff_lease_timeout = float(lease_timeout_s)
    else:
      try:
        eff_lease_timeout = float(
            os.environ.get("GEMCAD_SW_LEASE_TIMEOUT_S", "30.0")
        )
      except ValueError:
        eff_lease_timeout = 30.0
      if eff_lease_timeout <= 0:
        eff_lease_timeout = 30.0
    lease_started = time.monotonic()
    lease_deadline = lease_started + eff_lease_timeout
    respawning_deadline = lease_started + min(eff_lease_timeout, 10.0)
    last_respawning_states: dict[int, dict[str, Any]] = {}
    last_init_error: SwWorkerInitError | None = None

    candidate_indices = list(range(len(self.worker_ports)))
    pref_idx = (
        self._last_leased_slot
        if self._last_leased_slot is not None
        else self.preferred_slot
    )
    if pref_idx is not None and 0 <= pref_idx < len(self.worker_ports):
      candidate_indices.remove(pref_idx)
      candidate_indices.insert(0, pref_idx)

    os.makedirs(LOCK_DIR, exist_ok=True)
    wedged_ports_seen: dict[int, dict[str, Any]] = {}
    for attempt in range(30):
      now_mono = time.monotonic()
      if attempt > 0 and now_mono >= lease_deadline:
        break
      any_reachable_or_locked = False
      pass_respawning_states: dict[int, dict[str, Any]] = {}
      pass_wedged_states: dict[int, dict[str, Any]] = {}
      pass_completed = True
      for slot_idx in candidate_indices:
        if attempt > 0 and time.monotonic() >= lease_deadline:
          pass_completed = False
          break
        port = self.worker_ports[slot_idx]
        if (
            attempt < 15
            and len(candidate_indices) > 1
            and self._quarantined_ports.get(port, 0.0) > now_mono
        ):
          if port in wedged_ports_seen:
            pass_wedged_states[port] = wedged_ports_seen[port]
          any_reachable_or_locked = True
          continue
        os.makedirs(LOCK_DIR, exist_ok=True)
        lock_path = os.path.join(LOCK_DIR, f"worker_slot_{slot_idx}.lock")
        fd = open(lock_path, "a+", encoding="utf-8")
        if not _try_flock_nb(fd):
          fd.close()
          any_reachable_or_locked = True
          continue

        remaining = lease_deadline - time.monotonic()
        probe_timeout = max(1.0, min(5.0, remaining)) if attempt > 0 else 5.0
        try:
          health = self._http_get_json(port, "/health", timeout_s=probe_timeout)
        except urllib.error.HTTPError as http_err:
          if http_err.code == 503:
            raw_503 = ""
            try:
              raw_503 = http_err.read().decode("utf-8", errors="replace")
              body_503 = json.loads(raw_503) if raw_503 else {}
            except (OSError, ValueError):
              body_503 = {}
            if not isinstance(body_503, dict):
              body_503 = {}
            st_503 = str(body_503.get("status") or "").strip().lower()
            if (
                st_503 in ("warming_up", "respawning")
                or bool(body_503.get("warming_up"))
                or bool(body_503.get("respawning"))
            ):
              pass_respawning_states[port] = {
                  **body_503,
                  "http_code": 503,
              }
              any_reachable_or_locked = True
          _funlock(fd)
          fd.close()
          continue
        except Exception:  # pylint: disable=broad-exception-caught
          _funlock(fd)
          fd.close()
          continue
        any_reachable_or_locked = True
        health_status = str(health.get("status") or "").strip().lower()
        if (
            health_status in ("warming_up", "respawning")
            or bool(health.get("warming_up"))
            or bool(health.get("respawning"))
        ):
          pass_respawning_states[port] = dict(health)

        if bool(health.get("sta_wedged")):
          pass_wedged_states[port] = dict(health)
          wedged_ports_seen[port] = pass_wedged_states[port]
          _funlock(fd)
          fd.close()
          continue
        wedged_ports_seen.pop(port, None)

        if health.get("status") == "ok" and not health.get("busy", False):
          attached_pid = int(getattr(self, "_attached_sw_pid", 0) or 0)
          explicit_protect = bool(
              getattr(self, "_protect_user_session", False) or attached_pid > 0
          )
          worker_hosts_user_doc = bool(health.get("hosting_user_doc", False))
          worker_pid = int(health.get("sw_pid") or 0)
          is_bridge_only = bool(health.get("bridge_only", False))
          if (
              len(candidate_indices) > 1
              and not explicit_protect
              and not is_bridge_only
          ):
            health_err = str(health.get("error") or "").strip()
            has_dead_hwnd = (
                "sw_hwnd" in health and int(health.get("sw_hwnd") or 0) <= 0
            )
            has_dead_pid = "sw_pid" in health and worker_pid <= 0
            if health_err or has_dead_hwnd or has_dead_pid:
              self._quarantined_ports[port] = now_mono + 120.0
              _funlock(fd)
              fd.close()
              continue
          if (
              worker_hosts_user_doc
              and not explicit_protect
              and attempt == 0
              and len(candidate_indices) > 1
          ):
            _funlock(fd)
            fd.close()
            continue
          if (
              attached_pid > 0
              and worker_hosts_user_doc
              and worker_pid > 0
              and worker_pid != attached_pid
              and attempt == 0
              and len(candidate_indices) > 1
          ):
            _funlock(fd)
            fd.close()
            continue
          prev_slot = self._last_leased_slot
          prev_remote_dir = self._remote_session_dir
          prev_failover = self._failover_restore_needed
          prev_remote_work_dir = self._remote_work_dir
          prev_sw_pid = self._sw_pid
          prev_sw_revision = self._sw_revision
          self._leased_slot = slot_idx
          self._last_leased_slot = slot_idx
          self._leased_port = port
          self._lock_fd = fd
          self._remote_work_dir = str(
              health.get("work_dir") or f"C:\\sw_pool\\worker_{slot_idx}"
          )
          new_session_dir = f"{self._remote_work_dir}\\antigravity_{self.run_id}"
          if prev_slot is not None or (
              self._remote_session_dir
              and self._remote_session_dir != new_session_dir
          ):
            self._failover_restore_needed = True
          self._remote_session_dir = new_session_dir
          self._sw_pid = worker_pid
          self._sw_revision = str(health.get("sw_revision") or "32.5.0")
          self._maybe_hot_sync_remote_runtime_files(port)
          protect_user = bool(explicit_protect or worker_hosts_user_doc)
          if not protect_user:
            self._stage_failover_cad_files(port)
          reopen_snippet = ""
          if self._last_saved_remote_cad_path and not protect_user:
            reopen_snippet = (
                f"if os.path.exists(r'{self._last_saved_remote_cad_path}'):\n "
                f" try:\n    sw_open_doc(r'{self._last_saved_remote_cad_path}',"
                " sw_app=sw_app, silent=True)\n  except Exception:\n    pass\n"
            )
          close_snippet = (
              ""
              if protect_user
              else (
                  "try:\n"
                  "  if sw_app is not None:\n"
                  "    sw_app.CloseAllDocuments(True)\n"
                  "except Exception:\n"
                  "  pass\n"
              )
          )
          init_code = (
              "import os, importlib, importlib.util, sys\n"
              "STRICT_REAL_SOLVE = True\n"
              f"os.makedirs(r'{self._remote_session_dir}', exist_ok=True)\n"
              "if not globals().get('GEMCAD_LOCAL_INPROC_BRIDGE'):\n"
              "  while r'C:\\sw_pool' in sys.path:\n"
              "    sys.path.remove(r'C:\\sw_pool')\n"
              "  sys.path.insert(0, r'C:\\sw_pool')\n"
              "  for _mname, _mpath in (\n"
              "      ('sw_client_capabilities',"
              " r'C:\\sw_pool\\sw_client_capabilities.py'),\n"
              "      ('solidworks_sdk', r'C:\\sw_pool\\solidworks_sdk.py'),\n"
              "      ('sw_full_toolkit', r'C:\\sw_pool\\sw_full_toolkit.py'),\n"
              "  ):\n"
              "    if os.path.isfile(_mpath):\n"
              "      try:\n"
              "        _spec = importlib.util.spec_from_file_location("
              "_mname, _mpath)\n"
              "        if _spec is not None and _spec.loader is not None:\n"
              "          _mod = importlib.util.module_from_spec(_spec)\n"
              "          sys.modules[_mname] = _mod\n"
              "          _spec.loader.exec_module(_mod)\n"
              "          globals()[_mname] = _mod\n"
              "          if _mname == 'sw_full_toolkit':\n"
              "            for _pub_k in dir(_mod):\n"
              "              if not _pub_k.startswith('_'):\n"
              "                globals()[_pub_k] = getattr(_mod, _pub_k)\n"
              "      except Exception:\n"
              "        pass\n"
              + close_snippet
              + reopen_snippet
              + f"result = {{'session_dir': r'{self._remote_session_dir}'}}\n"
          )
          lazy_no_sw_init = bool(
              protect_user
              or (
                  is_bridge_only
                  and worker_pid <= 0
                  and not self._last_saved_remote_cad_path
              )
          )
          init_payload: dict[str, Any] = {
              "python_code": init_code,
              "close_all_before": not protect_user and not lazy_no_sw_init,
              "preload_sw_helpers": True,
          }
          if lazy_no_sw_init:
            init_payload["allow_no_sw"] = True
            init_payload["bind_existing_if_open"] = bool(attached_pid > 0)
            init_payload["_raw_worker_exec"] = True
            if protect_user:
              init_payload["protect_user_session"] = True
              init_payload["no_kill_on_timeout"] = True
            if attached_pid > 0:
              init_payload["attached_sw_pid"] = attached_pid
          init_resp = self._http_post_json(
              port,
              "/exec",
              init_payload,
              timeout_s=30.0,
          )
          init_evicted = self._leased_port != port or getattr(
              fd, "closed", False
          )
          if isinstance(init_resp, dict) or init_evicted:
            init_resp_d = init_resp if isinstance(init_resp, dict) else {}
            init_status = str(init_resp_d.get("status") or "").strip().lower()
            init_err_code = (
                str(init_resp_d.get("error_code") or "").strip().lower()
            )
            init_failed_or_busy = (
                init_evicted
                or (bool(init_status) and init_status != "ok")
                or bool(init_resp_d.get("non_destructive_timeout"))
            )
            if init_failed_or_busy:
              self._leased_port = None
              self._leased_slot = None
              self._last_leased_slot = prev_slot
              self._remote_session_dir = prev_remote_dir
              self._failover_restore_needed = prev_failover
              self._remote_work_dir = prev_remote_work_dir
              self._sw_pid = prev_sw_pid
              self._sw_revision = prev_sw_revision
              self._lock_fd = None
              init_err = SwWorkerInitError(port=port, response=init_resp_d)
              is_modal_blocked = (
                  init_err_code == "sw_modal_dialog_blocked"
                  or bool(init_resp_d.get("stop_retrying_ask_user"))
                  or bool(init_resp_d.get("blocking_dialogs"))
              )
              is_sta_wedged = init_err_code == "com_sta_wedged" or bool(
                  init_resp_d.get("sta_wedged")
              )
              is_not_installed = (
                  init_status == "capability_unavailable"
                  or init_err_code == "solidworks_not_installed"
              )
              can_try_sibling = (
                  len(candidate_indices) > 1
                  and not protect_user
                  and not bool(init_resp_d.get("user_session_preserved"))
                  and not is_modal_blocked
                  and not is_not_installed
              )
              if is_sta_wedged:
                pass_wedged_states[port] = dict(init_resp_d)
                wedged_ports_seen[port] = pass_wedged_states[port]
              if is_sta_wedged and not can_try_sibling:
                if not getattr(fd, "closed", False):
                  _funlock(fd)
                  fd.close()
                raise init_err
              if can_try_sibling:
                self._quarantined_ports[port] = max(
                    self._quarantined_ports.get(port, 0.0),
                    time.monotonic() + 25.0,
                )
                last_init_error = init_err
              if not getattr(fd, "closed", False):
                _funlock(fd)
                fd.close()
              if can_try_sibling:
                continue
              raise init_err
          logging.info(
              "Leased SolidWorks worker_%d on 127.0.0.1:%d (PID=%d, dir=%s)",
              slot_idx,
              port,
              self._sw_pid,
              self._remote_session_dir,
          )
          return port

        if not getattr(fd, "closed", False):
          _funlock(fd)
          fd.close()
      if pass_completed:
        last_respawning_states = pass_respawning_states
      if (
          pass_completed
          and bool(candidate_indices)
          and len(pass_wedged_states) == len(candidate_indices)
      ):
        wedged_port, wedged_health = next(iter(pass_wedged_states.items()))
        wedged_op = str(wedged_health.get("wedged_op") or "exec")
        wedged_for_s = float(wedged_health.get("wedged_for_s") or 0.0)
        wedged_dialogs = [
            dict(d)
            for d in wedged_health.get("blocking_dialogs") or []
            if isinstance(d, Mapping)
        ]
        if wedged_dialogs:
          dlg_titles = (
              ", ".join(
                  repr(str(d.get("title") or "(untitled)"))
                  for d in wedged_dialogs[:3]
              )
              or "'(untitled)'"
          )
          raise SwWorkerInitError(
              port=wedged_port,
              response={
                  "status": "session_busy",
                  "ok": True,
                  "busy": True,
                  "busy_reason": "modal_dialog_open",
                  "error_code": "sw_modal_dialog_blocked",
                  "wait_for_user": True,
                  "retryable": False,
                  "recommended_poll_after_s": None,
                  "stop_retrying_ask_user": True,
                  "sta_wedged": True,
                  "wedged_op": wedged_op,
                  "wedged_for_s": wedged_for_s,
                  "sw_pid": int(wedged_health.get("sw_pid") or 0),
                  "non_destructive_timeout": True,
                  "user_session_preserved": True,
                  "preexisting_modal_blocked": True,
                  "blocking_dialogs": wedged_dialogs,
                  "remediation": (
                      "Stop issuing SOLIDWORKS COM retries; ask the engineer to"
                      f" dismiss the blocking modal dialog ({dlg_titles}) in"
                      " SOLIDWORKS before continuing."
                  ),
                  "error": (
                      "SolidWorks COM STA thread is still blocked on prior"
                      f" '{wedged_op}' operation ({wedged_for_s:.1f}s since"
                      " timeout) by blocking SOLIDWORKS modal dialog(s)"
                      f" ({dlg_titles}); reporting without clicking or killing"
                      " live SLDWORKS."
                  ),
              },
          )
        raise SwWorkerInitError(
            port=wedged_port,
            response={
                "status": "error",
                "error_code": "com_sta_wedged",
                "sta_wedged": True,
                "wedged_op": wedged_op,
                "wedged_for_s": wedged_for_s,
                "retry_after_s": 15,
                "do_not_poll_in_loop": True,
                "error": (
                    "SolidWorks COM STA thread is still blocked on prior"
                    f" '{wedged_op}' operation ({wedged_for_s:.1f}s since"
                    " timeout)."
                ),
                "remediation": (
                    "Do NOT tight-poll sw_session_info or other sw_* tools"
                    " while wedged. Ask the user to check the SOLIDWORKS window"
                    " for an open modal dialog, rebuild prompt, or busy cursor"
                    " and dismiss it (or wait >=15s for a heavy rebuild/FEA"
                    " call to finish); follow-up calls resume automatically"
                    " once the blocked COM call unwinds."
                ),
            },
        )
      all_ports_respawning = bool(candidate_indices) and len(
          pass_respawning_states
      ) == len(candidate_indices)
      if not any_reachable_or_locked and attempt >= 1:
        break
      now_after = time.monotonic()
      if (
          last_init_error is not None
          and bool(candidate_indices)
          and all(
              self._quarantined_ports.get(self.worker_ports[idx], 0.0)
              > now_after
              for idx in candidate_indices
          )
      ):
        raise last_init_error
      if all_ports_respawning and now_after >= respawning_deadline:
        raise SwWorkersRespawningError(
            ports=self.worker_ports,
            states=pass_respawning_states,
            elapsed_s=now_after - lease_started,
        )
      active_deadline = (
          respawning_deadline if all_ports_respawning else lease_deadline
      )
      remaining = active_deadline - now_after
      if remaining <= 0:
        break
      time.sleep(min(2.0, 0.5 * (attempt + 1), remaining))

    if last_respawning_states and len(last_respawning_states) == len(
        candidate_indices
    ):
      raise SwWorkersRespawningError(
          ports=self.worker_ports,
          states=last_respawning_states,
          elapsed_s=time.monotonic() - lease_started,
      )
    if last_init_error is not None:
      raise last_init_error
    raise RuntimeError(
        "Could not lease a healthy idle SolidWorks worker across ports "
        f"{self.worker_ports} within {eff_lease_timeout:.1f}s."
    )

  def close(self, skip_remote: bool = False) -> None:
    """Releases the SolidWorks worker lease and closes open documents (<3s bounded)."""
    if self._leased_port is not None and not skip_remote:
      # Fast health probe so releasing a busy/dead worker never stalls.
      worker_ready = False
      try:
        h_resp = self._http_get_json(
            self._leased_port, "/health", timeout_s=0.5
        )
        worker_ready = (
            isinstance(h_resp, dict)
            and h_resp.get("status") == "ok"
            and not bool(h_resp.get("busy", False))
        )
      except Exception:  # pylint: disable=broad-exception-caught
        worker_ready = False
      if worker_ready:
        protect_u = bool(
            getattr(self, "_protect_user_session", False)
            or int(getattr(self, "_attached_sw_pid", 0) or 0) > 0
        )
        try:
          self._http_post_json(
              self._leased_port,
              "/exec",
              {
                  "python_code": (
                      "try:\n  _ad_c = sw_app.ActiveDoc if sw_app is not None"
                      " else None\n  if _ad_c is not"
                      " None:\n    _dt_c_fn = getattr(_ad_c, 'GetType',"
                      " None)\n    _dt_c = int(_dt_c_fn() if callable(_dt_c_fn)"
                      " else (_dt_c_fn or 1))\n    _ad_c.Save3(5 if _dt_c == 2"
                      " else 1, 0, 0)\nexcept Exception:\n  pass\n"
                      + (
                          ""
                          if protect_u
                          else (
                              "try:\n  if sw_app is not None:\n   "
                              " sw_app.CloseAllDocuments(True)\nexcept"
                              " Exception:\n  pass\n"
                          )
                      )
                      + "result = {'closed': True}\n"
                  ),
                  "close_all_before": False,
                  "allow_no_sw": True,
                  "bind_existing_if_open": False,
                  "timeout_s": 2.0,
              },
              timeout_s=2.0,
          )
        except Exception:  # pylint: disable=broad-exception-caught
          pass
    if self._lock_fd is not None:
      _funlock(self._lock_fd)
      try:
        self._lock_fd.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    self._lock_fd = None
    self._leased_port = None
    self._leased_slot = None

  release = close

  def push_local_file(
      self, local_path: str, remote_path: str
  ) -> dict[str, Any]:
    """Uploads a local file onto the remote Windows worker (`remote_path`)."""
    port = self.ensure_leased()
    if not os.path.isfile(local_path):
      return {
          "status": "error",
          "local_path": local_path,
          "error": f"Local file does not exist: {local_path}",
      }
    with open(local_path, "rb") as rf:
      raw_bytes = rf.read()
    b64_str = base64.b64encode(raw_bytes).decode("ascii")
    resp = self._http_post_json(
        port,
        "/write_file",
        {"path": remote_path, "data_b64": b64_str},
        timeout_s=45.0,
    )
    if resp.get("status") != "ok":
      write_code = (
          "import base64, os\n_dst ="
          f" r'{remote_path}'\nos.makedirs(os.path.dirname(os.path.abspath(_dst)),"
          " exist_ok=True)\nwith open(_dst, 'wb') as _wf:\n "
          f" _wf.write(base64.b64decode({b64_str!r}))\nresult = {{'written':"
          " _dst}\n"
      )
      resp = self._http_post_json(
          port,
          "/exec",
          {
              "python_code": write_code,
              "close_all_before": False,
              "preload_sw_helpers": False,
          },
          timeout_s=45.0,
      )
    return {
        "status": resp.get("status", "error"),
        "local_path": local_path,
        "remote_path": remote_path,
        "size_bytes": len(raw_bytes),
        "error": resp.get("error", ""),
    }

  def pull_remote_file(
      self, remote_path: str, local_path: str
  ) -> dict[str, Any]:
    """Downloads a file from the Windows worker via `/read_file` into `local_path`.

    Args:
      remote_path: Absolute Windows path on the remote worker.
      local_path: Destination path on Cloudtop.

    Returns:
      Metadata dict with `status`, `local_path`, `size_bytes`, and `magic_hex`.
    """
    port = self.ensure_leased()
    resp = self._http_post_json(
        port, "/read_file", {"path": remote_path}, timeout_s=45.0
    )
    if resp.get("status") != "ok" or not resp.get("data_b64"):
      return {
          "status": "error",
          "remote_path": remote_path,
          "error": resp.get("error", "Failed to read remote file"),
      }
    raw_bytes = _safe_b64decode(
        resp["data_b64"], context=f"remote file {remote_path}"
    )
    pathlib.Path(local_path).parent.mkdir(parents=True, exist_ok=True)
    with open(local_path, "wb") as f:
      f.write(raw_bytes)
    return {
        "status": "ok",
        "remote_path": remote_path,
        "local_path": local_path,
        "size_bytes": len(raw_bytes),
        "magic_hex": raw_bytes[:14].hex(),
    }

  # ============================================================================
  # Tool 1: sw_session_info
  # ============================================================================

  def sw_session_info(self, query: str = "") -> dict[str, Any]:
    """Returns active SOLIDWORKS 2024/2025 worker session info, open documents, project assembly DAG, dynamic client capabilities, and preloaded helpers.

    Use this tool to inspect your leased `SLDWORKS.exe` worker slot, local
    workspace directory, remote Windows scratch directory, dynamic
    SOLIDWORKS release/TypeLib/add-in status, all currently open documents,
    multi-file project assembly dependency tree (`root_assemblies`,
    `sub_assemblies`, `referenced_parts`, `standalone_parts`), and preloaded
    helper functions. Pass an optional `query` keyword (e.g. `"fillet"`,
    `"extrude"`, `"mate"`, `"assembly"`, `"buckling"`, `"thermal"`,
    `"nonlinear"`, `"drawing"`, `"motion"`, `"dimxpert"`, `"api"`,
    `"capabilities"`) to retrieve exact Python call signatures, docstrings, or
    the canonical 22-book SOLIDWORKS API Help catalog.

    Args:
      query: Optional keyword filter to search all preloaded `sw_*` and runtime
        helper functions and return their signatures and docstrings.

    Returns:
      Dictionary containing worker metadata, dynamic client capabilities, active
      document status, `open_documents`, `project_assembly_tree`, and available
      `sw_full_toolkit` / `sw_com_helpers_runtime` primitives.
    """
    try:
      port = self.ensure_leased()
    except SwWorkerInitError as init_exc:
      init_out: dict[str, Any] = {
          "status": init_exc.response.get("status", "error"),
          "worker_slot": self._leased_slot,
          "worker_port": init_exc.port,
          "sw_pid": self._sw_pid,
          "sw_revision": self._sw_revision,
          "local_workspace_dir": self.local_workspace_dir,
          "remote_session_dir": self._remote_session_dir,
          "session_state": {},
          "error": init_exc.response.get("error") or str(init_exc),
      }
      return copy_worker_diag_fields(init_exc.response, init_out)
    flexnet_snippet = _build_bounded_flexnet_snippet(
        DEFAULT_FLEXNET_PROBE_TIMEOUT_S
    )
    probe_code = f"""
import inspect as _insp
import time as _si_time
_si_t0 = _si_time.monotonic()
{flexnet_snippet}
doc = sw_app.ActiveDoc if sw_app is not None else None
doc_info = None
if doc is not None:
  try:
    t_val = doc.GetTitle
    title = t_val() if callable(t_val) else str(t_val)
  except Exception:
    title = "unknown"
  try:
    p_val = doc.GetPathName
    path_str = p_val() if callable(p_val) else str(p_val or "")
  except Exception:
    path_str = ""
  try:
    dt_val = doc.GetType
    dtype = int(dt_val() if callable(dt_val) else dt_val)
  except Exception:
    dtype = 0
  comp_cnt = 0
  if dtype == 2:
    try:
      _gcc = getattr(doc, "GetComponentCount", None)
      if callable(_gcc):
        comp_cnt = int(_gcc(False) or 0)
      else:
        _cs = doc.GetComponents(False)
        comp_cnt = len(list(_cs or []))
    except Exception:
      comp_cnt = 0
  bbox_info = None
  if (
      dtype in (1, 2)
      and "sw_get_exact_bounding_box" in globals()
      and (_si_time.monotonic() - _si_t0) < 8.0
  ):
    try:
      if dtype == 2:
        try:
          bbox_info = sw_get_exact_bounding_box(doc, fast_assembly_box=True)
        except TypeError:
          _gb = getattr(doc, "GetBox", None)
          _gb_v = _gb(0) if callable(_gb) else None
          if isinstance(_gb_v, (list, tuple)) and len(_gb_v) >= 6:
            _bv = [round(float(_x or 0.0) * 1000.0, 3) for _x in _gb_v[:6]]
            bbox_info = {{
                "xmin_mm": _bv[0], "ymin_mm": _bv[1], "zmin_mm": _bv[2],
                "xmax_mm": _bv[3], "ymax_mm": _bv[4], "zmax_mm": _bv[5],
                "dx_mm": round(_bv[3] - _bv[0], 3),
                "dy_mm": round(_bv[4] - _bv[1], 3),
                "dz_mm": round(_bv[5] - _bv[2], 3),
            }}
          else:
            bbox_info = sw_get_exact_bounding_box(doc)
      else:
        bbox_info = sw_get_exact_bounding_box(doc)
    except Exception:
      bbox_info = None
  feat_tree = []
  if (_si_time.monotonic() - _si_t0) < 10.0:
    try:
      _skip_ft = {{
          "ProfileFeature", "OriginProfileFeature", "RefPlane", "RefAxis",
          "CoordSys", "MaterialFolder", "SensorFolder", "CommentsFolder",
          "FavoriteFolder", "HistoryFolder", "SelectionSetFolder",
          "DesignBinder", "DetailCabinet", "LiveSectionFolder", "SolidBodyFolder",
          "SurfaceBodyFolder", "AmbientLight", "DirectionLight", "MateGroup",
      }}
      _ft = doc.FirstFeature
      _ft = _ft() if callable(_ft) else _ft
      _guard_ft = 0
      while (
          _ft is not None
          and _guard_ft < 400
          and len(feat_tree) < 80
          and (_si_time.monotonic() - _si_t0) < 10.0
      ):
        _guard_ft += 1
        try:
          _ft_type = _ft.GetTypeName2
          _ft_type = str(_ft_type() if callable(_ft_type) else (_ft_type or ""))
          _ft_name = str(getattr(_ft, "Name", "") or "")
          if _ft_type and _ft_type not in _skip_ft:
            _sup_fn = getattr(_ft, "IsSuppressed", None)
            _sup = bool(_sup_fn() if callable(_sup_fn) else False)
            feat_tree.append({{"name": _ft_name, "type": _ft_type, "suppressed": _sup}})
        except Exception:
          pass
        _nft = _ft.GetNextFeature
        _ft = _nft() if callable(_nft) else _nft
    except Exception:
      pass
  params_info = None
  if (
      dtype in (1, 2)
      and "sw_get_parameters" in globals()
      and (_si_time.monotonic() - _si_t0) < 12.0
  ):
    try:
      params_info = sw_get_parameters(doc)
    except Exception:
      params_info = None
  doc_info = {{
      "title": title,
      "path": path_str,
      "doc_type_enum": dtype,
      "component_count": comp_cnt,
      "bounding_box_mm": bbox_info,
      "feature_tree": feat_tree,
      "parameters": params_info,
  }}
open_docs_info = (
    sw_list_open_documents(sw_app=sw_app)
    if (
        sw_app is not None
        and "sw_list_open_documents" in globals()
        and (_si_time.monotonic() - _si_t0) < 12.0
    )
    else None
)
proj_tree = None
if (
    sw_app is not None
    and "sw_inspect_project_assembly_tree" in globals()
    and (_si_time.monotonic() - _si_t0) < 8.0
):
  try:
    _sess_dir = r"{self._remote_session_dir}"
    _doc_dir = (
        os.path.dirname(doc_info["path"])
        if (doc_info and doc_info.get("path"))
        else ""
    )
    _scan_dir = _doc_dir if (_doc_dir and os.path.isdir(_doc_dir)) else _sess_dir
    if os.path.isdir(_scan_dir):
      _dir_entries = os.listdir(_scan_dir)
      if len(_dir_entries) <= 80:
        _is_sess_dir = (
            bool(_sess_dir)
            and os.path.normcase(os.path.abspath(_scan_dir))
            == os.path.normcase(os.path.abspath(_sess_dir))
        )
        _pt = sw_inspect_project_assembly_tree(
            _scan_dir, recursive=_is_sess_dir, sw_app=sw_app
        )
        if isinstance(_pt, dict) and int(_pt.get("total_cad_files") or 0) > 0:
          proj_tree = _pt
  except Exception:
    proj_tree = None
toolkit_fns = sorted([k for k in globals() if k.startswith("sw_") and callable(globals()[k])])
helper_names = (
    "new_part_doc", "new_asm_doc", "new_drw_doc", "save_doc",
    "select_plane", "create_offset_plane",
    "extrude_band_on_plane", "cut_band_on_plane", "cut_through_both",
    "draw_filleted_rectangle", "draw_stadium_slot",
    "inspect_and_calibrate_world_frame", "world_xyz_to_active_sketch_uv",
    "world_xyz_to_active_sketch_uvw",
    "TransactionalFeatureManagerProxy", "CADCheckpointGuard",
    "query_brep_entities", "iter_body_faces_mm", "iter_body_edges_mm",
    "apply_fillet_edges", "apply_chamfer_edges", "snapshot_brep_state",
    "assign_part_material", "read_assigned_material", "read_mass_properties", "sw_get_section_properties",
    "sw_get_parameters", "sw_set_parameters", "run_parametric_design_study_optimization",
    "compute_characteristic_mesh_ladder", "audit_mesh_convergence_and_singularities",
    "run_native_cosmos_static_or_cte", "run_native_cosmos_buckling",
    "run_native_cosmos_modal_frequency",
    "run_native_cosmos_nonlinear",
    "run_fluid_cfd_and_hydraulic_network", "run_topology_and_strain_energy_map",
    "place_and_mate_component", "mate_coaxial_or_coplanar_faces",
    "audit_assembly_kinematics_and_clashes", "run_brep_dfm_and_tolanalyst_com_audit",
    "run_inprocess_preflight_audit", "export_and_package_live_outputs",
    "sw_get_client_capabilities", "sw_create_drawing_views_and_bom",
    "sw_cast_rays", "sw_run_motion_study",
    "sw_dimxpert_auto_dimension_and_audit", "sw_run_sustainability_audit",
    "sw_run_cosmos_thermal_native", "sw_run_cosmos_nonlinear_native",
    "sw_run_cosmos_topology_native", "sw_run_flow_simulation_cfd",
    "sw_list_open_documents", "sw_activate_doc", "sw_close_doc",
    "sw_inspect_project_assembly_tree", "sw_create_exploded_view", "sw_pack_and_go_assembly",
)
helper_fns = (
    [k for k in helper_names if k in globals()]
    if sw_app is not None
    else list(helper_names)
)
q_str = {query!r}.strip().lower()
matched_docs = {{}}
if q_str:
  for fn_name in sorted(set(toolkit_fns + helper_fns)):
    obj = globals().get(fn_name)
    if obj is None:
      continue
    doc_txt = str(getattr(obj, "__doc__", "") or "").strip()
    if q_str in fn_name.lower() or q_str in doc_txt.lower():
      try:
        sig_str = f"{{fn_name}}{{_insp.signature(obj)}}"
      except Exception:
        sig_str = f"{{fn_name}}(...)"
      first_line = doc_txt.splitlines()[0] if doc_txt else ""
      matched_docs[fn_name] = {{"signature": sig_str, "summary": first_line[:180]}}
      if len(matched_docs) >= 18:
        break
client_caps = None
if "sw_get_client_capabilities" in globals():
  try:
    _caps_sw_app = sw_app if (_si_time.monotonic() - _si_t0) < 12.0 else None
    client_caps = _call_client_caps_bounded(
        sw_app=_caps_sw_app,
        probe_flexnet=bool(q_str in ("license", "flexnet", "capabilities", "entitlement")),
        auto_load_simulation=False,
        include_api_docs_catalog=bool(q_str in ("api", "docs", "books", "catalog", "capabilities")),
    )
  except Exception as _cap_e:
    client_caps = {{"warning": str(_cap_e)}}
result = {{
    "sw_process_running": bool(sw_app is not None),
    "active_doc": doc_info,
    "open_documents": open_docs_info,
    "project_assembly_tree": proj_tree,
    "preloaded_sw_toolkit_count": len(toolkit_fns),
    "preloaded_runtime_helpers": helper_fns,
    "query_matches": matched_docs,
    "client_capabilities": client_caps,
}}
"""
    exec_resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": probe_code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "capture_viewport_png": True,
            "allow_no_sw": True,
            "bind_existing_if_open": True,
            "no_kill_on_timeout": True,
            "timeout_s": DEFAULT_SESSION_INFO_TIMEOUT_S,
        },
        timeout_s=DEFAULT_SESSION_INFO_TIMEOUT_S + 7.0,
    )
    s_state = exec_resp.get("result") or {}
    if isinstance(s_state, dict):
      inst_info = (s_state.get("client_capabilities") or {}).get(
          "installation"
      ) or {}
      if isinstance(inst_info, dict) and inst_info.get("revision"):
        self._sw_revision = str(inst_info["revision"])
    local_png_path = ""
    b64_png = exec_resp.get("viewport_png_b64")
    has_active = bool(isinstance(s_state, dict) and s_state.get("active_doc"))
    if b64_png and has_active:
      try:
        png_bytes = _ensure_png_bytes(
            _safe_b64decode(b64_png, context="session_info viewport")
        )
        if len(png_bytes) >= 1024:
          renders_dir = os.path.join(self.local_workspace_dir, "renders")
          os.makedirs(renders_dir, exist_ok=True)
          local_png_path = os.path.join(
              renders_dir, "session_info_viewport.png"
          )
          with open(local_png_path, "wb") as pf:
            pf.write(png_bytes)
          self._last_viewport_png = local_png_path
      except Exception:  # pylint: disable=broad-exception-caught
        local_png_path = ""
    out_info: dict[str, Any] = {
        "status": exec_resp.get("status", "ok"),
        "worker_slot": self._leased_slot,
        "worker_port": port,
        "sw_pid": self._sw_pid,
        "sw_revision": self._sw_revision,
        "local_workspace_dir": self.local_workspace_dir,
        "remote_session_dir": self._remote_session_dir,
        "session_state": s_state,
    }
    if local_png_path:
      out_info["viewport_png"] = local_png_path
    if exec_resp.get("non_destructive_timeout"):
      out_info["non_destructive_timeout"] = True
      out_info["user_session_preserved"] = True
    if exec_resp.get("error"):
      out_info["error"] = exec_resp["error"]
    return copy_worker_diag_fields(exec_resp, out_info)

  # ============================================================================
  # Tool 2: sw_new_or_open_document
  # ============================================================================

  def sw_new_or_open_document(
      self,
      doc_type: str = "part",
      file_path: str = "",
      close_existing: bool = True,
      activate_doc: str = "",
      timeout_s: float | None = None,
      job_id: str = "",
  ) -> dict[str, Any]:
    """Creates a new MMGS Part/Assembly/Drawing, opens a file or multi-file project directory, or switches active tabs.

    Supports:
    - Non-destructive tab switching (`activate_doc="ArmSubAsm.SLDASM"`):
    switches
      `sw_app.ActiveDoc` via `ISldWorks.ActivateDoc3` without closing sibling
      open project files.
    - Opening a single file or a multi-file project directory (`file_path` on
      Windows OR a local Linux file/folder, automatically staging sibling/nested
      `.SLDPRT` and `.SLDASM` references into `remote_session_dir`). When
      pointed
      at a directory, uses `ISldWorks.GetDocumentDependencies2`
      (`sw_inspect_project_assembly_tree`) to auto-select the top-level
      `root_assembly` (or returns `status="needs_selection"` with
      `candidate_root_assemblies` when multiple root `.SLDASM`s exist).

    Args:
      doc_type: `"part"` (`.SLDPRT`), `"assembly"` (`.SLDASM`), or `"drawing"`
        (`.SLDDRW`).
      file_path: Optional remote Windows or local Linux file/folder path to
        open. Leave empty (with `activate_doc=""`) to create a new blank
        document.
      close_existing: Whether to close any currently open documents first
        (ignored when `activate_doc` is set).
      activate_doc: Optional title, filename, stem, or path of an already-open
        (or sibling project) document to activate via `ActivateDoc3` without
        closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` defaults to
        `600.0`s COM watchdog).
      job_id: Optional job ID returned by an `in_progress` open response to poll
        and collect a long-running assembly/STEP open without interrupting it.

    Returns:
      Dictionary with `status`, `doc_type`, `title`, `units`, `world_frame`,
      `open_documents`, and `project_assembly_tree`.
    """
    active_open_jobs = getattr(self, "_active_sw_open_jobs", None)
    if not isinstance(active_open_jobs, dict):
      active_open_jobs = {}
      self._active_sw_open_jobs = active_open_jobs
    clean_job_id = str(job_id or "").strip()
    if clean_job_id:
      job_ctx = active_open_jobs.get(clean_job_id) or {}
      job_port = int(job_ctx.get("port") or 0) or self.ensure_leased()
      poll_wait_s = 10.0
      job_status_payload: dict[str, Any] = {
          "job_id": clean_job_id,
          "poll_wait_s": poll_wait_s,
      }
      if timeout_s is not None:
        try:
          t_val = float(timeout_s)
          if math.isfinite(t_val) and t_val > 0.0:
            job_status_payload["poll_wait_s"] = min(15.0, t_val)
            job_status_payload["extend_timeout_s"] = min(
                float(MAX_COM_EXEC_TIMEOUT_S), t_val
            )
        except (TypeError, ValueError):
          pass
      resp = self._http_post_json(
          job_port,
          "/job_status",
          job_status_payload,
          timeout_s=30.0,
      )
      if resp.get("status") == "in_progress":
        return resp
      if not _is_transient_job_poll_error(resp):
        active_open_jobs.pop(clean_job_id, None)
      res_d = resp.get("result")
      if isinstance(res_d, dict) and res_d.get("path"):
        self._record_saved_remote_cad_path(str(res_d["path"]))
      if isinstance(res_d, dict) and res_d.get("status") == "needs_selection":
        poll_status = "needs_selection"
      else:
        poll_status = resp.get("status", "error")
      return copy_worker_diag_fields(
          resp,
          {
              "status": poll_status,
              "wall_time_s": _safe_float(resp.get("wall_time_s"), 0.0),
              "result": res_d,
              "stdout": resp.get("stdout", ""),
              "stderr": resp.get("stderr", ""),
              "error": resp.get("error", ""),
          },
      )

    port = self.ensure_leased()
    act_clean = str(activate_doc or "").strip()
    fpath_in = str(file_path or "").strip()
    doc_type = str(doc_type or "part")

    if act_clean:
      code_act = f"""
OUT_DIR = r"{self._remote_session_dir}"
act_res = sw_activate_doc({act_clean!r}, open_if_needed=True, sw_app=sw_app)
doc = sw_app.ActiveDoc
if doc is None or not act_res.get("activated"):
  raise RuntimeError(f"Could not activate document {{ {act_clean!r} }}: {{act_res}}")
dt_fn = getattr(doc, "GetType", None)
dtype_num = int(dt_fn() if callable(dt_fn) else (dt_fn or 1))
resolved_dtype = "assembly" if dtype_num == 2 else ("drawing" if dtype_num == 3 else "part")
wf = None
if dtype_num in (1, 2) and "inspect_and_calibrate_world_frame" in globals():
  try:
    wf = inspect_and_calibrate_world_frame(doc)
  except Exception as _wf_err:
    wf = {{"warning": str(_wf_err)}}
p_val = getattr(doc, "GetPathName", None)
cur_path = str(p_val() if callable(p_val) else (p_val or ""))
proj_tree = None
if "sw_inspect_project_assembly_tree" in globals():
  _sdir = os.path.dirname(cur_path) if (cur_path and os.path.isdir(os.path.dirname(cur_path))) else OUT_DIR
  if os.path.isdir(_sdir):
    try:
      _sdir_entries = os.listdir(_sdir)
      if len(_sdir_entries) <= 80:
        _is_sess_dir = (
            bool(OUT_DIR)
            and os.path.normcase(os.path.abspath(_sdir))
            == os.path.normcase(os.path.abspath(OUT_DIR))
        )
        proj_tree = sw_inspect_project_assembly_tree(
            _sdir, recursive=_is_sess_dir, sw_app=sw_app
        )
    except Exception:
      proj_tree = None
result = {{
    "status": "ok",
    "activated": True,
    "doc_type": resolved_dtype,
    "title": act_res.get("active_title", ""),
    "path": cur_path,
    "units": "MMGS (millimeter, gram, second)",
    "remote_session_dir": OUT_DIR,
    "world_frame": wf,
    "open_documents": sw_list_open_documents(sw_app=sw_app),
    "project_assembly_tree": proj_tree,
}}
"""
      resp_act = self._http_post_json(
          port,
          "/exec",
          {
              "python_code": code_act,
              "close_all_before": False,
              "preload_sw_helpers": True,
          },
          timeout_s=_normalize_optional_timeout(timeout_s),
      )
      res_act = resp_act.get("result")
      if isinstance(res_act, dict) and res_act.get("path"):
        self._record_saved_remote_cad_path(str(res_act["path"]))
      return copy_worker_diag_fields(
          resp_act,
          {
              "status": resp_act.get("status", "error"),
              "result": res_act,
              "stdout": resp_act.get("stdout", ""),
              "stderr": resp_act.get("stderr", ""),
              "error": resp_act.get("error", ""),
          },
      )

    # If `file_path` is a local Linux file or directory, upload it (+ sibling CAD references) into remote_session_dir
    remote_target_req = fpath_in
    uploaded_local_files: list[str] = []
    if os.name != "nt" and fpath_in and os.path.exists(fpath_in):
      cad_exts = (
          ".sldprt",
          ".sldasm",
          ".slddrw",
          ".cwr",
          ".step",
          ".stp",
          ".iges",
          ".igs",
          ".x_t",
          ".x_b",
      )
      if os.path.isdir(fpath_in):
        src_root = os.path.abspath(fpath_in)
        for r_dir, d_names, f_names in os.walk(src_root):
          d_names[:] = [
              d for d in d_names if not d.startswith(".") and d != "__pycache__"
          ]
          for fn in f_names:
            if not fn.startswith("~$") and fn.lower().endswith(cad_exts):
              lp = os.path.join(r_dir, fn)
              rel = os.path.relpath(lp, src_root).replace("/", "\\")
              rp = f"{self._remote_session_dir}\\{rel}"
              self.push_local_file(lp, rp)
              uploaded_local_files.append(rp)
        remote_target_req = self._remote_session_dir
      elif os.path.isfile(fpath_in):
        lp_abs = os.path.abspath(fpath_in)
        src_root = os.path.dirname(lp_abs)
        if lp_abs.lower().endswith((".sldasm", ".slddrw")):
          for r_dir, d_names, f_names in os.walk(src_root):
            d_names[:] = [
                d
                for d in d_names
                if not d.startswith(".") and d != "__pycache__"
            ]
            for fn in f_names:
              if not fn.startswith("~$") and fn.lower().endswith(cad_exts):
                lp = os.path.join(r_dir, fn)
                rel = os.path.relpath(lp, src_root).replace("/", "\\")
                rp = f"{self._remote_session_dir}\\{rel}"
                self.push_local_file(lp, rp)
                uploaded_local_files.append(rp)
          remote_target_req = (
              f"{self._remote_session_dir}\\{os.path.basename(lp_abs)}"
          )
        else:
          rp = f"{self._remote_session_dir}\\{os.path.basename(lp_abs)}"
          self.push_local_file(lp_abs, rp)
          uploaded_local_files.append(rp)
          remote_target_req = rp

    if close_existing or not remote_target_req:
      self._reset_document_cae_state()
    dtype_clean = doc_type.strip().lower()
    code = f"""
OUT_DIR = r"{self._remote_session_dir}"
SESSION_DIR = OUT_DIR
os.makedirs(OUT_DIR, exist_ok=True)
doc_type_req = {dtype_clean!r}
fpath_req = {remote_target_req!r}
proj_tree = None
if fpath_req and os.path.isdir(fpath_req):
  proj_tree = sw_inspect_project_assembly_tree(fpath_req, sw_app=sw_app)
  rec_entry = proj_tree.get("recommended_entry_file")
  root_asms = proj_tree.get("root_assemblies") or []
  if not rec_entry and len(root_asms) > 1:
    result = {{
        "status": "needs_selection",
        "message": (
            f"Directory contains {{len(root_asms)}} top-level root assemblies; "
            "pass file_path pointing to the desired assembly."
        ),
        "candidate_root_assemblies": root_asms,
        "project_assembly_tree": proj_tree,
        "open_documents": sw_list_open_documents(sw_app=sw_app),
    }}
  elif rec_entry:
    fpath_req = str(rec_entry)
  else:
    all_cads = (proj_tree.get("standalone_parts") or []) + (proj_tree.get("referenced_parts") or []) + (proj_tree.get("drawings") or [])
    if len(all_cads) == 1:
      fpath_req = str(all_cads[0])
    else:
      result = {{
          "status": "needs_selection",
          "message": "Multiple standalone CAD files found with no unique root assembly; specify file_path.",
          "project_assembly_tree": proj_tree,
          "open_documents": sw_list_open_documents(sw_app=sw_app),
      }}

if "result" not in locals():
  if {bool(close_existing)!r}:
    try:
      sw_app.CloseAllDocuments(True)
    except Exception:
      pass
  if {bool(close_existing)!r} or not fpath_req:
    try:
      if "_LAST_CAE_STUDIES" in globals() and isinstance(_LAST_CAE_STUDIES, list):
        _LAST_CAE_STUDIES.clear()
    except Exception:
      pass
  if fpath_req:
    open_res = sw_open_doc(fpath_req, sw_app=sw_app, silent=True)
    doc = sw_app.ActiveDoc
  elif doc_type_req in ("asm", "assembly", "sldasm"):
    doc = new_asm_doc()
  elif doc_type_req in ("drw", "drawing", "slddrw"):
    doc = new_drw_doc() if "new_drw_doc" in globals() else sw_new_drawing(sw_app=sw_app)
  else:
    doc = new_part_doc()
  if doc is None:
    raise RuntimeError("Failed to create or open SolidWorks document.")
  dt_fn = getattr(doc, "GetType", None)
  dtype_num = int(dt_fn() if callable(dt_fn) else (dt_fn or 1))
  resolved_dtype = (
      "assembly" if dtype_num == 2
      else ("drawing" if dtype_num == 3 else "part")
  )
  try:
    if dtype_num != 3 and "set_z_up_standard_views" in globals():
      set_z_up_standard_views(doc, show_isometric=True)
    if dtype_num != 3 and "blank_all_sketches" in globals():
      blank_all_sketches(doc)
  except Exception:
    pass
  t_val = doc.GetTitle
  title = t_val() if callable(t_val) else str(t_val)
  p_val = getattr(doc, "GetPathName", None)
  opened_path = str(p_val() if callable(p_val) else (p_val or ""))
  wf = None
  if dtype_num in (1, 2) and "inspect_and_calibrate_world_frame" in globals():
    try:
      wf = inspect_and_calibrate_world_frame(doc)
    except Exception as _wf_err:
      wf = {{"warning": str(_wf_err)}}
  result = {{
      "status": "ok",
      "doc_type": resolved_dtype,
      "title": title,
      "path": opened_path,
      "units": "MMGS (millimeter, gram, second)",
      "remote_session_dir": r"{self._remote_session_dir}",
      "uploaded_local_files_count": {len(uploaded_local_files)},
      "world_frame": wf,
      "open_documents": sw_list_open_documents(sw_app=sw_app) if "sw_list_open_documents" in globals() else None,
      "project_assembly_tree": proj_tree,
  }}
"""
    eff_open_timeout_s = _normalize_optional_timeout(
        timeout_s, minimum_s=MIN_COM_EXEC_TIMEOUT_S
    )
    open_payload: dict[str, Any] = {
        "python_code": code,
        "close_all_before": False,
        "preload_sw_helpers": True,
    }
    heavy_open_exts = (
        ".sldasm",
        ".step",
        ".stp",
        ".iges",
        ".igs",
        ".x_t",
        ".x_b",
    )
    is_heavy_open = bool(remote_target_req) and (
        remote_target_req.lower().endswith(heavy_open_exts)
        or (not os.path.splitext(remote_target_req)[1])
    )
    if is_heavy_open:
      eff_open_inner_s = (
          max(MIN_COM_EXEC_TIMEOUT_S, eff_open_timeout_s - 10.0)
          if eff_open_timeout_s is not None
          else None
      )
      open_sync_wait = self._resolve_sw_sync_wait_s(eff_open_inner_s)
      if open_sync_wait is not None:
        open_payload["sync_wait_s"] = open_sync_wait
        open_payload["poll_tool"] = "sw_new_or_open_document"
    resp = self._http_post_json(
        port,
        "/exec",
        open_payload,
        timeout_s=timeout_s,
    )
    if resp.get("status") == "in_progress" and resp.get("job_id"):
      active_open_jobs[str(resp["job_id"])] = {"port": port}
      return resp
    res_d = resp.get("result")
    if isinstance(res_d, dict) and res_d.get("path"):
      self._record_saved_remote_cad_path(str(res_d["path"]))
    return copy_worker_diag_fields(
        resp,
        {
            "status": (
                "needs_selection"
                if isinstance(res_d, dict)
                and res_d.get("status") == "needs_selection"
                else resp.get("status", "error")
            ),
            "wall_time_s": _safe_float(resp.get("wall_time_s"), 0.0),
            "result": res_d,
            "stdout": resp.get("stdout", ""),
            "stderr": resp.get("stderr", ""),
            "error": resp.get("error", ""),
        },
    )

  # ============================================================================
  # Tool 3: sw_execute_cad_python
  # ============================================================================

  def _resolve_sw_sync_wait_s(
      self, eff_timeout_s: float | None
  ) -> float | None:
    """Resolves bounded sync wait before SolidWorks `/exec` auto-async handoff."""
    raw = os.environ.get("GEMCAD_SW_SYNC_WAIT_S", "").strip()
    if raw:
      try:
        sync_s = float(raw)
      except ValueError:
        sync_s = 45.0
    else:
      sync_s = 45.0
    if sync_s <= 0.0:
      return None
    eff_limit = (
        float(eff_timeout_s)
        if eff_timeout_s is not None
        else float(DEFAULT_COM_EXEC_TIMEOUT_S)
    )
    if sync_s >= eff_limit:
      if eff_limit <= 5.0:
        return None
      if eff_limit > 20.0:
        scaled = max(15.0, eff_limit - 10.0)
      elif eff_limit > 10.0:
        scaled = max(5.0, eff_limit - 10.0)
      else:
        scaled = eff_limit * 0.5
      return min(sync_s, scaled) if scaled < eff_limit else None
    return sync_s

  def sw_execute_cad_python(
      self,
      python_code: str = "",
      close_all_before: bool = False,
      preload_helpers: bool = True,
      capture_viewport_png: bool = False,
      timeout_s: int | float | None = None,
      job_id: str = "",
  ) -> dict[str, Any]:
    """Executes Python COM code statefully inside the live `SLDWORKS.exe` worker.

    Pre-binds `sw_app` (`ISldWorks`), `doc` (`ActiveDoc`), `SESSION_DIR`,
    `sw_batch_rebuild_guard`, `sw_full_toolkit` (`sw_*`), and runtime COM
    helpers (see `gemcad-solidworks` skill). Assign `result = {...}` to return
    structured JSON.

    Args:
      python_code: Python source code to execute on the STA COM thread (pass
        empty string when polling an in-flight `job_id`).
      close_all_before: Keep `ActiveDoc` when False (default); set True only for
        a clean build from scratch.
      preload_helpers: Preload `sw_com_helpers_runtime.py`.
      capture_viewport_png: Capture active viewport PNG after execution.
      timeout_s: Execution timeout in seconds.
      job_id: Optional job ID returned by an `in_progress` response to poll and
        collect a long-running SolidWorks COM execution without interrupting it.

    Returns:
      Dict with `stdout`, `stderr`, `result`, `error`, `active_doc_audit`, and
      optional `local_viewport_png_path` (or non-error `status="in_progress"`
      with `job_id` when execution exceeds the sync wait window).
    """
    active_jobs = getattr(self, "_active_sw_jobs", None)
    if not isinstance(active_jobs, dict):
      active_jobs = {}
      self._active_sw_jobs = active_jobs
    clean_job_id = str(job_id or "").strip()
    if clean_job_id:
      job_ctx = active_jobs.get(clean_job_id) or {}
      job_port = int(job_ctx.get("port") or 0) or self.ensure_leased()
      step_tag = str(
          job_ctx.get("step_tag")
          or f"step_{int(getattr(self, '_step_counter', 0) or 0):02d}"
      )
      python_code = str(job_ctx.get("python_code") or "")
      poll_wait_s = 10.0
      job_status_payload: dict[str, Any] = {
          "job_id": clean_job_id,
          "poll_wait_s": poll_wait_s,
      }
      if timeout_s is not None:
        try:
          t_val = float(timeout_s)
          if math.isfinite(t_val) and t_val > 0.0:
            poll_wait_s = min(15.0, t_val)
            job_status_payload["poll_wait_s"] = poll_wait_s
            job_status_payload["extend_timeout_s"] = min(
                float(MAX_COM_EXEC_TIMEOUT_S), t_val
            )
        except (TypeError, ValueError):
          pass
      resp = self._http_post_json(
          job_port,
          "/job_status",
          job_status_payload,
          timeout_s=30.0,
      )
      if resp.get("status") == "in_progress":
        return resp
      if not _is_transient_job_poll_error(resp):
        active_jobs.pop(clean_job_id, None)
      return self._finalize_sw_execute_cad_python_resp(
          resp, python_code=python_code, step_tag=step_tag
      )

    preflight_err = preflight_sw_python(python_code)
    if preflight_err is not None:
      return preflight_err
    port = self.ensure_leased()
    if close_all_before:
      self._reset_document_cae_state()
    self._step_counter += 1
    step_tag = f"step_{self._step_counter:02d}"
    has_host_cae_cache = bool(
        self._cosmos_studies_history
        or self._last_cosmos_telemetry
        or self._cae_contour_png_history
    )

    wrapped_code = f"""
import contextlib as _ctx_sw
import math as _math_sw
import os
import time as _time_sw
SESSION_DIR = r"{self._remote_session_dir}"
OUT_DIR = SESSION_DIR
session_part_path = SESSION_DIR + r"\\submission.SLDPRT"
STRICT_REAL_SOLVE = True
STAGE3_STRICT_REAL_SOLVE = True
os.makedirs(SESSION_DIR, exist_ok=True)
def _sf(_v, _d=0.0):
  if _v is None or isinstance(_v, bool):
    return _d
  try:
    _f = float(_v)
    return _f if _math_sw.isfinite(_f) else _d
  except (TypeError, ValueError, OverflowError):
    return _d
if "sw_batch_rebuild_guard" not in globals():
  @_ctx_sw.contextmanager
  def sw_batch_rebuild_guard(sw_app=None, doc=None, *, rebuild_on_exit=True, preserve_user_session=None):
    if doc is None and sw_app is not None and (hasattr(sw_app, "FeatureManager") or hasattr(sw_app, "ActiveView")) and not hasattr(sw_app, "ActiveDoc"):
      _td, _ap = sw_app, None
    else:
      _ap, _td = sw_app, doc
    if _td is None and _ap is not None:
      try:
        _ad_g = getattr(_ap, "ActiveDoc", None)
        _td = _ad_g() if callable(_ad_g) else _ad_g
      except Exception:
        _td = None
    _eff_pres = bool(preserve_user_session) if preserve_user_session is not None else bool(globals().get("_GEMCAD_PROTECT_CLOSE", False))
    if _eff_pres or _td is None:
      yield _td
      return
    _mv, _fm, _pg, _pft, _pftw = None, None, True, True, True
    try:
      _av_g = getattr(_td, "ActiveView", None)
      _mv = _av_g() if callable(_av_g) else _av_g
      if _mv is not None:
        _rg = getattr(_mv, "EnableGraphicsUpdate", True)
        _rg = _rg() if callable(_rg) else _rg
        _pg = True if _rg is None else bool(_rg)
        _mv.EnableGraphicsUpdate = False
    except Exception:
      pass
    try:
      _fm_g = getattr(_td, "FeatureManager", None)
      _fm = _fm_g() if callable(_fm_g) else _fm_g
      if _fm is not None:
        _rft = getattr(_fm, "EnableFeatureTree", True)
        _rft = _rft() if callable(_rft) else _rft
        _pft = True if _rft is None else bool(_rft)
        _fm.EnableFeatureTree = False
        try:
          _rftw = getattr(_fm, "EnableFeatureTreeWindow", True)
          _rftw = _rftw() if callable(_rftw) else _rftw
          _pftw = True if _rftw is None else bool(_rftw)
          _fm.EnableFeatureTreeWindow = False
        except Exception:
          pass
    except Exception:
      pass
    _ok_ex = False
    try:
      yield _td
      _ok_ex = True
    finally:
      if _fm is not None:
        try:
          _fm.EnableFeatureTree = _pft
        except Exception:
          pass
        try:
          _fm.EnableFeatureTreeWindow = _pftw
        except Exception:
          pass
      if _mv is not None:
        try:
          _mv.EnableGraphicsUpdate = _pg
        except Exception:
          pass
      if rebuild_on_exit and _ok_ex and _td is not None:
        try:
          _td.ForceRebuild3(False)
        except Exception:
          pass
        try:
          _td.GraphicsRedraw2()
        except Exception:
          pass
_doc_created_fresh = {bool(close_all_before)!r}
if _doc_created_fresh and "_LAST_CAE_STUDIES" in globals() and isinstance(_LAST_CAE_STUDIES, list):
  _LAST_CAE_STUDIES.clear()
_orig_new_part_doc = globals().get("new_part_doc")
_orig_new_asm_doc = globals().get("new_asm_doc")
def _get_doc_cam_sig(_d):
  if _d is None:
    return None
  try:
    _av = _d.ActiveView
    _av = _av() if callable(_av) else _av
    if _av is None:
      return None
    _or_obj = getattr(_av, "Orientation3", None)
    _or_obj = _or_obj() if callable(_or_obj) else _or_obj
    _or_arr = getattr(_or_obj, "ArrayData", None) if _or_obj is not None else None
    _or_arr = _or_arr() if callable(_or_arr) else _or_arr
    _tr_obj = getattr(_av, "Translation3", None)
    _tr_obj = _tr_obj() if callable(_tr_obj) else _tr_obj
    _tr_arr = getattr(_tr_obj, "ArrayData", None) if _tr_obj is not None else None
    _tr_arr = _tr_arr() if callable(_tr_arr) else _tr_arr
    _sc = getattr(_av, "Scale2", 0.0)
    _sc = _sf(_sc() if callable(_sc) else _sc, 0.0)
    return (
        tuple(round(_sf(x, 0.0), 4) for x in (_or_arr or ())),
        round(_sc, 4),
        tuple(round(_sf(x, 0.0), 5) for x in (_tr_arr or ())),
    )
  except Exception:
    return None
def _count_doc_features(_d):
  if _d is None:
    return 0
  _n = 0
  try:
    _f = _d.FirstFeature
    _f = _f() if callable(_f) else _f
    while _f is not None and _n < 600:
      _n += 1
      _nf = _f.GetNextFeature
      _f = _nf() if callable(_nf) else _nf
  except Exception:
    pass
  return _n
_new_doc_init_cam_sig = None
_new_doc_init_feat_cnt = 0
def _tracked_new_part_doc(*a, **kw):
  global _doc_created_fresh, _new_doc_init_cam_sig, _new_doc_init_feat_cnt
  _doc_created_fresh = True
  if "_LAST_CAE_STUDIES" in globals() and isinstance(_LAST_CAE_STUDIES, list):
    _LAST_CAE_STUDIES.clear()
  _nd = _orig_new_part_doc(*a, **kw)
  _new_doc_init_cam_sig = _get_doc_cam_sig(_nd)
  _new_doc_init_feat_cnt = _count_doc_features(_nd)
  return _nd
def _tracked_new_asm_doc(*a, **kw):
  global _doc_created_fresh, _new_doc_init_cam_sig, _new_doc_init_feat_cnt
  _doc_created_fresh = True
  if "_LAST_CAE_STUDIES" in globals() and isinstance(_LAST_CAE_STUDIES, list):
    _LAST_CAE_STUDIES.clear()
  _nd = _orig_new_asm_doc(*a, **kw)
  _new_doc_init_cam_sig = _get_doc_cam_sig(_nd)
  _new_doc_init_feat_cnt = _count_doc_features(_nd)
  return _nd
if callable(_orig_new_part_doc):
  new_part_doc = _tracked_new_part_doc
if callable(_orig_new_asm_doc):
  new_asm_doc = _tracked_new_asm_doc
create_part_mmgs = lambda *a, **kw: new_part_doc()
create_asm_mmgs = lambda *a, **kw: new_asm_doc()
save_sldprt = lambda doc_obj, path_str: save_doc(doc_obj, path_str)
export_stl = lambda doc_obj, path_str: sw_export_stl(path_str, doc=doc_obj, sw_app=sw_app)
{_SW_BORE_OBSTRUCTION_HELPER_CODE}
_exec_start_ts = time.time() if "time" in globals() else __import__("time").time()
def _archive_stale_cwr_and_flow_in_session_dir(_only_older_than=None):
  try:
    import shutil as _sh_arch
    _arch_d = os.path.join(SESSION_DIR, "_archive_prior_cycles")
    for _fn_a in list(os.listdir(SESSION_DIR)):
      if _fn_a.startswith("_archive"):
        continue
      _fp_a = os.path.join(SESSION_DIR, _fn_a)
      if _only_older_than is not None:
        try:
          if os.path.getmtime(_fp_a) >= (_only_older_than - 0.5):
            continue
        except Exception:
          pass
      if os.path.isfile(_fp_a) and _fn_a.upper().endswith(".CWR"):
        os.makedirs(_arch_d, exist_ok=True)
        _sh_arch.move(_fp_a, os.path.join(_arch_d, f"{{int(_exec_start_ts)}}_{{_fn_a}}"))
      elif _only_older_than is None and os.path.isdir(_fp_a) and (_fn_a.isdigit() or _fn_a.lower() == "$rpr_data"):
        os.makedirs(_arch_d, exist_ok=True)
        _dst_ad = os.path.join(_arch_d, f"{{int(_exec_start_ts)}}_{{_fn_a}}")
        if not os.path.exists(_dst_ad):
          _sh_arch.move(_fp_a, _dst_ad)
  except Exception:
    pass
if _doc_created_fresh:
  _archive_stale_cwr_and_flow_in_session_dir()
doc = sw_app.ActiveDoc
_title_before_exec = ""
_feat_cnt_before_exec = _count_doc_features(doc)
_mass_before_exec = None
if doc is not None:
  try:
    _tb_fn = doc.GetTitle
    _title_before_exec = str(_tb_fn() if callable(_tb_fn) else _tb_fn or "")
  except Exception:
    _title_before_exec = ""
  _dt_before_fn = getattr(doc, "GetType", None)
  try:
    _dt_before = int(_dt_before_fn() if callable(_dt_before_fn) else (_dt_before_fn or 1))
  except Exception:
    _dt_before = 1
  _comp_cnt_before = 0
  if _dt_before == 2:
    try:
      _gcc_b = getattr(doc, "GetComponentCount", None)
      if callable(_gcc_b):
        _comp_cnt_before = int(_gcc_b(True) or 0)
      else:
        _comp_cnt_before = len(list(doc.GetComponents(True) or []))
    except Exception:
      _comp_cnt_before = 999
  _has_cached_cae_state = bool({has_host_cae_cache!r}) or bool(globals().get("_LAST_CAE_STUDIES"))
  if not _has_cached_cae_state:
    try:
      _has_cached_cae_state = any(
          _fn_c.upper().endswith(".CWR")
          for _fn_c in os.listdir(SESSION_DIR)
      )
    except Exception:
      _has_cached_cae_state = False
  if not _has_cached_cae_state and _dt_before == 1:
    try:
      _ext_pre = getattr(doc, "Extension", None)
      _ext_pre = _ext_pre() if callable(_ext_pre) else _ext_pre
      if _ext_pre is not None and hasattr(_ext_pre, "CustomPropertyManager"):
        _cpm_pre = _ext_pre.CustomPropertyManager("")
        _cpn_pre = _cpm_pre.GetNames() if _cpm_pre is not None and hasattr(_cpm_pre, "GetNames") else ()
        if isinstance(_cpn_pre, (list, tuple)):
          _has_cached_cae_state = any(str(_n).startswith("SW_CONV_LOG") for _n in _cpn_pre)
    except Exception:
      pass
  if _has_cached_cae_state and (_dt_before == 1 or (_dt_before == 2 and _comp_cnt_before <= 25)):
    try:
      if "sw_inspect_mass_and_inertia" in globals():
        try:
          _mp_b = sw_inspect_mass_and_inertia(doc, include_bbox=False, fast_audit=(_dt_before == 2))
        except TypeError:
          _mp_b = sw_inspect_mass_and_inertia(doc)
      else:
        _mp_b = {{}}
      if isinstance(_mp_b, dict) and _mp_b.get("mass_g") is not None:
        _mass_before_exec = _sf(_mp_b["mass_g"], 0.0)
    except Exception:
      _mass_before_exec = None

# --- Begin user python_code ---
{python_code}
# --- End user python_code ---

_user_result = locals().get("result", None)
_active_audit = {{"has_active_doc": False, "doc_created_fresh": bool(_doc_created_fresh)}}
try:
  _audit_t0 = _time_sw.monotonic()
  _audit_budget_s = 4.0
  _audit_truncated_reason = ""
  _cur_doc = sw_app.ActiveDoc
  if _cur_doc is not None:
    _t_fn = _cur_doc.GetTitle
    _title = _t_fn() if callable(_t_fn) else str(_t_fn)
    _p_fn = getattr(_cur_doc, "GetPathName", None)
    _doc_path = str(_p_fn() if callable(_p_fn) else (_p_fn or "")).strip()
    if _title_before_exec and _title != _title_before_exec and not _doc_path:
      _doc_created_fresh = True
    if _doc_created_fresh:
      _archive_stale_cwr_and_flow_in_session_dir(_only_older_than=_exec_start_ts)
    _feat_cnt_after_exec = _count_doc_features(_cur_doc)
    _cam_sig_after_exec = _get_doc_cam_sig(_cur_doc)
    _has_open_sketch = False
    try:
      _sm_cur = getattr(_cur_doc, "SketchManager", None)
      _sm_cur = _sm_cur() if callable(_sm_cur) else _sm_cur
      if _sm_cur is not None:
        _as_cur = getattr(_sm_cur, "ActiveSketch", None)
        _has_open_sketch = (_as_cur() if callable(_as_cur) else _as_cur) is not None
    except Exception:
      _has_open_sketch = False
    try:
      if _doc_created_fresh and "set_z_up_standard_views" in globals():
        _rot_z = val(_cur_doc, "GetStandardViewRotation", 1) if "val" in globals() else None
        _is_z_up = isinstance(_rot_z, (list, tuple)) and len(_rot_z) >= 9 and float(_rot_z[7]) > 0.9
        if not _is_z_up:
          set_z_up_standard_views(_cur_doc, show_isometric=False)
      if (
          _doc_created_fresh
          or _feat_cnt_after_exec != _feat_cnt_before_exec
          or _has_open_sketch
      ) and "blank_all_sketches" in globals():
        blank_all_sketches(_cur_doc)
      if (
          _doc_created_fresh
          and _feat_cnt_after_exec > _new_doc_init_feat_cnt
          and _new_doc_init_cam_sig is not None
          and _cam_sig_after_exec == _new_doc_init_cam_sig
      ):
        _vzf = getattr(_cur_doc, "ViewZoomtofit2", None)
        if callable(_vzf):
          _vzf()
      _grd = getattr(_cur_doc, "GraphicsRedraw2", None)
      if callable(_grd):
        _grd()
    except Exception:
      pass
    _dt_cur_fn = getattr(_cur_doc, "GetType", None)
    _dt_cur = int(_dt_cur_fn() if callable(_dt_cur_fn) else (_dt_cur_fn or 1))
    _doc_kind_cur = "assembly" if _dt_cur == 2 else ("drawing" if _dt_cur == 3 else "part")
    _comp_cnt_cur = 0
    if _dt_cur == 2:
      try:
        _gcc_cur = getattr(_cur_doc, "GetComponentCount", None)
        if callable(_gcc_cur):
          _comp_cnt_cur = int(_gcc_cur(False) or 0)
        else:
          _comp_cnt_cur = len(list(_cur_doc.GetComponents(False) or []))
      except Exception:
        _comp_cnt_cur = 0
    _audit_sub_warnings = []
    try:
      _open_docs_cur = sw_list_open_documents(sw_app=sw_app) if "sw_list_open_documents" in globals() else {{}}
    except Exception as _sub_exc:
      _open_docs_cur = {{}}
      _audit_sub_warnings.append(f"open_docs: {{_sub_exc}}")
    _ft = {{}}
    if (_time_sw.monotonic() - _audit_t0) >= _audit_budget_s:
      _audit_truncated_reason = "wall_budget_exceeded"
    else:
      try:
        _ft = sw_rebuild_and_audit_feature_tree(_cur_doc)
        if not isinstance(_ft, dict):
          _ft = {{}}
      except Exception as _sub_exc:
        _ft = {{}}
        _audit_sub_warnings.append(f"feature_tree: {{_sub_exc}}")
    _mp = {{}}
    if (_time_sw.monotonic() - _audit_t0) >= _audit_budget_s:
      _audit_truncated_reason = "wall_budget_exceeded"
    else:
      try:
        try:
          _mp = sw_inspect_mass_and_inertia(_cur_doc, fast_audit=(_dt_cur == 2))
        except TypeError:
          _mp = sw_inspect_mass_and_inertia(_cur_doc)
        if not isinstance(_mp, dict):
          _mp = {{}}
      except Exception as _sub_exc:
        _mp = {{}}
        _audit_sub_warnings.append(f"mass: {{_sub_exc}}")
    try:
      _mass_after_exec = _sf(_mp.get("mass_g"), 0.0) if isinstance(_mp, dict) and _mp.get("mass_g") is not None else None
      if (
          _mass_before_exec is not None
          and _mass_after_exec is not None
          and abs(_mass_after_exec - _mass_before_exec) > 0.05
      ):
        _archive_stale_cwr_and_flow_in_session_dir(_only_older_than=_exec_start_ts)
        _ext_cp = getattr(_cur_doc, "Extension", None)
        _ext_cp = _ext_cp() if callable(_ext_cp) else _ext_cp
        if _ext_cp is not None and hasattr(_ext_cp, "CustomPropertyManager"):
          _cpm_g = _ext_cp.CustomPropertyManager("")
          _cp_names = _cpm_g.GetNames() if _cpm_g is not None and hasattr(_cpm_g, "GetNames") else ()
          if isinstance(_cp_names, (list, tuple)):
            for _cpn in _cp_names:
              if str(_cpn).startswith("SW_CONV_LOG"):
                try:
                  _cpm_g.Delete2(str(_cpn))
                except Exception:
                  pass
    except Exception:
      pass
    _bb = (
        _mp.get("bbox_mm")
        if isinstance(_mp, dict)
        and isinstance(_mp.get("bbox_mm"), dict)
        and _mp.get("bbox_mm")
        else {{}}
    )
    if not _bb:
      if (_time_sw.monotonic() - _audit_t0) >= _audit_budget_s:
        _audit_truncated_reason = "wall_budget_exceeded"
      else:
        try:
          try:
            _bb = sw_get_exact_bounding_box(_cur_doc, fast_assembly_box=(_dt_cur == 2))
          except TypeError:
            _bb = sw_get_exact_bounding_box(_cur_doc)
          if not isinstance(_bb, dict):
            _bb = {{}}
        except Exception as _sub_exc:
          _bb = {{}}
          _audit_sub_warnings.append(f"bbox: {{_sub_exc}}")
    _doc_is_ro_cur = False
    try:
      _ro_fn = getattr(_cur_doc, "IsOpenedReadOnly", None)
      _doc_is_ro_cur = bool(_ro_fn() if callable(_ro_fn) else _ro_fn)
    except Exception:
      _doc_is_ro_cur = False
    _skip_heavy_brep_audit = (
        not _doc_created_fresh
        and _dt_cur == 2
        and _feat_cnt_after_exec == _feat_cnt_before_exec
        and (_comp_cnt_cur >= 10 or _doc_is_ro_cur)
    )
    if _skip_heavy_brep_audit:
      _bs = {{}}
      _bore_audit = {{}}
    elif (_time_sw.monotonic() - _audit_t0) >= _audit_budget_s:
      _bs = {{}}
      _bore_audit = {{}}
      _audit_truncated_reason = "wall_budget_exceeded"
    else:
      try:
        _bs = snapshot_brep_state(_cur_doc) if "snapshot_brep_state" in globals() else {{}}
        if not isinstance(_bs, dict):
          _bs = {{}}
      except Exception as _sub_exc:
        _bs = {{}}
        _audit_sub_warnings.append(f"brep: {{_sub_exc}}")
      if (_time_sw.monotonic() - _audit_t0) >= _audit_budget_s:
        _bore_audit = {{}}
        _audit_truncated_reason = "wall_budget_exceeded"
      else:
        try:
          _bore_audit = _audit_cylindrical_bores_detailed(_cur_doc)
          if not isinstance(_bore_audit, dict):
            _bore_audit = {{}}
        except Exception as _sub_exc:
          _bore_audit = {{}}
          _audit_sub_warnings.append(f"bores: {{_sub_exc}}")
    try:
      _cam_telem = (
          sw_full_toolkit._read_active_view_telemetry(_cur_doc)
          if "sw_full_toolkit" in globals() and hasattr(sw_full_toolkit, "_read_active_view_telemetry")
          else {{}}
      )
    except Exception:
      _cam_telem = {{}}
    _cae_plot_active = False
    _cae_active_study_name = ""
    try:
      _mvm_c = getattr(_cur_doc, "ModelViewManager", None)
      _mvm_c = _mvm_c() if callable(_mvm_c) else _mvm_c
      _atab_nm = str(getattr(_mvm_c, "ActiveFeatureManagerTabIndex", "") or "")
      if any(_kw in _USER_CODE_SRC for _kw in ("ActivatePlot", "RunAnalysis", "sw_run_cosmos_", "ensure_active_cae_contour_visible")):
        if "get_cosmosworks" in globals():
          _, _, _cw_chk = get_cosmosworks()
          _cwa_chk = getattr(_cw_chk, "ActiveDoc", None)
          _cws_chk = getattr(_cwa_chk, "StudyManager", None) if _cwa_chk is not None else None
          if _cws_chk is not None and int(cw_get(_cws_chk, "StudyCount") or 0) > 0:
            _as_idx = int(cw_get(_cws_chk, "ActiveStudy") or 0)
            _as_obj = _u0(cw_get(_cws_chk, "GetStudy", max(0, _as_idx)))
            if _as_obj is not None and cw_get(_as_obj, "Results") is not None:
              _cae_active_study_name = str(cw_get(_as_obj, "Name") or "").strip()
              if "ActivatePlot" in _USER_CODE_SRC or "ensure_active_cae_contour_visible" in _USER_CODE_SRC or "sw_run_cosmos_" in _USER_CODE_SRC:
                _cae_plot_active = True
    except Exception:
      pass
    _active_audit = {{
        "has_active_doc": True,
        "doc_created_fresh": bool(_doc_created_fresh),
        "doc_type": _doc_kind_cur,
        "title": _title,
        "doc_path": _doc_path,
        "component_count": _comp_cnt_cur,
        "open_document_count": _open_docs_cur.get("open_count", 1) if isinstance(_open_docs_cur, dict) else 1,
        "mass_g": _sf(_mp.get("mass_g"), 0.0) if isinstance(_mp, dict) else 0.0,
        "volume_mm3": _sf(_mp.get("volume_mm3"), 0.0) if isinstance(_mp, dict) else 0.0,
        "bbox_dims_mm": [
            round(_sf(_bb.get("dx_mm") if isinstance(_bb, dict) else 0.0, 0.0), 3),
            round(_sf(_bb.get("dy_mm") if isinstance(_bb, dict) else 0.0, 0.0), 3),
            round(_sf(_bb.get("dz_mm") if isinstance(_bb, dict) else 0.0, 0.0), 3),
        ],
        "solid_body_count": _bs.get("solid_body_count", _bs.get("body_count", 0)),
        "face_count": _bs.get("face_count", 0),
        "edge_count": _bs.get("edge_count", 0),
        "cyl_diameters_mm": _bs.get("cyl_diameters_mm", []),
        "unobstructed_360_bores": _bore_audit.get("unobstructed_360_bores", []),
        "obstructed_or_bisected_bores": _bore_audit.get("obstructed_or_bisected_bores", []),
        "torus_radii_mm": _bs.get("torus_radii_mm", []),
        "total_features": _ft.get("feature_count", _ft.get("total_features", 0)),
        "error_count": _ft.get("rebuild_error_count", _ft.get("error_count", 0)),
        "error_features": _ft.get("errored_features", _ft.get("error_features", [])),
        "cae_studies": list(globals().get("_LAST_CAE_STUDIES") or []),
        "cae_plot_active": bool(_cae_plot_active),
        "cae_active_study_name": _cae_active_study_name,
        "camera": _cam_telem,
    }}
    if isinstance(_bb, dict) and _bb:
      _active_audit["bbox_mm"] = _bb
    if _skip_heavy_brep_audit:
      _active_audit["brep_audit_skipped_reason"] = (
          "unchanged_large_or_readonly_assembly"
      )
    if _audit_truncated_reason:
      _active_audit["audit_truncated_reason"] = _audit_truncated_reason
    if _audit_sub_warnings:
      _active_audit["audit_warning"] = "; ".join(_audit_sub_warnings)
except Exception as _audit_exc:
  _active_audit["audit_warning"] = str(_audit_exc)

result = {{
    "user_result": _user_result,
    "active_doc_audit": _active_audit,
}}
"""
    eff_timeout_s = _normalize_optional_timeout(
        timeout_s, minimum_s=MIN_COM_EXEC_TIMEOUT_S
    )
    if (
        eff_timeout_s is not None
        and eff_timeout_s < 300.0
        and any(
            tok in python_code
            for tok in (
                "RunAnalysis",
                "CreateMesh",
                "GetThermalValues",
                "sw_run_cosmos_",
                "run_native_cosmos_",
                "sw_run_motion_study",
                ".Calculate(",
            )
        )
    ):
      eff_timeout_s = 300.0

    exec_payload: dict[str, Any] = {
        "python_code": wrapped_code,
        "close_all_before": bool(close_all_before),
        "preload_sw_helpers": bool(preload_helpers),
        "capture_viewport_png": bool(capture_viewport_png),
        "timeout_s": eff_timeout_s,
    }
    sync_wait_s = self._resolve_sw_sync_wait_s(eff_timeout_s)
    if sync_wait_s is not None:
      exec_payload["sync_wait_s"] = sync_wait_s

    resp = self._http_post_json(
        port,
        "/exec",
        exec_payload,
        timeout_s=(None if eff_timeout_s is None else (eff_timeout_s + 20.0)),
    )
    if resp.get("status") == "in_progress" and resp.get("job_id"):
      active_jobs[str(resp["job_id"])] = {
          "port": port,
          "step_tag": step_tag,
          "python_code": python_code,
      }
      return resp
    return self._finalize_sw_execute_cad_python_resp(
        resp, python_code=python_code, step_tag=step_tag
    )

  def _finalize_sw_execute_cad_python_resp(
      self,
      resp: dict[str, Any],
      *,
      python_code: str,
      step_tag: str,
  ) -> dict[str, Any]:
    """Post-processes a completed `/exec` or `/job_status` worker payload."""
    inner = resp.get("result")
    user_res = inner.get("user_result") if isinstance(inner, dict) else inner
    active_audit = (
        inner.get("active_doc_audit", {}) if isinstance(inner, dict) else {}
    )

    local_png_path = ""
    b64_png = resp.get("viewport_png_b64")
    if b64_png:
      try:
        png_bytes = _ensure_png_bytes(
            _safe_b64decode(b64_png, context="execute_cad_python viewport")
        )
        has_doc_now = (
            bool(active_audit.get("has_active_doc", True))
            if isinstance(active_audit, dict)
            else True
        )
        # Skip saving empty SolidWorks gray splash screens when no document is open
        if has_doc_now and len(png_bytes) >= 1024:
          renders_dir = os.path.join(self.local_workspace_dir, "renders")
          os.makedirs(renders_dir, exist_ok=True)
          local_png_path = os.path.join(
              renders_dir, f"{step_tag}_viewport.png"
          )
          with open(local_png_path, "wb") as pf:
            pf.write(png_bytes)
          latest_path = os.path.join(renders_dir, "latest_viewport.png")
          with open(latest_path, "wb") as lf:
            lf.write(png_bytes)
          self._last_viewport_png = local_png_path
      except Exception:  # pylint: disable=broad-exception-caught
        local_png_path = ""

    materialized_pngs = _materialize_embedded_images_to_pngs(
        user_res,
        os.path.join(self.local_workspace_dir, "renders"),
        step_tag,
    )
    if not local_png_path and materialized_pngs:
      local_png_path = materialized_pngs[0]
      self._last_viewport_png = local_png_path

    self._executed_code_history.append(python_code)
    if resp.get("stdout"):
      self._stdout_history.append(str(resp["stdout"]))
    if resp.get("stderr"):
      self._stderr_history.append(str(resp["stderr"]))
    if resp.get("error"):
      self._stderr_history.append(str(resp["error"]))
    if isinstance(active_audit, dict):
      if active_audit.get("doc_created_fresh"):
        created_kind = str(active_audit.get("doc_type") or "")
        if created_kind != "drawing" and not (
            created_kind == "part" and self._last_saved_remote_asm_path
        ):
          self._reset_document_cae_state()
      if active_audit.get("doc_path"):
        self._record_saved_remote_cad_path(str(active_audit["doc_path"]))
      if active_audit.get("cae_studies"):
        self._merge_worker_cae_studies(active_audit["cae_studies"])
      if (
          active_audit.get("cae_plot_active")
          and local_png_path
          and os.path.isfile(local_png_path)
      ):
        st_lbl = re.sub(
            r"[^a-zA-Z0-9_-]+",
            "_",
            str(active_audit.get("cae_active_study_name") or step_tag),
        )
        cae_copy = os.path.join(
            self.local_workspace_dir, "renders", f"{st_lbl}_cae_contour.png"
        )
        try:
          if os.path.abspath(local_png_path) != os.path.abspath(cae_copy):
            import shutil as _sh_cp
            _sh_cp.copy2(local_png_path, cae_copy)
          latest_cae = os.path.join(
              self.local_workspace_dir, "renders", "latest_cae_contour.png"
          )
          import shutil as _sh_cp2
          _sh_cp2.copy2(local_png_path, latest_cae)
          self._last_cae_contour_png = cae_copy
          self._cae_contour_png_history[st_lbl] = cae_copy
          self._cycle_all_cae_contour_pngs[st_lbl] = cae_copy
        except OSError:
          self._last_cae_contour_png = local_png_path
    if isinstance(user_res, dict):
      if (
          isinstance(user_res.get("sld_path"), str)
          and user_res["sld_path"].strip()
      ):
        self._record_saved_remote_cad_path(user_res["sld_path"].strip())
      if isinstance(user_res.get("cae_studies"), list):
        self._merge_worker_cae_studies(user_res["cae_studies"])
      if isinstance(user_res.get("claimed_metrics"), dict):
        self._builder_claimed_metrics.update(user_res["claimed_metrics"])
      for k_m, v_m in user_res.items():
        if k_m not in (
            "viewport_png_b64",
            "stl_b64",
            "turntable_gif_b64",
            "extra_pngs_b64",
            "claimed_metrics",
        ) and isinstance(v_m, (int, float, str, bool, list, dict)):
          self._builder_claimed_metrics[k_m] = v_m

    exec_out: dict[str, Any] = {
        "status": resp.get("status", "error"),
        "wall_time_s": _safe_float(resp.get("wall_time_s"), 0.0),
        "stdout": resp.get("stdout", ""),
        "stderr": resp.get("stderr", ""),
        "result": user_res,
        "active_doc_audit": active_audit,
        "active_brep_audit": active_audit,
        "local_viewport_png_path": local_png_path,
        "error": resp.get("error", ""),
        "traceback": resp.get("traceback", ""),
    }
    if local_png_path:
      exec_out["viewport_png"] = local_png_path
    if materialized_pngs:
      exec_out["rendered_pngs"] = materialized_pngs
    if resp.get("native_com_error"):
      exec_out["native_com_error"] = resp["native_com_error"]
    if (
        isinstance(resp.get("runtime_introspection"), dict)
        and resp["runtime_introspection"]
    ):
      exec_out["runtime_introspection"] = resp["runtime_introspection"]
    if resp.get("error_code"):
      exec_out["error_code"] = str(resp["error_code"])
    if resp.get("timed_out"):
      exec_out["timed_out"] = True
    if resp.get("error_remediation"):
      exec_out["error_remediation"] = resp["error_remediation"]
    elif exec_out["status"] == "error":
      _err_rem = classify_sw_com_error_remediation(
          str(exec_out.get("error") or ""),
          str(exec_out.get("traceback") or ""),
          exec_out.get("native_com_error")
          if isinstance(exec_out.get("native_com_error"), dict)
          else None,
      )
      if _err_rem is not None:
        exec_out["error_remediation"] = _err_rem
    if (
        exec_out["status"] == "error"
        and not exec_out.get("error_code")
        and isinstance(exec_out.get("error_remediation"), dict)
        and exec_out["error_remediation"].get("error_code")
    ):
      exec_out["error_code"] = exec_out["error_remediation"]["error_code"]
    if exec_out["status"] in ("error", "timeout") and not exec_out.get(
        "error_code"
    ):
      err_only_low = str(exec_out.get("error") or "").lower()
      combined_err_low = (
          f"{err_only_low}\n{exec_out.get('traceback') or ''}".lower()
      )
      if bool(resp.get("timed_out")) or exec_out["status"] == "timeout":
        exec_out["error_code"] = "timeout"
      elif isinstance(exec_out.get("native_com_error"), dict):
        exec_out["error_code"] = "com_error"
      elif any(
          tok in err_only_low
          for tok in ("timed out", "timeout", "deadline exceeded")
      ):
        exec_out["error_code"] = "timeout"
      elif any(
          tok in combined_err_low
          for tok in (
              "pywintypes.com_error",
              "com_error",
              "rpc_e_",
              "0x8001",
              "0x800706ba",
              "0x800706be",
          )
      ):
        exec_out["error_code"] = "com_error"
    if resp.get("unavailable_capabilities"):
      exec_out["unavailable_capabilities"] = resp["unavailable_capabilities"]
    elif exec_out["status"] == "error" and self._cached_client_capabilities:
      try:
        try:
          from harness import sw_client_capabilities as _cap_match_mod  # pylint: disable=g-import-not-at-top
        except ImportError:
          _cap_match_mod = None  # type: ignore[assignment]
          for _cand_cap in (
              pathlib.Path(__file__).resolve().parent
              / "sw_client_capabilities.py",
              pathlib.Path(__file__).resolve().parent.parent
              / "harness"
              / "sw_client_capabilities.py",
          ):
            if _cand_cap.is_file():
              _sp = importlib.util.spec_from_file_location(
                  "_gemcad_sw_caps", str(_cand_cap)
              )
              if _sp is not None and _sp.loader is not None:
                _m = importlib.util.module_from_spec(_sp)
                _sp.loader.exec_module(_m)
                _cap_match_mod = _m  # type: ignore[assignment]
                break
        if _cap_match_mod is not None:
          matched_unavail = _cap_match_mod.match_unavailable_capability_from_context(
              f"{python_code}\n{exec_out.get('error', '')}\n{exec_out.get('traceback', '')}",
              self._cached_client_capabilities,
          )
          if matched_unavail:
            exec_out["unavailable_capabilities"] = matched_unavail
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if local_png_path:
      exec_out["viewport_png"] = local_png_path
    return copy_worker_diag_fields(resp, exec_out)

  # ============================================================================
  # Tool 4: sw_set_and_verify_material
  # ============================================================================

  def sw_set_and_verify_material(
      self,
      material_name: str,
      config_name: str = "",
      component_name: str = "",
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Assigns a SolidWorks material on a Part or Assembly (all or specific component) and verifies density, mass, and yield strength.

    Resolves common engineering material names (including `6061-T6`, `7075-T6`,
    `Ti-6Al-4V`, `17-4PH`, `AISI 4340`, `AISI 304`, `C93200`, `Copper`) against
    SOLIDWORKS's `solidworks materials.sldmat` catalog without clobbering
    non-aluminum alloys or falling back to `1000 kg/m^3` water density. On an
    `.SLDASM` assembly, assigns across all resolved child `IPartDoc`s when
    `component_name=""` or only on matching child component(s) when
    `component_name` is specified (e.g. `component_name="LoadPin"`).

    Args:
      material_name: Target alloy name (e.g. `"6061-T6"`, `"7075-T6"`,
        `"Ti-6Al-4V"`, `"AISI 4340"`, `"17-4PH"`, `"C93200"`, `"Copper"`).
      config_name: Optional SolidWorks configuration name (`""` for default).
      component_name: Optional assembly component name/stem filter when active
        document is an `.SLDASM` (e.g. `"LoadPin"` or `"LoadPin-1"`).
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary with `applied_material_name`, `verified_density_kg_m3`,
      `verified_mass_g`, `catalog_yield_strength_mpa`,
      `catalog_elastic_modulus_gpa`, and `component_materials` (on assemblies).
    """
    port = self.ensure_leased()
    material_name = str(material_name or "")
    config_name = str(config_name or "")
    component_name = str(component_name or "")
    td_snip = _build_target_doc_snippet(target_doc)
    code = f"""
{td_snip}doc = sw_app.ActiveDoc
if doc is None:
  raise RuntimeError("No active SolidWorks document. Create or open a part or assembly first.")

req_mat = {material_name!r}.strip()
cfg_name = {config_name!r}.strip()
comp_flt = {component_name!r}.strip()
mat_db = ""
if "_resolve_default_mat_db" in globals():
  try:
    mat_db = str(_resolve_default_mat_db(sw_app) or "")
  except Exception:
    mat_db = ""
if not mat_db and "_discover_sw_mat_db" in globals():
  try:
    mat_db = str(_discover_sw_mat_db(sw_app) or "")
  except Exception:
    mat_db = ""
if not mat_db and "MAT_DB" in globals():
  mat_db = str(globals().get("MAT_DB") or "")
if not mat_db or not os.path.exists(mat_db):
  import glob as _glob
  for _mp in (
      r"C:\\Program Files\\SOLIDWORKS*\\SOLIDWORKS\\lang\\english\\sldmaterials\\solidworks materials.sldmat",
      r"C:\\Program Files\\SOLIDWORKS Corp\\SOLIDWORKS*\\lang\\english\\sldmaterials\\solidworks materials.sldmat",
  ):
    _hits = sorted(_glob.glob(_mp), reverse=True)
    if _hits:
      mat_db = _hits[0]
      break
if not mat_db:
  mat_db = "solidworks materials.sldmat"

alias_candidates = {{
    "6061-t6": ["6061-T6 (SS)", "6061 Alloy"],
    "6061": ["6061-T6 (SS)", "6061 Alloy"],
    "7075-t6": ["7075-T6 (SN)", "7075-O (SS)"],
    "7075": ["7075-T6 (SN)", "7075-O (SS)"],
    "ti-6al-4v": [
        "Ti-6Al-4VSolution treated and aged (SS)",
        "Ti-6Al-4V Annealed",
        "Titanium Ti-6Al-4V",
    ],
    "ti64": [
        "Ti-6Al-4VSolution treated and aged (SS)",
        "Ti-6Al-4V Annealed",
        "Titanium Ti-6Al-4V",
    ],
    "ti6al4v": [
        "Ti-6Al-4VSolution treated and aged (SS)",
        "Ti-6Al-4V Annealed",
    ],
    "titanium": [
        "Ti-6Al-4VSolution treated and aged (SS)",
        "Ti-6Al-4V Annealed",
    ],
    "17-4ph": ["17-4PH", "AISI Type 304", "AISI 304"],
    "17-4 ph": ["17-4PH", "AISI Type 304", "AISI 304"],
    "4340": ["AISI 4340 Steel, normalized", "AISI 4340 Steel, annealed", "Alloy Steel"],
    "aisi 4340": ["AISI 4340 Steel, normalized", "AISI 4340 Steel, annealed"],
    "304": ["AISI 304", "AISI Type 304"],
    "c93200": ["SAE 660 Bearing Bronze", "Commercial Bronze", "Brass"],
    "bronze": ["SAE 660 Bearing Bronze", "Commercial Bronze", "Brass"],
    "bearing bronze": ["SAE 660 Bearing Bronze", "Commercial Bronze", "Brass"],
    "copper": ["Copper", "Pure Copper"],
    "ofhc copper": ["Copper", "Pure Copper"],
    "c11000": ["Copper", "Pure Copper"],
    "fr-4": ["ABS PC", "ABS", "Epoxy, unfilled"],
    "fr4": ["ABS PC", "ABS", "Epoxy, unfilled"],
    "abs": ["ABS", "ABS PC"],
    "pc-abs": ["ABS PC", "ABS"],
}}

key_lower = req_mat.lower()
candidates = [req_mat]
for k, cands in alias_candidates.items():
  if k in key_lower:
    candidates = cands + candidates
    break

dt_fn = getattr(doc, "GetType", None)
dtype_num = int(dt_fn() if callable(dt_fn) else (dt_fn or 1))
applied_name = ""
set_info = {{}}
for cand in candidates:
  if "sw_set_material" in globals():
    try:
      set_info = sw_set_material(
          cand,
          database_path=mat_db,
          config_name=cfg_name,
          component_name=comp_flt,
          doc=doc,
          sw_app=sw_app,
      )
      if isinstance(set_info, dict) and set_info.get("applied"):
        applied_name = str(set_info.get("material_name") or cand)
        break
    except Exception:
      pass
  if dtype_num == 1:
    for db_arg in (mat_db, "solidworks materials.sldmat", ""):
      try:
        doc.SetMaterialPropertyName2(cfg_name, db_arg, cand)
      except Exception:
        pass
      try:
        rb = doc.MaterialIdName
        rb_str = str(rb() if callable(rb) else rb or "")
        if cand.lower()[:5] in rb_str.lower():
          applied_name = cand
          break
      except Exception:
        pass
  if applied_name:
    break

# Also parse catalog properties from solidworks materials.sldmat XML
catalog_props = {{"yield_mpa": 0.0, "elastic_modulus_gpa": 0.0, "density_kg_m3": 0.0}}
try:
  import xml.etree.ElementTree as ET
  if os.path.exists(mat_db):
    tree = ET.parse(mat_db)
    target_search = (applied_name or req_mat).lower()
    for m_node in tree.iter():
      if m_node.tag.endswith("material") and m_node.attrib.get("name", "").lower() == target_search:
        phys = m_node.find("physicalproperties")
        if phys is not None:
          for child in phys:
            val_f = float(child.attrib.get("value", "0") or 0.0)
            if child.tag.endswith("EX"):
              catalog_props["elastic_modulus_gpa"] = round(val_f / 1e9, 2)
            elif child.tag.endswith("SIGXT"):
              catalog_props["yield_mpa"] = round(val_f / 1e6, 2)
            elif child.tag.endswith("DENS"):
              catalog_props["density_kg_m3"] = round(val_f, 2)
        break
except Exception:
  pass

try:
  doc.ForceRebuild3(False)
except Exception:
  pass
mp_after = sw_inspect_mass_and_inertia(doc) or {{}}
vol_mm3_after = float(mp_after.get("volume_mm3") or 0.0)
vol_m3_after = vol_mm3_after * 1e-9
mass_kg_after = float(mp_after.get("mass_kg") or 0.0)
verified_density = round((mass_kg_after / vol_m3_after), 2) if vol_m3_after > 1e-12 else catalog_props["density_kg_m3"]
mat_props_info = sw_get_material_properties(doc=doc, sw_app=sw_app) if "sw_get_material_properties" in globals() else {{}}

import re as _re_mat
_applied_matched = bool(applied_name)
_low_dens_ok = bool(_re_mat.search(
    r"(?:(?:^|[^a-z0-9])(?:air|gas|gases|nitrogen|oxygen|helium|argon|hydrogen|co2|steam|vapor|vapour|vacuum)(?:$|[^a-z0-9])|foam|aerogel)",
    (req_mat + " " + (applied_name if _applied_matched else "")).strip(),
    _re_mat.IGNORECASE,
))
_density_implausible = (vol_mm3_after > 0.0) and (verified_density <= 10.0) and (not _low_dens_ok)
_material_verified = bool(_applied_matched and not _density_implausible)

result = {{
    "doc_type": "assembly" if dtype_num == 2 else "part",
    "component_filter": comp_flt,
    "requested_material": req_mat,
    "applied_material_name": applied_name or req_mat,
    "applied_material_matched": _applied_matched,
    "verified_density_kg_m3": verified_density,
    "verified_mass_g": mp_after.get("mass_g", 0.0),
    "verified_volume_mm3": mp_after.get("volume_mm3", 0.0),
    "catalog_yield_strength_mpa": catalog_props["yield_mpa"],
    "catalog_elastic_modulus_gpa": catalog_props["elastic_modulus_gpa"],
    "material_verified": _material_verified,
}}
if _density_implausible or (not _applied_matched and verified_density <= 10.0 and not _low_dens_ok):
  result["density_warning"] = (
      "Suspiciously low verified density ("
      + str(verified_density)
      + " kg/m^3) for solid material "
      + repr(req_mat)
      + '. Verify the exact .sldmat database and material name (e.g. "6061-T6 (SS)" in "solidworks materials.sldmat") and inspect mass/density via sw_inspect_mass_and_inertia(doc) rather than raw mp.Density.'
  )
if isinstance(mat_props_info, dict) and mat_props_info.get("component_materials"):
  result["component_materials"] = mat_props_info["component_materials"]
"""
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
        },
        timeout_s=_normalize_optional_timeout(timeout_s),
    )
    res = resp.get("result") or {}
    if resp.get("status") == "ok" and isinstance(res, dict) and res:
      _apply_material_density_sanity_check(
          res, requested_material=material_name
      )
    if isinstance(res, dict):
      self._last_material_telemetry = res
    out: dict[str, Any] = {
        "status": resp.get("status", "error"),
        "material_verification": res,
        "error": resp.get("error", ""),
    }
    if isinstance(res, dict) and "material_verified" in res:
      out["material_verified"] = bool(res["material_verified"])
      if res.get("density_warning"):
        out["density_warning"] = str(res["density_warning"])
    return copy_worker_diag_fields(resp, out)

  # ============================================================================
  # Tool 5: sw_inspect_brep_and_dfm
  # ============================================================================

  def sw_inspect_brep_and_dfm(
      self,
      min_fillet_radius_mm: float = 0.0,
      min_wall_mm: float = 0.0,
      envelope_max_mm: str = "",
      min_wall_thickness_mm: float = 0.0,
      required_hole_diameters_mm: str = "",
      component_name: str = "",
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs live B-Rep metrology, bore/hole continuity, interference, and DFM audit on a Part or Assembly.

    Args:
      min_fillet_radius_mm: Minimum internal fillet radius (`mm`) to audit.
      min_wall_mm: Minimum wall thickness (`mm`) to audit.
      envelope_max_mm: Optional comma-separated max bounding box `"dX,dY,dZ"` in
        `mm` (e.g. `"120,40,50"`).
      min_wall_thickness_mm: Alias for `min_wall_mm` (`mm`).
      required_hole_diameters_mm: Optional comma-separated required hole
        diameters (`mm`).
      component_name: Optional component filter when inspecting a specific part
        inside an `.SLDASM` assembly.
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Comprehensive B-Rep metrology dictionary including mass (`g`), center of
      mass (`mm`), tight world-space bounding box (`dX, dY, dZ`), analytic
      cylindrical bores/holes `(diameter_mm, axis, center_mm, component_name)`,
      `bore_continuity_audit` (`unobstructed_360_bores` vs
      `obstructed_or_bisected_bores`), rebuild error audit, and assembly
      interference volume (`mm^3`).
    """
    del required_hole_diameters_mm
    min_fillet_radius_mm = _safe_float(min_fillet_radius_mm, 0.0)
    min_wall_mm = _safe_float(min_wall_mm, 0.0)
    min_wall_thickness_mm = _safe_float(min_wall_thickness_mm, 0.0)
    envelope_max_mm = str(envelope_max_mm or "")
    component_name = str(component_name or "")
    target_doc = str(target_doc or "")
    if min_wall_mm <= 0.0 and min_wall_thickness_mm > 0.0:
      min_wall_mm = min_wall_thickness_mm
    port = self.ensure_leased()
    td_snip = _build_target_doc_snippet(target_doc)
    code = f"""
import math as _math_sw
OUT_DIR = r"{self._remote_session_dir}"
SESSION_DIR = OUT_DIR
os.makedirs(OUT_DIR, exist_ok=True)
def _sf(_v, _d=0.0):
  if _v is None or isinstance(_v, bool):
    return _d
  try:
    _f = float(_v)
    return _f if _math_sw.isfinite(_f) else _d
  except (TypeError, ValueError, OverflowError):
    return _d
{_SW_BORE_OBSTRUCTION_HELPER_CODE}
{td_snip}doc = sw_app.ActiveDoc
if doc is None:
  raise RuntimeError("No active SolidWorks document to inspect.")

comp_flt = {component_name!r}.strip()
ft_audit = sw_rebuild_and_audit_feature_tree(doc)
if isinstance(ft_audit, dict) and isinstance(ft_audit.get("features"), list):
  _skip_types = ("Folder", "Cabinet", "RefPlane", "OriginProfileFeature", "ProfileFeature", "MaterialFolder")
  ft_audit["features"] = [
      f for f in ft_audit["features"]
      if int(f.get("error_code") or 0) != 0
      or not any(st in str(f.get("type_name") or "") for st in _skip_types)
  ][:30]
mass_info = sw_inspect_mass_and_inertia(doc) or {{}}
bbox_info = sw_get_exact_bounding_box(doc) or {{}}
cyl_info = sw_inspect_cylindrical_bores_and_holes(doc, component_name=comp_flt)
if isinstance(cyl_info, dict):
  for _ck, _cv in list(cyl_info.items()):
    if isinstance(_cv, list) and len(_cv) > 16:
      cyl_info[_ck + "_total_count"] = len(_cv)
      cyl_info[_ck] = _cv[:16]
bore_continuity_audit = _audit_cylindrical_bores_detailed(doc, component_name=comp_flt)

env_str = {envelope_max_mm!r}.strip()
env_tuple = None
envelope_check = {{"checked": False, "within_envelope": True}}
if env_str:
  try:
    lim_raw = [_sf(x.strip(), 0.0) for x in env_str.split(",") if x.strip()]
    if len(lim_raw) == 3:
      env_tuple = tuple(lim_raw)
    lim = sorted(lim_raw)
    actual = sorted([
        _sf(bbox_info.get("dx_mm"), 0.0),
        _sf(bbox_info.get("dy_mm"), 0.0),
        _sf(bbox_info.get("dz_mm"), 0.0),
    ])
    if len(lim) == 3 and len(actual) == 3:
      diffs = [round(actual[i] - lim[i], 3) for i in range(3)]
      envelope_check = {{
          "checked": True,
          "sorted_limit_mm": lim,
          "sorted_actual_mm": actual,
          "excess_mm": diffs,
          "within_envelope": all(d <= 0.25 for d in diffs),
      }}
  except Exception as e:
    envelope_check["error"] = str(e)

min_r_arg = _sf({min_fillet_radius_mm!r}, 0.0) if _sf({min_fillet_radius_mm!r}, 0.0) > 0.0 else None
dfm_info = run_inprocess_preflight_audit(
    doc,
    min_fillet_radius_mm=min_r_arg,
    envelope_max_mm=env_tuple,
)
if isinstance(dfm_info, dict) and bore_continuity_audit.get("obstructed_or_bisected_bores"):
  dfm_info["passed"] = False
  issues_list = list(dfm_info.get("issues", []))
  for ob in bore_continuity_audit["obstructed_or_bisected_bores"]:
    issues_list.append(ob.get("remediation", "Obstructed or bisected cylindrical bore detected."))
  dfm_info["issues"] = issues_list

asm_interference = None
asm_kinematics = None
section_props = None
dtype = 1
try:
  dt_fn = doc.GetType
  dtype = int(dt_fn() if callable(dt_fn) else dt_fn)
  if dtype == 2:
    asm_interference = sw_check_interference_matrix(asm_doc=doc, sw_app=sw_app)
    if "audit_assembly_kinematics_and_clashes" in globals():
      asm_kinematics = audit_assembly_kinematics_and_clashes(doc)
except Exception as _asm_err:
  asm_interference = {{"error": str(_asm_err)}}
try:
  p_faces = query_brep_entities(doc, kind="face", surface_type="plane", component_name=comp_flt)
  if p_faces:
    largest_pf = max(p_faces, key=lambda f: _sf(f.get("area_mm2") if hasattr(f, "get") else 0.0, 0.0))
    section_props = sw_get_section_properties(doc, face_objects=[largest_pf])
except Exception:
  pass

bs_info = dfm_info.get("brep_state", {{}}) if isinstance(dfm_info, dict) else {{}}
result = {{
    "doc_type": "assembly" if dtype == 2 else "part",
    "component_filter": comp_flt,
    "open_documents": sw_list_open_documents(sw_app=sw_app) if "sw_list_open_documents" in globals() else None,
    "solid_body_count": bs_info.get("solid_body_count", bs_info.get("body_count", 0)),
    "feature_tree_audit": ft_audit,
    "mass_and_inertia": mass_info,
    "bounding_box": bbox_info,
    "envelope_check": envelope_check,
    "cylindrical_bores_and_holes": cyl_info,
    "bore_continuity_audit": bore_continuity_audit,
    "dfm_preflight_audit": dfm_info,
    "section_properties": section_props,
    "assembly_interference": asm_interference,
    "assembly_kinematics": asm_kinematics,
}}
"""
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
        },
        timeout_s=_normalize_optional_timeout(timeout_s),
    )
    res_dict = resp.get("result", {})
    return copy_worker_diag_fields(
        resp,
        {
            "status": resp.get("status", "error"),
            "metrology": res_dict,
            "brep_and_dfm": res_dict,
            "error": resp.get("error", ""),
        },
    )

  # ============================================================================
  # Tool 6: sw_run_cosmos_fea
  # ============================================================================

  def sw_run_cosmos_fea(
      self,
      study_name: str = "Static_1",
      study_type: str = "static",
      restraint_spec_json: str = "",
      load_spec_json: str = "",
      element_sizes_mm: Any = "4.5,3.2",
      delta_t_celsius: float = 0.0,
      num_modes: int = 4,
      material_name: str = "",
      restraint_spec: dict[str, Any] | None = None,
      load_spec: dict[str, Any] | None = None,
      load_config: dict[str, Any] | None = None,
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs native SolidWorks Simulation (COSMOSWorks) FEA on a Part or Assembly with mesh convergence.

    Uses `query_brep_entities` and `run_native_cosmos_static_or_cte` from
    `sw_com_helpers_runtime.py`. Supports both `.SLDPRT` parts and
    multi-component, multi-material `.SLDASM` assemblies (preserving per-part
    CAD materials, setting global bonded contact, and selecting faces in
    assembly world coordinates with optional `"component_name"` filtering).

    Supports:
    - Face selection in `restraint_spec_json` and `load_spec_json` via either:
      1) B-Rep query filters: `{"surface_type": "plane"|"cylinder",
         "diameter_mm": 10.0, "normal_vec": [-1, 0, 0], "center_mm": [0, 20,
         25],
         "bbox_mm": [xmin, ymin, zmin, xmax, ymax, zmax], "tol_mm": 3.0,
         "component_name": "BaseClevis"}`
      2) Extremal axis selection: `{"axis": "X"|"Y"|"Z", "target": "min"|"max",
         "component_name": ""}`
    - Load magnitude and axis in `load_spec_json`:
      `{"force_n": 800.0, "force_axis": "-Z"}` or `{"fx_n": 0, "fy_n": 0,
      "fz_n": -800}`.
    - 2-level or 3-level $h$-refinement mesh convergence via `element_sizes_mm`
      (e.g. `"4.5,3.2"`).

    Args:
      study_name: Name for the COSMOSWorks study.
      study_type: `"static"`, `"buckling"`, `"modal"`, `"thermal"`,
        `"nonlinear"` (`"nonlinear_static"`), `"fluid"` (`"cfd"` /
        `"hydraulic"`), `"topology"` (`"strain_energy"`, `.SLDPRT` only), or
        `"all"`.
      restraint_spec_json: JSON dict describing restraint face selection.
      load_spec_json: JSON dict describing load face selection and
        force/flow/thermal parameters (`force_n`, `force_axis`, `heat_power_w`,
        `h_conv_w_m2k`, `t_amb_c`, `fixed_temp_c`, `fixed_temp_spec`,
        `end_time_s`, `fixed_time_increment_s`, `large_displacement`,
        `mass_flow_kg_s`, `volume_flow_lpm`, `inlet_diameter_mm`,
        `throat_diameter_mm`, `num_branches`, `mass_reduction_pct`).
      element_sizes_mm: Comma-separated global element sizes (`mm`) for coarse
        and fine mesh convergence check (e.g. `"4.5,3.2"`).
      delta_t_celsius: Temperature rise (`C`) for coupled thermal-stress CTE.
      num_modes: Number of modes to extract for modal/buckling studies.
      material_name: Optional fallback material name for parts without an
        assigned CAD material.
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary containing `von_mises_max_mpa`, `disp_max_mm`, `fos_min`,
      `mesh_convergence_drift_pct`, `h_refinement_passes`, `solver_backend`,
      `cwr_out_report`, fluid/thermal/nonlinear/topology metrics, and
      `local_cae_contour_png`.
    """
    port = self.ensure_leased()
    study_name = str(study_name or "Static_1")
    study_type = str(study_type or "static")
    delta_t_celsius = _safe_float(delta_t_celsius, 0.0)
    num_modes = max(1, _safe_int(num_modes, 4))
    mat_default = str(
        str(material_name or "").strip()
        or self._last_material_telemetry.get("applied_material_name")
        or "6061-T6 (SS)"
    )
    cat_sy_default = _safe_float(
        self._last_material_telemetry.get("catalog_yield_strength_mpa"), 0.0
    )
    if isinstance(restraint_spec_json, dict):
      restraint_spec_json = json.dumps(restraint_spec_json)
    elif not restraint_spec_json and isinstance(restraint_spec, dict):
      restraint_spec_json = json.dumps(restraint_spec)
    merged_load: dict[str, Any] = {}
    if isinstance(load_spec_json, dict):
      merged_load.update(load_spec_json)
    elif isinstance(load_spec_json, str) and load_spec_json.strip():
      try:
        merged_load.update(json.loads(load_spec_json))
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if isinstance(load_spec, dict):
      merged_load.update(load_spec)
    if isinstance(load_config, dict):
      merged_load.update(load_config)
      if "element_sizes_mm" in load_config and element_sizes_mm == "4.5,3.2":
        element_sizes_mm = load_config["element_sizes_mm"]
      if "num_modes" in load_config and num_modes == 4:
        num_modes = max(1, _safe_int(load_config["num_modes"], 4))
    load_spec_json_str = json.dumps(merged_load) if merged_load else ""
    if isinstance(element_sizes_mm, (list, tuple)):
      el_sizes_str = ",".join(str(x) for x in element_sizes_mm)
    else:
      el_sizes_str = str(element_sizes_mm)

    td_snip = _build_target_doc_snippet(target_doc)
    code = f"""
import json as _json
import math as _math_sw
import time

def _sf(_v, _d=0.0):
  if _v is None or isinstance(_v, bool):
    return _d
  try:
    _f = float(_v)
    return _f if _math_sw.isfinite(_f) else _d
  except (TypeError, ValueError, OverflowError):
    return _d

OUT_DIR = r"{self._remote_session_dir}"
SESSION_DIR = OUT_DIR
STRICT_REAL_SOLVE = True
STAGE3_STRICT_REAL_SOLVE = True
os.makedirs(OUT_DIR, exist_ok=True)
{td_snip}doc = sw_app.ActiveDoc
if doc is None:
  raise RuntimeError("No active SolidWorks document for COSMOSWorks FEA.")

rest_cfg = _json.loads({restraint_spec_json!r}) if ({restraint_spec_json!r} or "").strip() else {{}}
load_cfg = _json.loads({load_spec_json_str!r}) if ({load_spec_json_str!r} or "").strip() else {{}}
el_sizes = _parse_mesh_sizes_mm({el_sizes_str!r})
if not el_sizes:
  el_sizes = list(compute_characteristic_mesh_ladder(doc, n_levels=2))

dt_fn = doc.GetType
dtype = int(dt_fn() if callable(dt_fn) else dt_fn)
ext_sfx = ".SLDASM" if dtype == 2 else ".SLDPRT"
cur_p_fn = getattr(doc, "GetPathName", None)
cur_p = str(cur_p_fn() if callable(cur_p_fn) else (cur_p_fn or "")).strip()
part_path = (
    cur_p
    if (cur_p and os.path.exists(cur_p) and os.access(cur_p, os.W_OK))
    else os.path.join(
        OUT_DIR,
        os.path.basename(cur_p) if cur_p else ("submission" + ext_sfx),
    )
)
mat_name = str(load_cfg.get("material_name") or {mat_default!r})
try:
  if cur_p and os.path.exists(part_path) and os.path.normcase(os.path.abspath(cur_p)) == os.path.normcase(os.path.abspath(part_path)):
    doc.Save3(5 if dtype == 2 else 1, 0, 0)
  else:
    sw_save_doc(part_path, doc=doc, sw_app=sw_app)
except Exception:
  pass

def _unwrap_face_item(f_it):
  if isinstance(f_it, dict):
    return f_it.get("entity") if f_it.get("entity") is not None else f_it.get("sw_obj")
  return f_it

def _face_world_box_m(fo):
  d = getattr(fo, "__dict__", None)
  if isinstance(d, dict):
    cb = d.get("_cached_face_box_m") or d.get("_gemcad_world_box_m")
    if cb is not None and len(cb) >= 6:
      return list(cb)
  return list(fo.GetBox())

def _filter_by_coord_bounds(f_list, s_dict):
  unwrapped = [u for u in (_unwrap_face_item(f_it) for f_it in f_list) if u is not None]
  if not any(k in s_dict for k in ("x_min_mm", "x_max_mm", "y_min_mm", "y_max_mm", "z_min_mm", "z_max_mm")):
    return unwrapped
  out_f = []
  for fo in unwrapped:
    try:
      bx = _face_world_box_m(fo)
      cx = 0.5 * (float(bx[0]) + float(bx[3])) * 1000.0
      cy = 0.5 * (float(bx[1]) + float(bx[4])) * 1000.0
      cz = 0.5 * (float(bx[2]) + float(bx[5])) * 1000.0
      if s_dict.get("x_min_mm") is not None and cx < float(s_dict["x_min_mm"]) - 0.5:
        continue
      if s_dict.get("x_max_mm") is not None and cx > float(s_dict["x_max_mm"]) + 0.5:
        continue
      if s_dict.get("y_min_mm") is not None and cy < float(s_dict["y_min_mm"]) - 0.5:
        continue
      if s_dict.get("y_max_mm") is not None and cy > float(s_dict["y_max_mm"]) + 0.5:
        continue
      if s_dict.get("z_min_mm") is not None and cz < float(s_dict["z_min_mm"]) - 0.5:
        continue
      if s_dict.get("z_max_mm") is not None and cz > float(s_dict["z_max_mm"]) + 0.5:
        continue
      out_f.append(fo)
    except Exception:
      pass
  return out_f

def _select_faces_from_spec(spec_dict, default_axis="X", default_target="min"):
  if not isinstance(spec_dict, dict):
    return []
  comp_flt = str(spec_dict.get("component_name") or "").strip()
  q_kwargs = {{}}
  for k in ("surface_type", "diameter_mm", "normal_vec", "center_mm", "bbox_mm"):
    if k in spec_dict and spec_dict[k] is not None:
      q_kwargs[k] = spec_dict[k]
  if "surface_type" not in q_kwargs and spec_dict.get("type"):
    q_kwargs["surface_type"] = spec_dict["type"]
  if "diameter_mm" not in q_kwargs and spec_dict.get("radius_mm") is not None:
    q_kwargs["diameter_mm"] = 2.0 * float(spec_dict["radius_mm"])
  if q_kwargs:
    if "tol_mm" in spec_dict and spec_dict["tol_mm"] is not None:
      q_kwargs["tol_mm"] = spec_dict["tol_mm"]
    if comp_flt:
      q_kwargs["component_name"] = comp_flt
    matched = query_brep_entities(doc, kind="face", **q_kwargs)
    if matched:
      ents = [u for u in (_unwrap_face_item(m) for m in matched) if u is not None]
      filtered = _filter_by_coord_bounds(ents, spec_dict)
      return filtered if filtered else ents

  ax_name = str(spec_dict.get("axis", default_axis)).strip().upper()
  tgt_mode = str(spec_dict.get("target", default_target)).strip().lower()
  ax_idx = 0 if ax_name == "X" else (1 if ax_name == "Y" else 2)
  all_f_raw = query_brep_entities(doc, kind="face", surface_type="plane", component_name=comp_flt)
  if not all_f_raw:
    all_f_raw = query_brep_entities(doc, kind="face", component_name=comp_flt)
  if not all_f_raw:
    return []
  cand_objs = _filter_by_coord_bounds(all_f_raw, spec_dict)
  if not cand_objs:
    cand_objs = [u for u in (_unwrap_face_item(m) for m in all_f_raw) if u is not None]
  scored_faces = []
  for f_obj in cand_objs:
    try:
      bx = _face_world_box_m(f_obj)
      cx_mm = 0.5 * (float(bx[0]) + float(bx[3])) * 1000.0
      cy_mm = 0.5 * (float(bx[1]) + float(bx[4])) * 1000.0
      cz_mm = 0.5 * (float(bx[2]) + float(bx[5])) * 1000.0
      c_mm = [cx_mm, cy_mm, cz_mm]
      area_mm2 = float(f_obj.GetArea()) * 1e6
      scored_faces.append((c_mm[ax_idx], area_mm2, f_obj))
    except Exception:
      pass
  if not scored_faces:
    return [cand_objs[0]] if cand_objs else []
  if tgt_mode == "min":
    best = min(scored_faces, key=lambda t: (round(t[0], 1), -t[1]))
  else:
    best = max(scored_faces, key=lambda t: (round(t[0], 1), t[1]))
  coplanar = [t[2] for t in scored_faces if abs(t[0] - best[0]) <= 0.5]
  return coplanar if coplanar else [best[2]]

def _all_doc_solid_bodies():
  if "_iter_doc_solid_bodies_and_world" in globals():
    return [o_b for o_b, _, _, _ in _iter_doc_solid_bodies_and_world(doc, include_world_copy=False)]
  if "sw_full_toolkit" in globals() and hasattr(sw_full_toolkit, "_iter_doc_solid_bodies"):
    return [o_b for o_b, _, _, _ in sw_full_toolkit._iter_doc_solid_bodies(doc, include_world_copy=False)]
  return list(getattr(doc, "GetBodies2", lambda *_: [])(0, False) or [])

r_faces = _select_faces_from_spec(rest_cfg, default_axis="X", default_target="min")
f_faces = _select_faces_from_spec(load_cfg, default_axis="X", default_target="max")
slider_faces = []
if isinstance(rest_cfg.get("slider_spec"), dict):
  slider_faces = _select_faces_from_spec(rest_cfg["slider_spec"], default_axis="X", default_target="max")
elif rest_cfg.get("slider_axis"):
  slider_faces = _select_faces_from_spec(
      {{"axis": rest_cfg.get("slider_axis"), "target": rest_cfg.get("slider_target", "min")}},
      default_axis="Z",
      default_target="min",
  )

fx = _sf(load_cfg.get("fx_n"), 0.0)
fy = _sf(load_cfg.get("fy_n"), 0.0)
fz = _sf(load_cfg.get("fz_n"), 0.0)
f_vec = load_cfg.get("force_vector_n")
if not f_vec and (fx != 0.0 or fy != 0.0 or fz != 0.0):
  f_vec = [fx, fy, fz]
f_mag = _sf(load_cfg.get("force_n"), 0.0)
if f_mag <= 0.0 and f_vec:
  f_mag = (_sf(f_vec[0])**2 + _sf(f_vec[1])**2 + _sf(f_vec[2])**2) ** 0.5

f_axis_str = str(load_cfg.get("force_axis") or "").strip()
if not f_axis_str:
  if abs(fx) >= abs(fy) and abs(fx) >= abs(fz) and abs(fx) > 0:
    f_axis_str = "+X" if fx > 0 else "-X"
  elif abs(fy) >= abs(fx) and abs(fy) >= abs(fz) and abs(fy) > 0:
    f_axis_str = "+Y" if fy > 0 else "-Y"
  elif abs(fz) > 0:
    f_axis_str = "+Z" if fz > 0 else "-Z"
  else:
    f_axis_str = "-Z"
dt_val = _sf({delta_t_celsius}, 0.0) if abs(_sf({delta_t_celsius}, 0.0)) > 1e-6 else (_sf(load_cfg.get("delta_t_celsius"), 0.0) if load_cfg.get("delta_t_celsius") is not None else None)
req_stype = {study_type!r}.strip().lower()
n_modes_req = int({num_modes})
cat_sy = float({cat_sy_default})

result = {{
    "study_name": {study_name!r},
    "study_type": req_stype,
    "doc_type": "assembly" if dtype == 2 else "part",
    "catalog_yield_strength_mpa": cat_sy,
    "saved_part_path": part_path,
}}

if req_stype in ("static", "cte", "structural", "all"):
  _run_pure_and_cte = (req_stype == "all" and dt_val is not None and abs(float(dt_val)) > 1e-6)
  st_rec = run_native_cosmos_static_or_cte(
      doc=doc,
      part_path=part_path,
      study_name={study_name!r},
      mat_name=mat_name,
      restraint_faces=r_faces,
      mesh_sizes_mm=el_sizes,
      force_faces=f_faces,
      force_n=f_mag,
      temp_faces=None if _run_pure_and_cte else ((_all_doc_solid_bodies() or (r_faces + f_faces)) if dt_val is not None else None),
      delta_t_celsius=None if _run_pure_and_cte else dt_val,
      uniform_body_temperature=True,
      force_axis=f_axis_str,
      force_vector_n=f_vec,
      restraint_type=rest_cfg.get("restraint_type", "fixed"),
      slider_faces=slider_faces,
      pressure_mpa=float(load_cfg.get("pressure_mpa", 0.0)),
      torque_nm=float(load_cfg.get("torque_nm", 0.0)),
      moment_arm_mm=float(load_cfg.get("moment_arm_mm", 45.0)),
      preserve_existing_studies=True,
  )
  conv_log = st_rec.get("convergence_log") or []
  vm_mpa = float(st_rec.get("von_mises_max_MPa") or st_rec.get("results_min_max", {{}}).get("von_mises_max_MPa", 0.0))
  disp_mm = float(st_rec.get("ures_max_mm") or st_rec.get("results_min_max", {{}}).get("ures_max_mm", 0.0))
  drift_pct = float(st_rec.get("mesh_drift_pct", 0.0))
  if len(conv_log) >= 2 and vm_mpa > 1e-6 and drift_pct == 0.0:
    s0 = float(conv_log[-2].get("von_mises_max_MPa", vm_mpa))
    s1 = float(conv_log[-1].get("von_mises_max_MPa", vm_mpa))
    drift_pct = round(abs(s1 - s0) / max(s1, 1e-6) * 100.0, 2)
  fos_val = round(cat_sy / vm_mpa, 3) if (cat_sy > 0 and vm_mpa > 1e-6) else 0.0
  result.update({{
      "solver_status": st_rec.get("solver_status", "SOLVED"),
      "von_mises_max_mpa": vm_mpa,
      "disp_max_mm": disp_mm,
      "fos_min": fos_val,
      "mesh_convergence_drift_pct": drift_pct,
      "node_count": st_rec.get("node_count", 0),
      "element_count": st_rec.get("element_count", 0),
      "h_refinement_passes": conv_log,
      "force_n": f_mag,
      "force_axis": f_axis_str,
  }})
  if st_rec.get("cwr_out_report") is not None:
    result["cwr_out_report"] = st_rec.get("cwr_out_report")
  if st_rec.get("reaction_force_n") is not None:
    result["reaction_force_n"] = st_rec.get("reaction_force_n")
  if _run_pure_and_cte:
    _cte_sname = "Coupled_ThermoStructural_Study" if "3Axis" in {study_name!r} else {f"{study_name}_CTE"!r}
    cte_rec = run_native_cosmos_static_or_cte(
        doc=doc,
        part_path=part_path,
        study_name=_cte_sname,
        mat_name=mat_name,
        restraint_faces=r_faces,
        mesh_sizes_mm=el_sizes,
        force_faces=f_faces,
        force_n=f_mag,
        temp_faces=_all_doc_solid_bodies() or (r_faces + f_faces),
        delta_t_celsius=dt_val,
        uniform_body_temperature=True,
        force_axis=f_axis_str,
        force_vector_n=f_vec,
        restraint_type=rest_cfg.get("restraint_type", "fixed"),
        slider_faces=slider_faces,
        pressure_mpa=float(load_cfg.get("pressure_mpa", 0.0)),
        torque_nm=float(load_cfg.get("torque_nm", 0.0)),
        moment_arm_mm=float(load_cfg.get("moment_arm_mm", 45.0)),
        preserve_existing_studies=True,
    )
    result["cte_study"] = cte_rec
    result["cte_von_mises_max_mpa"] = float(cte_rec.get("von_mises_max_MPa") or 0.0)
    result["cte_disp_max_mm"] = float(cte_rec.get("ures_max_mm") or 0.0)

if req_stype in ("buckling", "all"):
  _bk_sname = ("Linear_Buckling_Study" if "3Axis" in {study_name!r} else {f"{study_name}_Buckling"!r}) if req_stype == "all" else {study_name!r}
  bk_rec = run_native_cosmos_buckling(
      doc=doc,
      part_path=part_path,
      study_name=_bk_sname,
      mat_name=mat_name,
      restraint_faces=r_faces,
      force_faces=f_faces,
      force_n=f_mag,
      force_axis=f_axis_str,
      force_vector_n=f_vec,
      mesh_size_mm=el_sizes[-1],
      num_modes=max(1, n_modes_req),
      preserve_existing_studies=True,
  )
  result["buckling_blf"] = float(bk_rec.get("buckling_blf", 0.0))
  result["buckling_study"] = bk_rec
  if "solver_status" not in result:
    result["solver_status"] = bk_rec.get("solver_status", "SOLVED")
    result["node_count"] = bk_rec.get("node_count", 0)
    result["element_count"] = bk_rec.get("element_count", 0)

if req_stype in ("modal", "frequency", "all"):
  _md_sname = ("Modal_Frequency_Study" if "3Axis" in {study_name!r} else {f"{study_name}_Modal"!r}) if req_stype == "all" else {study_name!r}
  md_rec = run_native_cosmos_modal_frequency(
      doc=doc,
      part_path=part_path,
      study_name=_md_sname,
      mat_name=mat_name,
      restraint_faces=r_faces,
      mesh_size_mm=el_sizes[-1],
      num_modes=max(1, n_modes_req),
      preserve_existing_studies=True,
  )
  result["f1_hz"] = float(md_rec.get("f1_hz", 0.0))
  result["resonant_frequencies_hz"] = md_rec.get("results_min_max", {{}}).get("resonant_frequencies_hz", [])
  result["modal_study"] = md_rec
  if "solver_status" not in result:
    result["solver_status"] = md_rec.get("solver_status", "SOLVED")
    result["node_count"] = md_rec.get("node_count", 0)
    result["element_count"] = md_rec.get("element_count", 0)

if req_stype == "thermal" or (req_stype == "all" and float(load_cfg.get("heat_power_w") or load_cfg.get("power_w") or load_cfg.get("q_watts") or 0.0) > 0.0):
  heat_w = float(load_cfg.get("heat_power_w") or load_cfg.get("power_w") or load_cfg.get("q_watts") or 0.0)
  h_conv = float(load_cfg.get("h_conv_w_m2k") or load_cfg.get("h_conv") or 0.0)
  t_amb = float(load_cfg.get("t_amb_c") or load_cfg.get("ambient_temp_c") or load_cfg.get("t_ambient_c") or 25.0)
  fixed_t_c = load_cfg.get("fixed_temp_c")
  fixed_t_fcs = []
  if isinstance(load_cfg.get("fixed_temp_spec"), dict):
    fixed_t_fcs = _select_faces_from_spec(load_cfg["fixed_temp_spec"], default_axis="Z", default_target="min")
  elif fixed_t_c is not None and rest_cfg and r_faces:
    fixed_t_fcs = list(r_faces)
  conv_fcs = []
  _rest_is_conv = (
      str(rest_cfg.get("bc_type") or rest_cfg.get("thermal_role") or "").strip().lower()
      in ("convection", "conv")
      or bool(load_cfg.get("conv_from_restraint"))
  )
  if isinstance(load_cfg.get("conv_spec"), dict):
    conv_fcs = _select_faces_from_spec(load_cfg["conv_spec"], default_axis="Y", default_target="max")
  elif _rest_is_conv and r_faces and not fixed_t_fcs:
    conv_fcs = list(r_faces)
  elif float(h_conv) > 0.0:
    _all_fc_objs = [u for u in (_unwrap_face_item(m) for m in query_brep_entities(doc, kind="face")) if u is not None]
    def _fbox_key(fc_item):
      try:
        return tuple(round(float(v), 6) for v in _face_world_box_m(fc_item)[:6])
      except Exception:
        return id(fc_item)
    _excl_keys = {{_fbox_key(x) for x in ((f_faces or []) + (fixed_t_fcs or [])) if x is not None}}
    conv_fcs = [fc for fc in _all_fc_objs if fc is not None and _fbox_key(fc) not in _excl_keys]
    if not conv_fcs and r_faces and not fixed_t_fcs:
      conv_fcs = list(r_faces)
  _th_sname = {f"{study_name}_Thermal"!r} if req_stype == "all" else {study_name!r}
  th_passes = []
  th_rec = {{}}
  for _h_el in el_sizes:
    th_rec = sw_run_cosmos_thermal_native(
        heat_faces_mm=f_faces,
        heat_power_w=heat_w,
        conv_faces_mm=conv_fcs,
        h_conv_w_m2k=h_conv,
        t_amb_c=t_amb,
        fixed_temp_faces_mm=fixed_t_fcs,
        fixed_temp_c=float(fixed_t_c) if fixed_t_c is not None else None,
        elem_size_mm=float(_h_el),
        material_name=mat_name,
        study_name=_th_sname,
        part_path=part_path,
        doc=doc,
        sw_app=sw_app,
    )
    th_passes.append({{
        "h_mm": float(_h_el),
        "nodes": int(th_rec.get("node_count") or 0),
        "elements": int(th_rec.get("element_count") or 0),
        "run_rc": th_rec.get("run_rc"),
        "t_min_c": th_rec.get("min_temp_c"),
        "t_max_c": th_rec.get("max_temp_c"),
    }})
    if not th_rec.get("fea_solved"):
      break
  th_rec["convergence_log"] = th_passes
  if th_rec.get("fea_solved"):
    t_max_v = float(th_rec.get("t_max_c") if th_rec.get("t_max_c") is not None else th_rec.get("max_temp_c", 0.0))
    t_min_v = float(th_rec.get("t_min_c") if th_rec.get("t_min_c") is not None else th_rec.get("min_temp_c", 0.0))
  else:
    t_max_v = None
    t_min_v = None
  result["t_max_c"] = t_max_v
  result["t_min_c"] = t_min_v
  result["delta_t_rise_c"] = round(t_max_v - t_amb, 3) if (th_rec.get("fea_solved") and t_max_v is not None) else None
  result["thermal_resistance_k_per_w"] = round((t_max_v - t_amb) / max(heat_w, 1e-6), 5) if (th_rec.get("fea_solved") and t_max_v is not None and heat_w > 0) else None
  result["solver_backend"] = th_rec.get("solver_backend", "native_cosmosworks")
  result["h_refinement_passes"] = th_passes
  if th_rec.get("active_plot_name"):
    result["active_plot_name"] = th_rec["active_plot_name"]
  if th_rec.get("t_max_node_xyz_mm") is not None:
    result["t_max_node_xyz_mm"] = th_rec["t_max_node_xyz_mm"]
  if th_rec.get("t_min_node_xyz_mm") is not None:
    result["t_min_node_xyz_mm"] = th_rec["t_min_node_xyz_mm"]
  if th_rec.get("study_created") is not None:
    result["study_created"] = bool(th_rec.get("study_created"))
  if th_rec.get("missing_solver_binaries"):
    result["missing_solver_binaries"] = list(th_rec.get("missing_solver_binaries"))
  if th_rec.get("msi_remediation"):
    result["msi_remediation"] = th_rec["msi_remediation"]
  if th_rec.get("msi_feature_audit"):
    result["msi_feature_audit"] = th_rec["msi_feature_audit"]
  if th_rec.get("cwr_out_report") is not None:
    result["cwr_out_report"] = th_rec.get("cwr_out_report")
  if th_rec.get("bc_applied"):
    result["bc_applied"] = th_rec.get("bc_applied")
  if th_rec.get("error"):
    result["error"] = th_rec["error"]
  result["thermal_study"] = th_rec
  if th_rec.get("fea_solved"):
    _cs_lst = globals().setdefault("_LAST_CAE_STUDIES", [])
    _cs_lst[:] = [s for s in _cs_lst if str((s or {{}}).get("study_name") or "") != str(_th_sname)]
    _cs_lst.append(th_rec)
  if "solver_status" not in result:
    _th_backend = str(th_rec.get("solver_backend") or "")
    if th_rec.get("fea_solved"):
      result["solver_status"] = "SOLVED"
    elif _th_backend.startswith("missing_client_solver_msi"):
      result["solver_status"] = "UNAVAILABLE_SOLVER_MSI"
    elif _th_backend.startswith("unlicensed_"):
      result["solver_status"] = "UNLICENSED"
    else:
      result["solver_status"] = "FAILED"
    result["node_count"] = th_rec.get("node_count", 0)
    result["element_count"] = th_rec.get("element_count", 0)

if req_stype in ("nonlinear", "nonlinear_static"):
  _ax_map_nl = {{
      "+X": [f_mag, 0.0, 0.0], "-X": [-f_mag, 0.0, 0.0],
      "+Y": [0.0, f_mag, 0.0], "-Y": [0.0, -f_mag, 0.0],
      "+Z": [0.0, 0.0, f_mag], "-Z": [0.0, 0.0, -f_mag],
  }}
  nl_fvec = list(f_vec) if (f_vec and len(f_vec) >= 3) else _ax_map_nl.get(f_axis_str.upper(), [0.0, 0.0, -f_mag])
  nl_end_t = float(load_cfg.get("end_time_s", 1.0))
  nl_dt_step = float(load_cfg.get("fixed_time_increment_s", 0.25))
  nl_large_disp = bool(load_cfg.get("large_displacement", True))
  nl_rec = sw_run_cosmos_nonlinear_native(
      fix_faces_mm=r_faces,
      load_faces_mm=f_faces,
      force_vector_n=nl_fvec,
      elem_size_mm=float(el_sizes[-1]),
      end_time_s=nl_end_t,
      fixed_time_increment_s=nl_dt_step,
      large_displacement=nl_large_disp,
      material_name=mat_name,
      study_name={study_name!r},
      part_path=part_path,
      doc=doc,
      sw_app=sw_app,
  )
  nl_vm = float(nl_rec.get("von_mises_max_MPa") or nl_rec.get("von_mises_max_mpa") or nl_rec.get("von_mises_mpa") or 0.0)
  nl_disp = float(nl_rec.get("ures_max_mm") or nl_rec.get("disp_max_mm") or nl_rec.get("disp_mm") or 0.0)
  nl_fos = round(cat_sy / nl_vm, 3) if (cat_sy > 0 and nl_vm > 1e-6) else 0.0
  result.update({{
      "solver_status": "SOLVED" if nl_rec.get("fea_solved") else "FAILED",
      "solver_backend": nl_rec.get("solver_backend", "native_cosmosworks"),
      "von_mises_max_mpa": nl_vm,
      "disp_max_mm": nl_disp,
      "fos_min": nl_fos,
      "node_count": nl_rec.get("node_count", 0),
      "element_count": nl_rec.get("element_count", 0),
      "large_displacement": nl_large_disp,
      "end_time_s": nl_end_t,
      "fixed_time_increment_s": nl_dt_step,
      "cwr_out_report": nl_rec.get("cwr_out_report"),
      "nonlinear_study": nl_rec,
  }})
  if nl_rec.get("error"):
    result["error"] = nl_rec["error"]

if req_stype in ("fluid", "cfd", "hydraulic"):
  _in_fcs = (
      _select_faces_from_spec(load_cfg["inlet_spec"], default_axis="X", default_target="min")
      if isinstance(load_cfg.get("inlet_spec"), dict)
      else (list(r_faces) if rest_cfg and not load_cfg.get("auto_seal_open_ports", True) else [])
  )
  _out_fcs = (
      _select_faces_from_spec(load_cfg["outlet_spec"], default_axis="X", default_target="max")
      if isinstance(load_cfg.get("outlet_spec"), dict)
      else []
  )
  _ht_fcs = (
      _select_faces_from_spec(load_cfg["heat_spec"], default_axis="Z", default_target="min")
      if isinstance(load_cfg.get("heat_spec"), dict)
      else (list(f_faces) if isinstance(load_cfg, dict) and any(k in load_cfg for k in ("surface_type", "axis", "bbox_mm", "center_mm")) else [])
  )
  _fl_heat_w = float(load_cfg.get("heat_power_w") or load_cfg.get("power_w") or load_cfg.get("q_watts") or 0.0)
  _fl_lpm = load_cfg.get("volume_flow_lpm")
  _fl_mdot = load_cfg.get("mass_flow_kg_s")
  _fl_vel = load_cfg.get("inlet_velocity_m_s")
  _fl_tin = float(load_cfg.get("inlet_temp_c") or load_cfg.get("t_in_c") or load_cfg.get("t_amb_c") or 35.0)
  _fl_pout = float(load_cfg.get("outlet_pressure_pa", 101325.0))
  _fl_run = bool(load_cfg.get("run_solver", True))
  fl_rec = sw_run_flow_simulation_cfd(
      study_name={study_name!r},
      fluid_name=str(load_cfg.get("fluid_name", "Water")),
      solid_material_name=mat_name,
      inlet_faces_mm=_in_fcs,
      outlet_faces_mm=_out_fcs,
      heat_faces_mm=_ht_fcs,
      volume_flow_lpm=float(_fl_lpm) if _fl_lpm is not None else 2.0,
      mass_flow_kg_s=float(_fl_mdot) if _fl_mdot is not None else None,
      inlet_velocity_m_s=float(_fl_vel) if _fl_vel is not None else None,
      inlet_temp_c=_fl_tin,
      outlet_pressure_pa=_fl_pout,
      heat_power_w=_fl_heat_w,
      auto_seal_open_ports=bool(load_cfg.get("auto_seal_open_ports", True)),
      cfd_config_name=str(load_cfg.get("cfd_config_name", "CFD_Sealed")),
      restore_default_config=bool(load_cfg.get("restore_default_config", True)),
      run_solver=_fl_run,
      part_path=part_path,
      doc=doc,
      sw_app=sw_app,
  )
  result.update(fl_rec)
  if fl_rec.get("fea_solved"):
    result["solver_status"] = "SOLVED"
  elif fl_rec.get("available_on_client") or fl_rec.get("available"):
    result["solver_status"] = str(fl_rec.get("solver_status") or ("FAILED" if _fl_run else "AVAILABLE"))
  else:
    result["solver_status"] = "UNAVAILABLE_ADDIN"
  result["fluid_study"] = fl_rec

if req_stype in ("topology", "strain_energy", "optimization"):
  _ax_map_tp = {{
      "+X": [f_mag, 0.0, 0.0], "-X": [-f_mag, 0.0, 0.0],
      "+Y": [0.0, f_mag, 0.0], "-Y": [0.0, -f_mag, 0.0],
      "+Z": [0.0, 0.0, f_mag], "-Z": [0.0, 0.0, -f_mag],
  }}
  tp_fvec = list(f_vec) if (f_vec and len(f_vec) >= 3) else _ax_map_tp.get(f_axis_str.upper(), [0.0, 0.0, -f_mag])
  tp_rec = sw_run_cosmos_topology_native(
      fix_faces_mm=r_faces,
      load_faces_mm=f_faces,
      force_vector_n=tp_fvec,
      mass_reduction_pct=float(load_cfg.get("mass_reduction_pct", 30.0)),
      elem_size_mm=float(el_sizes[-1]),
      max_iterations=int(load_cfg.get("max_iterations", 12)),
      run_solver=bool(load_cfg.get("run_solver", True)),
      material_name=mat_name,
      study_name={study_name!r},
      part_path=part_path,
      doc=doc,
      sw_app=sw_app,
  )
  result.update(tp_rec)
  result["topology_study"] = tp_rec

_sub_study_pngs_b64 = {{}}
try:
  if req_stype == "all" and "get_cosmosworks" in globals() and "capture_window_png_bytes" in globals():
    import base64 as _b64_sub
    _, _, _cw_all = get_cosmosworks()
    _cwa_all = getattr(_cw_all, "ActiveDoc", None)
    _cws_all = getattr(_cwa_all, "StudyManager", None) if _cwa_all is not None else None
    if _cws_all is not None:
      _cnt_all = _cw_study_count(_cws_all) if "_cw_study_count" in globals() else int(cw_get(_cws_all, "StudyCount") or 0)
      for _idx_s in range(_cnt_all):
        _st_o = _u0(cw_get(_cws_all, "GetStudy", _idx_s))
        if _st_o is None:
          continue
        _st_nm = str(cw_get(_st_o, "Name") or f"study_{{_idx_s}}").strip()
        _st_res = cw_get(_st_o, "Results")
        if _st_res is None:
          continue
        _st_tp = int(cw_get(_st_o, "AnalysisType") or 0)
        _p_kind = "thermal" if _st_tp == 3 else ("modal" if _st_tp == 1 else ("buckling" if _st_tp == 2 else "stress"))
        try:
          cw_get(_cws_all, "ActiveStudy", _idx_s)
        except Exception:
          pass
        if "_activate_and_record_cosmos_plot" in globals():
          _activate_and_record_cosmos_plot(_st_o, _st_res, plot_kind=_p_kind)
        try:
          doc.ShowNamedView2("*Isometric", 7)
          doc.ViewZoomtofit2()
          doc.GraphicsRedraw2()
          time.sleep(0.18)
          _raw_sub = capture_window_png_bytes(SW_HWND)
          if _raw_sub and len(_raw_sub) > 8000:
            _sub_study_pngs_b64[_st_nm] = _b64_sub.b64encode(_raw_sub).decode("ascii")
        except Exception:
          pass
except Exception:
  pass
try:
  if "ensure_active_cae_contour_visible" in globals():
    if ensure_active_cae_contour_visible(doc):
      time.sleep(0.25)
except Exception:
  pass
result["sub_study_pngs_b64"] = _sub_study_pngs_b64
result["cae_studies"] = list(globals().get("_LAST_CAE_STUDIES") or [])
"""
    eff_timeout_s = _normalize_optional_timeout(timeout_s)
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "capture_viewport_png": True,
            "timeout_s": eff_timeout_s,
        },
        timeout_s=(None if eff_timeout_s is None else (eff_timeout_s + 20.0)),
    )
    self._executed_code_history.append("# sw_run_cosmos_fea\n" + code)
    if resp.get("stdout"):
      self._stdout_history.append(str(resp["stdout"]))
    if resp.get("stderr"):
      self._stderr_history.append(str(resp["stderr"]))
    fea_res = resp.get("result") or {}
    sub_cae_png_paths: dict[str, str] = {}
    if isinstance(fea_res, dict):
      sub_b64_map = fea_res.pop("sub_study_pngs_b64", None)
      if isinstance(sub_b64_map, dict):
        for s_nm, s_b64 in sub_b64_map.items():
          if not s_b64:
            continue
          safe_snm = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(s_nm))
          sub_p = os.path.join(
              self.local_workspace_dir, "renders", f"{safe_snm}_cae_contour.png"
          )
          try:
            with open(sub_p, "wb") as spf:
              spf.write(_safe_b64decode(s_b64, context=f"CAE contour {s_nm}"))
            sub_cae_png_paths[str(s_nm)] = sub_p
            self._cae_contour_png_history[str(s_nm)] = sub_p
            self._cycle_all_cae_contour_pngs[str(s_nm)] = sub_p
          except Exception:  # pylint: disable=broad-exception-caught
            pass
      self._last_cosmos_telemetry.update(fea_res)
      self._cosmos_studies_history[study_name] = fea_res
      for sub_key in (
          "cte_study",
          "buckling_study",
          "modal_study",
          "thermal_study",
          "nonlinear_study",
      ):
        sub_st = fea_res.get(sub_key)
        if isinstance(sub_st, dict) and sub_st.get("study_name"):
          self._cosmos_studies_history[str(sub_st["study_name"])] = sub_st
      if isinstance(fea_res.get("cae_studies"), list):
        self._merge_worker_cae_studies(fea_res["cae_studies"])
      if fea_res.get("saved_part_path"):
        self._record_saved_remote_cad_path(str(fea_res["saved_part_path"]))

    local_cae_png = ""
    if resp.get("viewport_png_b64"):
      try:
        safe_main_st = re.sub(
            r"[^a-zA-Z0-9_-]+", "_", str(study_name or "study")
        )
        local_cae_png = os.path.join(
            self.local_workspace_dir,
            "renders",
            f"{safe_main_st}_cae_contour.png",
        )
        raw_cae_bytes = _ensure_png_bytes(
            _safe_b64decode(resp["viewport_png_b64"], context="CAE viewport")
        )
        with open(local_cae_png, "wb") as pf:
          pf.write(raw_cae_bytes)
        latest_cae_png = os.path.join(
            self.local_workspace_dir, "renders", "latest_cae_contour.png"
        )
        with open(latest_cae_png, "wb") as lcf:
          lcf.write(raw_cae_bytes)
        self._last_cae_contour_png = local_cae_png
        self._cae_contour_png_history[str(study_name)] = local_cae_png
        self._cycle_all_cae_contour_pngs[str(study_name)] = local_cae_png
        if not self._last_viewport_png:
          self._last_viewport_png = local_cae_png
      except Exception:  # pylint: disable=broad-exception-caught
        local_cae_png = ""

    fea_status = resp.get("status", "error")
    fea_err = resp.get("error", "")
    if isinstance(fea_res, dict):
      sv_stat = str(fea_res.get("solver_status") or "")
      if sv_stat in (
          "UNAVAILABLE_SOLVER_MSI",
          "UNAVAILABLE_ADDIN",
          "UNLICENSED",
      ):
        fea_status = "capability_unavailable"
        if not fea_err and fea_res.get("error"):
          fea_err = str(fea_res["error"])
    out_fea = {
        "status": fea_status,
        "cosmos_fea_result": fea_res,
        "local_cae_contour_png": local_cae_png,
        "sub_study_cae_contour_pngs": sub_cae_png_paths,
        "stdout": resp.get("stdout", ""),
        "error": fea_err,
    }
    if isinstance(fea_res, dict) and fea_res.get("api_failure"):
      out_fea["api_failure"] = fea_res["api_failure"]
    if isinstance(fea_res, dict) and fea_res.get("capability_status"):
      out_fea["capability_status"] = fea_res["capability_status"]
    req_stype_norm = str(study_type or "static").strip().lower()
    if (
        fea_status == "ok"
        and isinstance(fea_res, dict)
        and _fea_trust is not None
        and req_stype_norm in (
            "static",
            "cte",
            "structural",
            "nonlinear",
            "nonlinear_static",
            "all",
        )
    ):
      out_fea["fea_trust"] = _fea_trust.audit_cosmos_fea_result(fea_res)
      if req_stype_norm == "all" and isinstance(fea_res.get("cte_study"), dict):
        out_fea["cte_fea_trust"] = _fea_trust.audit_cosmos_fea_result(
            fea_res["cte_study"],
            applied_force_n=fea_res.get("force_n"),
            yield_strength_mpa=fea_res.get("catalog_yield_strength_mpa"),
        )
    return copy_worker_diag_fields(resp, out_fea)

  # ============================================================================
  # Tool 7: sw_render_inspection_pack
  # ============================================================================

  def sw_render_inspection_pack(
      self,
      tag: str = "iter",
      section_axis: str = "Y",
      section_offset_mm: float = 0.0,
      keep_simulation_plot: bool = False,
      views_json: str = "",
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Renders multi-angle orthographic/isometric and 3-plane section-cut PNGs locally without closing sibling open tabs.

    When `keep_simulation_plot=False` (default), switches SolidWorks to the
    clean 3D CAD `Model` tab (`IModelViewManager.ActivateModelTab`), captures a
    multi-angle composite sheet (`multiview_6angle_png`) AND a 3-plane (`X-Mid`,
    `Y-Mid`, `Z-Mid`) `CreateSectionView` cross-section sheet
    (`section_cuts_3plane_png`), and also saves `cae_contour_png` if a solved
    COSMOSWorks study exists. When `keep_simulation_plot=True`, keeps the active
    COSMOSWorks contour plot displayed across all multi-angle and section views.

    Args:
      tag: Filename prefix for the rendered PNGs (e.g. `"iter1"`).
      section_axis: Optional primary axis label (`"X"`, `"Y"`, or `"Z"`).
      section_offset_mm: Optional custom offset in `mm` for the requested axis
        (defaults to the part/assembly bounding-box mid-plane along each axis).
      keep_simulation_plot: If `True`, preserves the currently active
        COSMOSWorks simulation contour plot across all multi-angle and section
        tiles instead of switching to the clean `Model` tab.
      views_json: Optional JSON array overriding the default 6 views (`Front`,
        `Top`, `Right`, `Left`, `Back`, `Isometric`), e.g. `'["*Front", "*Back",
        "*Left", "*Right", "*Top", "*Bottom"]'` or `'[{"named_view": "*Bottom",
        "label": "Bottom"}, {"rotate_xy_deg": [35, -25], "label": "Orbit"}]'`.
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary mapping view names (`multiview_6angle_png`,
      `section_cuts_3plane_png`, `section_cut_png`, `iso_viewport_png`,
      `cae_contour_png`) to absolute local file paths on Cloudtop.
    """
    port = self.ensure_leased()
    tag = str(tag or "iter")
    section_axis = str(section_axis or "Y")
    safe_offset_mm = _safe_float(section_offset_mm, 0.0)
    views_json = str(views_json or "")
    safe_tag = (
        "".join(c if (c.isalnum() or c in ("_", "-")) else "_" for c in tag)
        or "iter"
    )
    unique_tag = f"{safe_tag}_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
    remote_6angle = (
        f"{self._remote_session_dir}\\{unique_tag}_multiview_6angle.png"
    )
    remote_section = (
        f"{self._remote_session_dir}\\{unique_tag}_section_cuts_3plane.png"
    )
    remote_iso = f"{self._remote_session_dir}\\{unique_tag}_iso_viewport.png"
    remote_cae = f"{self._remote_session_dir}\\{unique_tag}_cae_contour.png"
    td_snip = _build_target_doc_snippet(target_doc)

    code = f"""
import json as _json
import math
import time
from PIL import Image, ImageDraw

OUT_DIR = r"{self._remote_session_dir}"
SESSION_DIR = OUT_DIR
os.makedirs(OUT_DIR, exist_ok=True)
{td_snip}doc = sw_app.ActiveDoc
if doc is None:
  raise RuntimeError("No active SolidWorks document to render.")
_rendered_doc_title = str(val(doc, "GetTitle") or "").strip()
_rendered_doc_path = str(val(doc, "GetPathName") or "").strip()

_keep_sim = {bool(keep_simulation_plot)!r}
stage_path = ""
_had_cae = bool(globals().get("_LAST_CAE_STUDIES"))
try:
  dt_fn = doc.GetType
  dtype = int(dt_fn() if callable(dt_fn) else dt_fn)
  ext = ".SLDASM" if dtype == 2 else ".SLDPRT"
  cur_p = str(val(doc, "GetPathName") or "").strip()
  stage_path = cur_p if (cur_p and os.path.exists(cur_p)) else os.path.join(OUT_DIR, "submission" + ext)
  if not _keep_sim:
    save_doc(doc, stage_path)
except Exception:
  pass

try:
  v_mgr = doc.ModelViewManager
  v_mgr = v_mgr() if callable(v_mgr) else v_mgr
  if v_mgr is not None:
    _rsv = getattr(v_mgr, "RemoveSectionView", None)
    if callable(_rsv):
      _rsv()
    if not _keep_sim:
      _amt = getattr(v_mgr, "ActivateModelTab", None)
      if callable(_amt):
        _amt()
except Exception:
  pass

if not _keep_sim:
  try:
    blank_all_sketches(doc)
  except Exception:
    pass

_default_views = [
    {{"named_view": "*Front", "view_id": 1, "label": "Front"}},
    {{"named_view": "*Top", "view_id": 5, "label": "Top"}},
    {{"named_view": "*Right", "view_id": 4, "label": "Right"}},
    {{"named_view": "*Left", "view_id": 3, "label": "Left"}},
    {{"named_view": "*Back", "view_id": 2, "label": "Back"}},
    {{"named_view": "*Isometric", "view_id": 7, "label": "Isometric"}},
]
_std_lookup = {{
    "front": ("*Front", 1, "Front"), "*front": ("*Front", 1, "Front"),
    "back": ("*Back", 2, "Back"), "*back": ("*Back", 2, "Back"),
    "left": ("*Left", 3, "Left"), "*left": ("*Left", 3, "Left"),
    "right": ("*Right", 4, "Right"), "*right": ("*Right", 4, "Right"),
    "top": ("*Top", 5, "Top"), "*top": ("*Top", 5, "Top"),
    "bottom": ("*Bottom", 6, "Bottom"), "*bottom": ("*Bottom", 6, "Bottom"),
    "isometric": ("*Isometric", 7, "Isometric"), "*isometric": ("*Isometric", 7, "Isometric"),
    "iso": ("*Isometric", 7, "Isometric"),
    "trimetric": ("*Trimetric", 8, "Trimetric"), "*trimetric": ("*Trimetric", 8, "Trimetric"),
    "dimetric": ("*Dimetric", 9, "Dimetric"), "*dimetric": ("*Dimetric", 9, "Dimetric"),
}}
_view_specs = _default_views
_vj_raw = ({views_json!r} or "").strip()
if _vj_raw:
  try:
    _parsed_vj = _json.loads(_vj_raw)
    if isinstance(_parsed_vj, list) and _parsed_vj:
      _custom_specs = []
      for _it in _parsed_vj:
        if isinstance(_it, str):
          _vn, _vid, _vlbl = _std_lookup.get(_it.strip().lower(), (_it.strip(), -1, _it.strip()))
          _custom_specs.append({{"named_view": _vn, "view_id": _vid, "label": _vlbl}})
        elif isinstance(_it, dict):
          _nv_s = str(_it.get("named_view") or "").strip()
          _vn, _vid, _vlbl = _std_lookup.get(_nv_s.lower(), (_nv_s, int(_it.get("view_id", -1)), _nv_s or "Custom"))
          _custom_specs.append({{
              "named_view": _vn,
              "view_id": _vid,
              "rotate_xy_deg": _it.get("rotate_xy_deg"),
              "zoom_box_mm": _it.get("zoom_box_mm"),
              "label": str(_it.get("label") or _vlbl or "Custom"),
          }})
      if _custom_specs:
        _view_specs = _custom_specs
  except Exception:
    pass

captured_tiles = []
for _vs in _view_specs:
  try:
    if _vs.get("named_view"):
      doc.ShowNamedView2(_vs["named_view"], int(_vs.get("view_id", -1)))
    doc.ViewZoomtofit2()
    if _vs.get("rotate_xy_deg") and "sw_navigate_viewport" in globals():
      sw_navigate_viewport(
          rotate_xy_deg=_vs.get("rotate_xy_deg"),
          zoom_box_mm=_vs.get("zoom_box_mm"),
          doc=doc,
          sw_app=sw_app,
      )
    elif _vs.get("zoom_box_mm") and "sw_navigate_viewport" in globals():
      sw_navigate_viewport(zoom_box_mm=_vs.get("zoom_box_mm"), doc=doc, sw_app=sw_app)
    doc.GraphicsRedraw2()
    time.sleep(0.08)
  except Exception:
    pass
  im_v = capture_sw_window_pil()
  captured_tiles.append((str(_vs.get("label") or "View"), im_v))

# Save Isometric / last view directly
iso_im = captured_tiles[-1][1]
iso_im.save(r"{remote_iso}", "PNG")

# Stitch multi-angle sheet (3 columns x ceil(N/3) rows; default 3x2)
tile_w, tile_h = 640, 420
n_cols = min(3, max(1, len(captured_tiles)))
n_rows = max(1, (len(captured_tiles) + n_cols - 1) // n_cols)
sheet = Image.new("RGB", (tile_w * n_cols, tile_h * n_rows), (245, 247, 250))
draw = ImageDraw.Draw(sheet)
for idx, (label, im_v) in enumerate(captured_tiles):
  col = idx % n_cols
  row = idx // n_cols
  x0 = col * tile_w
  y0 = row * tile_h
  resized = im_v.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
  sheet.paste(resized, (x0, y0))
  draw.rectangle([x0 + 8, y0 + 8, x0 + 220, y0 + 34], fill=(20, 28, 40))
  draw.text((x0 + 16, y0 + 14), label[:28], fill=(255, 255, 255))
sheet.save(r"{remote_6angle}", "PNG")

_cae_saved = False
if _keep_sim:
  try:
    apply_safe_iso_zoom(doc)
    time.sleep(0.08)
    capture_sw_window_pil().save(r"{remote_cae}", "PNG")
    _cae_saved = True
  except Exception:
    pass

# Capture true 3-plane (X-Mid, Y-Mid, Z-Mid) CreateSectionView cutaway sheet.
# Note: SOLIDWORKS `IModelViewManager.CreateSectionView` cuts the 3D solid on the
# `Model` tab (COSMOSWorks study tabs ignore CAD section planes), so we activate
# the Model tab for the 3-plane cutaway and re-activate the study tab afterward
# when `keep_simulation_plot=True`.
import math as _math_bb
def _bb_f(_v):
  if _v is None or isinstance(_v, bool):
    return 0.0
  try:
    _f = float(_v)
    return _f if _math_bb.isfinite(_f) else 0.0
  except (TypeError, ValueError, OverflowError):
    return 0.0
bb = sw_get_exact_bounding_box(doc) or {{}}
xmid_mm = 0.5 * (_bb_f(bb.get("xmin_mm")) + _bb_f(bb.get("xmax_mm")))
ymid_mm = 0.5 * (_bb_f(bb.get("ymin_mm")) + _bb_f(bb.get("ymax_mm")))
zmid_mm = 0.5 * (_bb_f(bb.get("zmin_mm")) + _bb_f(bb.get("zmax_mm")))
req_axis = {section_axis!r}.strip().upper()
req_offset = _bb_f({safe_offset_mm!r})
if abs(req_offset) > 1e-6:
  if req_axis == "X":
    xmid_mm = req_offset
  elif req_axis == "Y":
    ymid_mm = req_offset
  elif req_axis == "Z":
    zmid_mm = req_offset

section_specs = [
    ("Right Plane", xmid_mm / 1000.0, 0.0, 0.0, "*Right", 4, f"X-Mid ({{xmid_mm:.1f}}mm)"),
    ("Top Plane", ymid_mm / 1000.0, 0.0, 0.0, "*Front", 1, f"Y-Mid ({{ymid_mm:.1f}}mm)"),
    ("Front Plane", zmid_mm / 1000.0, 0.0, 0.0, "*Top", 5, f"Z-Mid ({{zmid_mm:.1f}}mm)"),
]
sec_iso_tiles = []
sec_norm_tiles = []
v_mgr = doc.ModelViewManager
v_mgr = v_mgr() if callable(v_mgr) else v_mgr
if _keep_sim and v_mgr is not None:
  try:
    _amt = getattr(v_mgr, "ActivateModelTab", None)
    if callable(_amt):
      _amt()
  except Exception:
    pass
for plane_name, off_m, ang_x, ang_y, norm_name, norm_id, lbl in section_specs:
  try:
    _rsv = getattr(v_mgr, "RemoveSectionView", None)
    if callable(_rsv):
      _rsv()
  except Exception:
    pass
  try:
    doc.ClearSelection2(True)
    doc.Extension.SelectByID2(plane_name, "PLANE", 0, 0, 0, False, 0, None, 0)
    sv_data = v_mgr.CreateSectionViewData()
    sv_data.FirstOffset = float(off_m)
    sv_data.FirstRotationX = float(ang_x)
    sv_data.FirstRotationY = float(ang_y)
    sv_data.FirstReverseDirection = False
    sv_data.ShowSectionCap = True
    sv_data.KeepCapColor = True
    v_mgr.CreateSectionView(sv_data)
    doc.ClearSelection2(True)
  except Exception:
    pass
  try:
    doc.ShowNamedView2("*Isometric", 7)
    doc.ViewZoomtofit2()
    doc.GraphicsRedraw2()
    time.sleep(0.08)
  except Exception:
    pass
  sec_iso_tiles.append((lbl + " Iso Cutaway", capture_sw_window_pil()))
  try:
    doc.ShowNamedView2(norm_name, norm_id)
    doc.ViewZoomtofit2()
    doc.GraphicsRedraw2()
    time.sleep(0.08)
  except Exception:
    pass
  sec_norm_tiles.append((lbl + " Normal View", capture_sw_window_pil()))
  try:
    _rsv = getattr(v_mgr, "RemoveSectionView", None)
    if callable(_rsv):
      _rsv()
  except Exception:
    pass

sec_sheet = Image.new("RGB", (tile_w * 3, tile_h * 2), (245, 247, 250))
sec_draw = ImageDraw.Draw(sec_sheet)
for idx, (label, im_v) in enumerate(sec_iso_tiles + sec_norm_tiles):
  col = idx % 3
  row = idx // 3
  x0 = col * tile_w
  y0 = row * tile_h
  resized = im_v.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
  sec_sheet.paste(resized, (x0, y0))
  sec_draw.rectangle([x0 + 8, y0 + 8, x0 + 310, y0 + 34], fill=(20, 28, 40))
  sec_draw.text((x0 + 16, y0 + 14), label, fill=(255, 255, 255))
sec_sheet.save(r"{remote_section}", "PNG")

# Restore isometric framing and active FEA contour if present
try:
  apply_safe_iso_zoom(doc)
  if _keep_sim and "sw_navigate_viewport" in globals():
    sw_navigate_viewport(inspect_existing_studies=True, plot_options={{"re_activate": True}}, doc=doc, sw_app=sw_app)
  elif not _keep_sim and "ensure_active_cae_contour_visible" in globals():
    if ensure_active_cae_contour_visible(doc):
      time.sleep(0.20)
      capture_sw_window_pil().save(r"{remote_cae}", "PNG")
      _cae_saved = True
except Exception:
  pass

result = {{
    "remote_6angle": r"{remote_6angle}",
    "remote_section": r"{remote_section}",
    "remote_iso": r"{remote_iso}",
    "remote_cae": r"{remote_cae}" if _cae_saved else "",
    "stage_path": stage_path,
    "rendered_doc_title": _rendered_doc_title,
    "rendered_doc_path": _rendered_doc_path or stage_path,
    "cae_studies": list(globals().get("_LAST_CAE_STUDIES") or []),
}}
"""
    eff_timeout_s = _resolve_com_exec_timeout_s(
        timeout_s, default_s=DEFAULT_RENDER_TIMEOUT_S
    )
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "timeout_s": eff_timeout_s,
        },
        timeout_s=eff_timeout_s + 20.0,
    )
    res_r = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    rendered_doc_title = str(res_r.get("rendered_doc_title") or "").strip()
    rendered_doc_path = str(
        res_r.get("rendered_doc_path") or res_r.get("stage_path") or ""
    ).strip()
    if resp.get("status") != "ok":
      err_out: dict[str, Any] = {
          "status": resp.get("status", "error"),
          "multiview_6angle_png": "",
          "section_cuts_3plane_png": "",
          "section_cut_png": "",
          "iso_viewport_png": "",
          "cae_contour_png": "",
          "rendered_doc_title": rendered_doc_title,
          "rendered_doc_path": rendered_doc_path,
          "keep_simulation_plot": bool(keep_simulation_plot),
          "error": resp.get("error", ""),
      }
      _rem = resp.get("error_remediation")
      if _rem is None and resp.get("status") != "session_busy":
        _rem = classify_sw_com_error_remediation(
            str(resp.get("error") or ""),
            str(resp.get("traceback") or ""),
            resp.get("native_com_error")
            if isinstance(resp.get("native_com_error"), dict)
            else None,
        )
      if _rem is not None:
        err_out["error_remediation"] = _rem
      return copy_worker_diag_fields(resp, err_out)

    if res_r.get("stage_path"):
      self._record_saved_remote_cad_path(str(res_r["stage_path"]))
    if res_r.get("cae_studies"):
      self._merge_worker_cae_studies(res_r["cae_studies"])

    renders_dir = os.path.join(self.local_workspace_dir, "renders")
    local_6angle = os.path.join(
        renders_dir, f"{unique_tag}_multiview_6angle.png"
    )
    local_section = os.path.join(
        renders_dir, f"{unique_tag}_section_cuts_3plane.png"
    )
    local_iso = os.path.join(renders_dir, f"{unique_tag}_iso_viewport.png")
    local_cae = os.path.join(renders_dir, f"{unique_tag}_cae_contour.png")

    p6 = self.pull_remote_file(remote_6angle, local_6angle)
    ps = self.pull_remote_file(remote_section, local_section)
    pi = self.pull_remote_file(remote_iso, local_iso)
    for _pf_pull, _loc_p in (
        (p6, local_6angle),
        (ps, local_section),
        (pi, local_iso),
    ):
      if _pf_pull.get("status") == "ok":
        _ensure_png_file(_loc_p)
    cae_ok_path = ""
    if isinstance(res_r, dict) and res_r.get("remote_cae"):
      pc = self.pull_remote_file(remote_cae, local_cae)
      if pc.get("status") == "ok":
        _ensure_png_file(local_cae)
        cae_ok_path = local_cae
        self._last_cae_contour_png = local_cae
        self._cae_contour_png_history[safe_tag] = local_cae
        self._cycle_all_cae_contour_pngs[safe_tag] = local_cae
        try:
          import shutil as _sh_rip

          _sh_rip.copy2(
              local_cae, os.path.join(renders_dir, "latest_cae_contour.png")
          )
        except OSError:
          pass
    if p6.get("status") == "ok":
      try:
        import shutil as _sh_p6

        _sh_p6.copy2(
            local_6angle,
            os.path.join(renders_dir, "latest_multiview_6angle.png"),
        )
      except OSError:
        pass
    if ps.get("status") == "ok":
      try:
        import shutil as _sh_ps

        _sh_ps.copy2(
            local_section,
            os.path.join(renders_dir, "latest_section_cuts_3plane.png"),
        )
      except OSError:
        pass
    if pi.get("status") == "ok":
      self._last_viewport_png = local_iso

    sec_ok_path = local_section if ps.get("status") == "ok" else ""
    return copy_worker_diag_fields(
        resp,
        {
            "status": resp.get("status", "ok"),
            "multiview_6angle_png": (
                local_6angle if p6.get("status") == "ok" else ""
            ),
            "section_cuts_3plane_png": sec_ok_path,
            "section_cut_png": sec_ok_path,
            "iso_viewport_png": local_iso if pi.get("status") == "ok" else "",
            "cae_contour_png": cae_ok_path,
            "rendered_doc_title": rendered_doc_title,
            "rendered_doc_path": rendered_doc_path,
            "keep_simulation_plot": bool(keep_simulation_plot),
            "hint": (
                "Call view_file on multiview_6angle_png AND"
                " section_cuts_3plane_png to visually inspect external geometry"
                " and internal X/Y/Z cross-sections (or call"
                " sw_control_viewport to orbit, zoom, section, isolate bodies,"
                " or inspect simulation contour plots from any custom angle)."
            ),
            "error": resp.get("error", ""),
        },
    )

  # ============================================================================
  # Tool 8: sw_save_and_extract_dossier
  # ============================================================================

  def sw_save_and_extract_dossier(
      self,
      filename: str = "submission.SLDPRT",
      claimed_metrics_json: str = "{}",
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Saves the native `.SLDPRT`/`.SLDASM` (+ all referenced child parts/sub-assemblies) + `.STL` and extracts COM telemetry.

    Pulls the saved SOLIDWORKS binary (and any referenced child `.SLDPRT` /
    sub-`.SLDASM` files when saving an assembly) into `local_workspace_dir`,
    verifies the OLE2 / v4 stream container header (`>= 25 KB`), runs a B-Rep
    bore continuity & rebuild preflight check, and writes a complete
    `submission_sensor_telemetry.json` file for post-rollout grading.

    Args:
      filename: Output CAD filename (`"submission.SLDPRT"` or
        `"submission.SLDASM"`).
      claimed_metrics_json: Optional JSON dictionary of your final engineering
        metrics (`mass_g`, `von_mises_max_mpa`, `fos_min`, `disp_max_mm`).
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary with `native_binary_verified`, `preflight_passed`,
      `preflight_issues`, `local_cad_path`, `local_referenced_cad_paths`,
      `local_stl_path`, and unforgeable `com_sensor_telemetry`.
    """
    port = self.ensure_leased()
    raw_fn_clean = str(filename or "").strip()
    is_default_fn = raw_fn_clean.lower() in (
        "",
        "submission.sldprt",
        "submission.sldasm",
    )
    base_name = ntpath.basename(
        os.path.basename(raw_fn_clean or "submission.SLDPRT")
    )
    if not base_name.lower().endswith((".sldprt", ".sldasm")):
      base_name += ".SLDPRT"
    stem = os.path.splitext(base_name)[0]
    remote_cad = f"{self._remote_session_dir}\\{base_name}"
    remote_stl = f"{self._remote_session_dir}\\{stem}.STL"
    td_clean = str(target_doc or "").strip()
    td_snip = _build_target_doc_snippet(td_clean)

    code = f"""
import time
OUT_DIR = r"{self._remote_session_dir}"
SESSION_DIR = OUT_DIR
os.makedirs(OUT_DIR, exist_ok=True)
{_SW_BORE_OBSTRUCTION_HELPER_CODE}
{td_snip}doc = sw_app.ActiveDoc
_pref_asm = r"{self._last_saved_remote_asm_path}"
if not {bool(td_clean)!r} and {bool(is_default_fn)!r}:
  try:
    _dt0 = int(doc.GetType() if callable(getattr(doc, "GetType", None)) else getattr(doc, "GetType", 1)) if doc is not None else 1
    if doc is None or _dt0 != 2:
      _best_asm = ""
      if "sw_inspect_project_assembly_tree" in globals():
        _pt_save = sw_inspect_project_assembly_tree(OUT_DIR, sw_app=sw_app)
        _rasms = _pt_save.get("root_assemblies") or []
        if len(_rasms) == 1 and os.path.exists(_rasms[0]):
          _best_asm = _rasms[0]
      if not _best_asm and _pref_asm and os.path.exists(_pref_asm):
        _best_asm = _pref_asm
      if _best_asm:
        doc = sw_open_doc(_best_asm, sw_app=sw_app, silent=True)
  except Exception:
    pass
if doc is None:
  raise RuntimeError("No active SolidWorks document to save.")
try:
  if "blank_all_sketches" in globals():
    blank_all_sketches(doc)
except Exception:
  pass

dt_fn = doc.GetType
dtype = int(dt_fn() if callable(dt_fn) else dt_fn)
req_cad = r"{remote_cad}"
if dtype == 2 and req_cad.lower().endswith(".sldprt"):
  req_cad = os.path.splitext(req_cad)[0] + ".SLDASM"
elif dtype == 1 and req_cad.lower().endswith(".sldasm"):
  req_cad = os.path.splitext(req_cad)[0] + ".SLDPRT"

import shutil as _shutil
cur_p_fn = getattr(doc, "GetPathName", None)
cur_p = str(cur_p_fn() if callable(cur_p_fn) else (cur_p_fn or "")).strip()
_has_cwr_on_disk = any(
    _f.upper().endswith(".CWR") for _f in (os.listdir(OUT_DIR) if os.path.isdir(OUT_DIR) else [])
)
_active_st_cnt = 0
try:
  if "get_cosmosworks" in globals():
    _, _, _cw_chk = get_cosmosworks()
    _cw_ad_chk = getattr(_cw_chk, "ActiveDoc", None)
    _cw_sm_chk = getattr(_cw_ad_chk, "StudyManager", None) if _cw_ad_chk is not None else None
    if _cw_sm_chk is not None:
      _active_st_cnt = int(cw_get(_cw_sm_chk, "StudyCount") or 0)
except Exception:
  pass
if (
    not cur_p
    and os.path.isfile(req_cad)
    and _active_st_cnt == 0
    and (_has_cwr_on_disk or {bool(self._saved_cosmos_studies_snapshot)!r})
):
  try:
    sw_app.CloseAllDocuments(True)
    doc = sw_open_doc(req_cad, sw_app=sw_app, silent=True)
    saved_cad = req_cad
  except Exception:
    saved_cad = save_doc(doc, req_cad)
elif cur_p and os.path.normcase(os.path.abspath(cur_p)).startswith(os.path.normcase(os.path.abspath(OUT_DIR))):
  saved_cad = save_doc(doc, cur_p)
  if os.path.normcase(os.path.abspath(cur_p)) != os.path.normcase(os.path.abspath(req_cad)):
    try:
      _shutil.copy2(cur_p, req_cad)
    except Exception:
      pass
else:
  saved_cad = save_doc(doc, req_cad)

canon_cad = os.path.join(OUT_DIR, "submission" + (".SLDASM" if dtype == 2 else ".SLDPRT"))
if os.path.normcase(os.path.abspath(saved_cad)) != os.path.normcase(os.path.abspath(canon_cad)):
  try:
    _shutil.copy2(saved_cad, canon_cad)
  except Exception:
    pass

# Collect transitive referenced child .SLDPRT / sub-.SLDASM paths when saving an assembly
referenced_cad_files = []
if dtype == 2:
  _seen_refs = set([os.path.normcase(os.path.abspath(saved_cad))])
  _queue_refs = [saved_cad]
  while _queue_refs:
    _cur_parent = _queue_refs.pop(0)
    try:
      _rdeps = sw_app.GetDocumentDependencies2(_cur_parent, False, False, False)
      _rarr = list(_rdeps) if _rdeps else []
    except Exception:
      _rarr = []
    for _ri in range(0, len(_rarr) - 1, 2):
      _rp = str(_rarr[_ri + 1] or "").strip()
      if not _rp:
        continue
      if not os.path.isfile(_rp):
        _sib_rp = os.path.join(os.path.dirname(_cur_parent), os.path.basename(_rp))
        if os.path.isfile(_sib_rp):
          _rp = _sib_rp
      if os.path.isfile(_rp):
        _rnk = os.path.normcase(os.path.abspath(_rp))
        if _rnk not in _seen_refs:
          _seen_refs.add(_rnk)
          referenced_cad_files.append(os.path.abspath(_rp))
          if _rp.lower().endswith(".sldasm"):
            _queue_refs.append(os.path.abspath(_rp))
  try:
    for _cp_r in (doc.GetComponents(False) or []):
      _cpp = str(_cp_r.GetPathName() if callable(getattr(_cp_r, "GetPathName", None)) else (getattr(_cp_r, "GetPathName", "") or "")).strip()
      if _cpp and os.path.isfile(_cpp):
        _cnk = os.path.normcase(os.path.abspath(_cpp))
        if _cnk not in _seen_refs:
          _seen_refs.add(_cnk)
          referenced_cad_files.append(os.path.abspath(_cpp))
  except Exception:
    pass

# Sync any <stem>-*.CWR simulation database files across saved_cad, req_cad, and submission.SLDPRT/.SLDASM
try:
  _src_stem = os.path.splitext(os.path.basename(saved_cad))[0]
  _dst_stems = set([
      os.path.splitext(os.path.basename(req_cad))[0],
      os.path.splitext(os.path.basename(canon_cad))[0],
      _src_stem,
  ])
  for _fn_c in list(os.listdir(OUT_DIR)):
    if _fn_c.upper().endswith(".CWR") and "-" in _fn_c:
      _c_prefix, _c_suf = _fn_c.split("-", 1)
      _src_cwr = os.path.join(OUT_DIR, _fn_c)
      for _ds in _dst_stems:
        if _ds.lower() != _c_prefix.lower():
          _dst_cwr = os.path.join(OUT_DIR, f"{{_ds}}-{{_c_suf}}")
          if not os.path.exists(_dst_cwr) or os.path.getmtime(_src_cwr) > os.path.getmtime(_dst_cwr):
            _shutil.copy2(_src_cwr, _dst_cwr)
except Exception:
  pass

# Export STL copy without calling ForceRebuild3 or overwriting solved COSMOSWorks studies
stl_res = sw_export_stl(r"{remote_stl}", doc=doc, sw_app=sw_app)
ft_audit = sw_rebuild_and_audit_feature_tree(doc)
if isinstance(ft_audit, dict) and isinstance(ft_audit.get("features"), list):
  _skip_types = ("Folder", "Cabinet", "RefPlane", "OriginProfileFeature", "ProfileFeature", "MaterialFolder")
  ft_audit["features"] = [
      f for f in ft_audit["features"]
      if int(f.get("error_code") or 0) != 0
      or not any(st in str(f.get("type_name") or "") for st in _skip_types)
  ][:30]
mass_info = sw_inspect_mass_and_inertia(doc)
bbox_info = sw_get_exact_bounding_box(doc)
cyl_info = sw_inspect_cylindrical_bores_and_holes(doc)
if isinstance(cyl_info, dict):
  for _ck, _cv in list(cyl_info.items()):
    if isinstance(_cv, list) and len(_cv) > 16:
      cyl_info[_ck + "_total_count"] = len(_cv)
      cyl_info[_ck] = _cv[:16]
bore_continuity_audit = _audit_cylindrical_bores_detailed(doc)
brep_snap = snapshot_brep_state(doc) if "snapshot_brep_state" in globals() else {{}}
_live_study_names = []
_live_cosmos_study_names = []
_auto_study_pngs_b64 = {{}}
try:
  if "get_cosmosworks" in globals():
    import base64 as _b64_auto
    _, _, _cw_s = get_cosmosworks()
    _cw_adoc = getattr(_cw_s, "ActiveDoc", None)
    _cw_sm = getattr(_cw_adoc, "StudyManager", None) if _cw_adoc is not None else None
    if _cw_sm is not None:
      _n_st_live = _cw_study_count(_cw_sm) if "_cw_study_count" in globals() else int(cw_get(_cw_sm, "StudyCount") or 0)
      for _si in range(_n_st_live):
        _sobj = _u0(cw_get(_cw_sm, "GetStudy", _si))
        if _sobj is not None:
          _snm = str(cw_get(_sobj, "Name") or "").strip()
          if _snm:
            _live_study_names.append(_snm)
            _live_cosmos_study_names.append(_snm)
            try:
              _s_res = cw_get(_sobj, "Results")
              if _s_res is not None:
                _s_tp = int(cw_get(_sobj, "AnalysisType") or 0)
                _p_k = "thermal" if _s_tp == 3 else ("modal" if _s_tp == 1 else ("buckling" if _s_tp == 2 else "stress"))
                try:
                  cw_get(_cw_sm, "ActiveStudy", _si)
                except Exception:
                  pass
                if "_activate_and_record_cosmos_plot" in globals():
                  _activate_and_record_cosmos_plot(_sobj, _s_res, plot_kind=_p_k)
                doc.ShowNamedView2("*Isometric", 7)
                doc.ViewZoomtofit2()
                doc.GraphicsRedraw2()
                time.sleep(0.22)
                _raw_st_png = (
                    _capture_doc_png_bytes(doc)
                    if "_capture_doc_png_bytes" in globals()
                    else (capture_window_png_bytes(SW_HWND) if "capture_window_png_bytes" in globals() else b"")
                )
                if _raw_st_png and len(_raw_st_png) > 8000:
                  _auto_study_pngs_b64[_snm] = _b64_auto.b64encode(_raw_st_png).decode("ascii")
            except Exception:
              pass
except Exception:
  pass
try:
  for _fn_cwr_chk in sorted(os.listdir(OUT_DIR)):
    if _fn_cwr_chk.startswith("_archive") or not _fn_cwr_chk.upper().endswith(".CWR"):
      continue
    _stem_cwr = os.path.splitext(_fn_cwr_chk)[0]
    if "-" in _stem_cwr:
      _cwr_st_nm = _stem_cwr.split("-", 1)[1].strip()
      if _cwr_st_nm and _cwr_st_nm not in _live_cosmos_study_names:
        _live_cosmos_study_names.append(_cwr_st_nm)
      if _cwr_st_nm and _cwr_st_nm not in _live_study_names:
        _live_study_names.append(_cwr_st_nm)
except Exception:
  pass
try:
  _fs_live = sw_app.GetAddInObject("{{D08D09B9-5944-48DF-9269-936C312A2FEE}}")
  if _fs_live is not None:
    _fs_d_live = _fs_live.GetAPI().GetDocument(getattr(doc, "_oleobj_", getattr(doc, "_raw", doc)))
    _fs_pcol = getattr(_fs_d_live, "Projects", None)
    if _fs_pcol is not None:
      for _fp_it in _fs_pcol:
        _fp_nm = str(getattr(_fp_it, "ProjectName", "") or "").strip()
        if _fp_nm and _fp_nm not in _live_study_names:
          _live_study_names.append(_fp_nm)
except Exception:
  pass
_worker_cae_list = list(globals().get("_LAST_CAE_STUDIES") or [])
if _live_cosmos_study_names:
  _live_set = set(_live_cosmos_study_names)
  _worker_cae_list = [
      s for s in _worker_cae_list
      if isinstance(s, dict) and (
          str(s.get("study_name") or "").strip() in _live_set
          or int(s.get("study_type_enum") or 0) == 101
          or str(s.get("solver_backend") or "") == "native_flow_simulation_efdsolver"
      )
  ]
  if "_LAST_CAE_STUDIES" in globals() and isinstance(_LAST_CAE_STUDIES, list):
    _LAST_CAE_STUDIES[:] = _worker_cae_list
_cwr_files_out = []
_flowsim_files_out = []
_out_dir_pngs = []
_clean_cad_vp_b64 = ""
try:
  import base64 as _b64_clean
  # Switch back to clean Shaded-With-Edges Model tab so viewport.png never duplicates an active FEA contour plot!
  try:
    _mvm_cl = getattr(doc, "ModelViewManager", None)
    _mvm_cl = _mvm_cl() if callable(_mvm_cl) else _mvm_cl
    if _mvm_cl is not None:
      _mvm_cl.ActiveFeatureManagerTabIndex = 0
  except Exception:
    pass
  try:
    _cfg_names = doc.GetConfigurationNames() if hasattr(doc, "GetConfigurationNames") else ()
    if isinstance(_cfg_names, (list, tuple)) and "Default" in _cfg_names:
      doc.ShowConfiguration2("Default")
  except Exception:
    pass
  try:
    doc.ViewDisplayShadedWithEdges()
  except Exception:
    pass
  try:
    doc.ShowNamedView2("*Isometric", 7)
    doc.ViewZoomtofit2()
    doc.GraphicsRedraw2()
    time.sleep(0.18)
    _raw_cl_png = (
        _capture_doc_png_bytes(doc)
        if "_capture_doc_png_bytes" in globals()
        else (capture_window_png_bytes(SW_HWND) if "capture_window_png_bytes" in globals() else b"")
    )
    if _raw_cl_png and len(_raw_cl_png) > 8000:
      _clean_cad_vp_b64 = _b64_clean.b64encode(_raw_cl_png).decode("ascii")
  except Exception:
    pass
except Exception:
  pass
try:
  for _fn_cw in sorted(os.listdir(OUT_DIR)):
    if _fn_cw.startswith("_archive"):
      continue
    _fp_cw = os.path.join(OUT_DIR, _fn_cw)
    if _fn_cw.upper().endswith(".CWR") and os.path.isfile(_fp_cw):
      _cwr_files_out.append(_fp_cw)
    elif _fn_cw.lower().endswith("_project_folders.html") and os.path.isfile(_fp_cw):
      _flowsim_files_out.append({{"remote_path": _fp_cw, "rel_path": _fn_cw}})
    elif os.path.isdir(_fp_cw) and (_fn_cw.isdigit() or _fn_cw.lower() == "$rpr_data"):
      for _r_fs, _, _f_fs_list in os.walk(_fp_cw):
        for _f_fs in sorted(_f_fs_list):
          _full_fs = os.path.join(_r_fs, _f_fs)
          try:
            if os.path.isfile(_full_fs) and os.path.getsize(_full_fs) <= 40 * 1024 * 1024:
              _rel_fs = os.path.relpath(_full_fs, OUT_DIR).replace("\\\\", "/")
              _flowsim_files_out.append({{"remote_path": _full_fs, "rel_path": _rel_fs}})
          except Exception:
            pass
    elif _fn_cw.lower().endswith(".png") and os.path.isfile(_fp_cw):
      _out_dir_pngs.append(_fp_cw)
except Exception:
  pass
result = {{
    "doc_type": "assembly" if dtype == 2 else "part",
    "export": {{
        "saved_cad": saved_cad,
        "canon_cad": canon_cad,
        "referenced_cad_files": referenced_cad_files,
        "cwr_files": _cwr_files_out,
        "flowsim_files": _flowsim_files_out,
        "out_dir_pngs": _out_dir_pngs,
        "stl_export": stl_res,
    }},
    "feature_tree_audit": ft_audit,
    "mass_and_inertia": mass_info,
    "bounding_box": bbox_info,
    "cylindrical_bores_and_holes": cyl_info,
    "bore_continuity_audit": bore_continuity_audit,
    "brep_snapshot": brep_snap,
    "live_study_names": _live_study_names,
    "live_cosmos_study_names": _live_cosmos_study_names,
    "cae_studies": _worker_cae_list,
    "auto_study_pngs_b64": _auto_study_pngs_b64,
    "clean_cad_viewport_b64": _clean_cad_vp_b64,
}}
"""
    eff_timeout_s = _resolve_com_exec_timeout_s(
        timeout_s, default_s=DEFAULT_EXPORT_TIMEOUT_S
    )
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "timeout_s": eff_timeout_s,
        },
        timeout_s=eff_timeout_s + 20.0,
    )
    if resp.get("status") == "session_busy":
      return copy_worker_diag_fields(
          resp,
          {
              "status": "session_busy",
              "error": resp.get("error", ""),
          },
      )

    com_res = (
        resp.get("result", {}) if isinstance(resp.get("result"), dict) else {}
    )
    if isinstance(com_res, dict):
      live_cosmos_st_names = com_res.get("live_cosmos_study_names")
      if isinstance(live_cosmos_st_names, list) and live_cosmos_st_names:
        self._prune_cae_history_to_live_studies(live_cosmos_st_names)
      if isinstance(com_res.get("cae_studies"), list):
        self._merge_worker_cae_studies(com_res["cae_studies"])
      auto_st_map = com_res.pop("auto_study_pngs_b64", None)
      if isinstance(auto_st_map, dict) and auto_st_map:
        renders_dir = os.path.join(self.local_workspace_dir, "renders")
        os.makedirs(renders_dir, exist_ok=True)
        for s_nm, s_b64 in auto_st_map.items():
          if not s_b64:
            continue
          safe_snm = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(s_nm))
          dst_cae_p = os.path.join(renders_dir, f"{safe_snm}_cae_contour.png")
          try:
            raw_b = _ensure_png_bytes(
                _safe_b64decode(s_b64, context=f"CAE contour {s_nm}")
            )
            if len(raw_b) >= 4096:
              # Only overwrite if not already captured or older
              if str(
                  s_nm
              ) not in self._cycle_all_cae_contour_pngs or not os.path.isfile(
                  dst_cae_p
              ):
                with open(dst_cae_p, "wb") as apf:
                  apf.write(raw_b)
              self._cae_contour_png_history[str(s_nm)] = dst_cae_p
              self._cycle_all_cae_contour_pngs[str(s_nm)] = dst_cae_p
              if not self._last_cae_contour_png:
                self._last_cae_contour_png = dst_cae_p
                latest_cae_p = os.path.join(
                    renders_dir, "latest_cae_contour.png"
                )
                with open(latest_cae_p, "wb") as lpf:
                  lpf.write(raw_b)
          except Exception:  # pylint: disable=broad-exception-caught
            pass
      clean_vp_b64 = com_res.pop("clean_cad_viewport_b64", "")
      if clean_vp_b64:
        try:
          raw_cl_vp = _ensure_png_bytes(
              _safe_b64decode(clean_vp_b64, context="clean CAD viewport")
          )
          if len(raw_cl_vp) >= 4096:
            renders_dir = os.path.join(self.local_workspace_dir, "renders")
            os.makedirs(renders_dir, exist_ok=True)
            clean_vp_p = os.path.join(renders_dir, "clean_cad_viewport.png")
            with open(clean_vp_p, "wb") as cvpf:
              cvpf.write(raw_cl_vp)
            self._last_viewport_png = clean_vp_p
        except Exception:  # pylint: disable=broad-exception-caught
          pass
    export_info = com_res.get("export", {}) if isinstance(com_res, dict) else {}
    for rem_png in export_info.get("out_dir_pngs") or []:
      rem_png_s = str(rem_png or "").strip()
      if not rem_png_s:
        continue
      bname_png = ntpath.basename(rem_png_s)
      renders_dir = os.path.join(self.local_workspace_dir, "renders")
      os.makedirs(renders_dir, exist_ok=True)
      dst_rpng = os.path.join(renders_dir, bname_png)
      if not os.path.isfile(dst_rpng):
        p_png = self.pull_remote_file(rem_png_s, dst_rpng)
        if p_png.get("status") == "ok" and os.path.isfile(dst_rpng):
          low_bn = bname_png.lower()
          if any(
              k in low_bn
              for k in (
                  "cae",
                  "contour",
                  "stress",
                  "von_mises",
                  "thermal",
                  "modal",
                  "buckl",
                  "fatigue",
                  "ures",
                  "disp",
                  "flow",
                  "cfd",
                  "cht",
                  "temp",
                  "pressure",
                  "vel",
              )
          ):
            stem_k = os.path.splitext(bname_png)[0]
            self._cycle_all_cae_contour_pngs.setdefault(stem_k, dst_rpng)
            if not self._last_cae_contour_png:
              self._last_cae_contour_png = dst_rpng
    actual_remote_cad = str(export_info.get("saved_cad") or remote_cad)
    actual_base = ntpath.basename(actual_remote_cad)
    local_cad = os.path.join(self.local_workspace_dir, actual_base)
    local_stl = os.path.join(self.local_workspace_dir, f"{stem}.STL")
    cad_pull = self.pull_remote_file(actual_remote_cad, local_cad)
    stl_pull = self.pull_remote_file(remote_stl, local_stl)

    local_ref_paths: list[str] = []
    remote_cad_dir_norm = ntpath.normcase(ntpath.dirname(actual_remote_cad))
    for ref_rp in export_info.get("referenced_cad_files") or []:
      ref_rp_s = str(ref_rp or "").strip()
      if not ref_rp_s:
        continue
      ref_norm = ntpath.normcase(ref_rp_s)
      if remote_cad_dir_norm and ref_norm.startswith(
          remote_cad_dir_norm + "\\"
      ):
        rel_sub = ref_rp_s[
            len(ntpath.dirname(actual_remote_cad)) + 1 :
        ].replace("\\", "/")
        dst_lp = os.path.join(self.local_workspace_dir, rel_sub)
      else:
        dst_lp = os.path.join(
            self.local_workspace_dir, ntpath.basename(ref_rp_s)
        )
      pr = self.pull_remote_file(ref_rp_s, dst_lp)
      if pr.get("status") == "ok":
        local_ref_paths.append(dst_lp)
    if local_ref_paths:
      self._last_saved_local_ref_paths = list(local_ref_paths)

    local_cwr_paths: list[str] = []
    actual_stem_low = os.path.splitext(actual_base)[0].lower()
    raw_cwr_list = [
        str(c or "").strip()
        for c in export_info.get("cwr_files") or []
        if str(c or "").strip()
    ]
    has_stem_cwr = any(
        ntpath.basename(c).lower().startswith(actual_stem_low + "-")
        for c in raw_cwr_list
    )
    for cwr_rp_s in raw_cwr_list:
      cwr_bname = ntpath.basename(cwr_rp_s)
      if (
          has_stem_cwr
          and actual_stem_low != "submission"
          and cwr_bname.lower().startswith("submission-")
      ):
        continue
      dst_cwr = os.path.join(self.local_workspace_dir, cwr_bname)
      pcwr = self.pull_remote_file(cwr_rp_s, dst_cwr)
      if pcwr.get("status") == "ok" and os.path.isfile(dst_cwr):
        local_cwr_paths.append(dst_cwr)
    if local_cwr_paths:
      self._last_saved_local_cwr_paths = list(local_cwr_paths)

    local_flowsim_paths: list[str] = []
    for fs_item in export_info.get("flowsim_files") or []:
      if not isinstance(fs_item, dict):
        continue
      fs_rp = str(fs_item.get("remote_path") or "").strip()
      fs_rel = str(fs_item.get("rel_path") or "").replace("\\", "/").lstrip("/")
      if not fs_rp or not fs_rel or ".." in fs_rel.split("/"):
        continue
      dst_fs = os.path.join(self.local_workspace_dir, fs_rel)
      pfs = self.pull_remote_file(fs_rp, dst_fs)
      if pfs.get("status") == "ok" and os.path.isfile(dst_fs):
        local_flowsim_paths.append(dst_fs)
    if local_flowsim_paths:
      self._last_saved_local_flowsim_paths = list(local_flowsim_paths)

    is_valid_bin = False
    bin_reason = "CAD file not pulled"
    if cad_pull.get("status") == "ok" and os.path.isfile(local_cad):
      with open(local_cad, "rb") as bf:
        is_valid_bin, bin_reason = verify_native_solidworks_bytes(bf.read())
      if is_valid_bin:
        self._record_saved_remote_cad_path(actual_remote_cad)
        self._last_saved_local_cad_path = local_cad
    if is_valid_bin:
      self._cycle_saved_fresh = True
    if stl_pull.get("status") == "ok" and os.path.isfile(local_stl):
      self._last_saved_local_stl_path = local_stl

    try:
      claimed = json.loads(claimed_metrics_json or "{}")
    except json.JSONDecodeError:
      claimed = {"raw": claimed_metrics_json}
    if isinstance(claimed, dict) and claimed:
      self._builder_claimed_metrics.update(claimed)

    preflight_issues: list[str] = []
    if not is_valid_bin:
      preflight_issues.append(f"Binary verification failed: {bin_reason}")
    ft_dict = com_res.get("feature_tree_audit") or {}
    ft_err_cnt = _safe_int(
        ft_dict.get("rebuild_error_count", ft_dict.get("error_count", 0)), 0
    )
    if ft_err_cnt > 0:
      preflight_issues.append(
          f"FeatureManager tree has {ft_err_cnt} rebuild error(s): "
          f"{ft_dict.get('error_features', [])}"
      )
    obstructed_bores = (com_res.get("bore_continuity_audit") or {}).get(
        "obstructed_or_bisected_bores"
    ) or []
    for ob in obstructed_bores:
      preflight_issues.append(
          ob.get(
              "remediation", "Obstructed or bisected cylindrical bore detected."
          )
      )

    sensor_payload = {
        "saved_at_epoch_s": round(time.time(), 3),
        "remote_cad_path": actual_remote_cad,
        "local_cad_path": local_cad,
        "local_referenced_cad_paths": local_ref_paths,
        "local_cwr_paths": local_cwr_paths,
        "local_flowsim_paths": local_flowsim_paths,
        "local_stl_path": local_stl if stl_pull.get("status") == "ok" else "",
        "native_binary_verified": is_valid_bin,
        "native_binary_verification_detail": bin_reason,
        "native_binary_size_bytes": cad_pull.get("size_bytes", 0),
        "preflight_passed": len(preflight_issues) == 0,
        "preflight_issues": preflight_issues,
        "com_sensor_telemetry": com_res,
        "latest_material_telemetry": self._last_material_telemetry,
        "latest_cosmos_telemetry": self._last_cosmos_telemetry,
        "cosmos_studies_history": self._cosmos_studies_history,
        "builder_claimed_metrics": dict(self._builder_claimed_metrics),
    }
    telemetry_path = os.path.join(
        self.local_workspace_dir, "submission_sensor_telemetry.json"
    )
    with open(telemetry_path, "w", encoding="utf-8") as tf:
      json.dump(sensor_payload, tf, indent=2)

    return sensor_payload

  def ensure_saved_for_cycle_eval(self) -> dict[str, Any]:
    """Saves the active CAD document (if any) before releasing the worker slot.

    Called by the closed-loop evaluation harness at the end of a cycle before
    `close()` so that `extract_submission_dossier` always has an up-to-date
    `.SLDPRT`/`.SLDASM`, `.CWR` simulation database, and `.STL` mesh.

    Returns:
      Dictionary of paths and accumulated telemetry for dossier extraction.
    """
    # Only rescue ActiveDoc when a worker was actually leased during this cycle.
    # Never call ensure_leased() here if _leased_port is None, because ensure_leased()
    # runs CloseAllDocuments(True) + reopens the prior cycle's CAD file, which would
    # falsely stamp _cycle_saved_fresh = True on a cycle with zero SolidWorks work!
    leased_slot_snapshot = self._leased_slot
    leased_port_snapshot = self._leased_port
    if self._leased_port is not None:
      default_fn = (
          ntpath.basename(os.path.basename(self._last_saved_remote_cad_path))
          if self._last_saved_remote_cad_path
          else "submission.SLDPRT"
      )
      try:
        self.sw_save_and_extract_dossier(
            filename=default_fn,
            claimed_metrics_json=json.dumps(self._builder_claimed_metrics),
        )
      except Exception:  # pylint: disable=broad-exception-caught
        pass

    if not self._cosmos_studies_history and self._saved_cosmos_studies_snapshot:
      self._cosmos_studies_history = dict(self._saved_cosmos_studies_snapshot)
    if (
        not self._last_cosmos_telemetry
        and self._saved_cosmos_telemetry_snapshot
    ):
      self._last_cosmos_telemetry = dict(self._saved_cosmos_telemetry_snapshot)

    merged_claimed: dict[str, Any] = {}
    if isinstance(self._last_material_telemetry, dict):
      merged_claimed.update(self._last_material_telemetry)
    if isinstance(self._last_cosmos_telemetry, dict):
      merged_claimed.update(self._last_cosmos_telemetry)
    for st_name, st_dict in self._cosmos_studies_history.items():
      if isinstance(st_dict, dict):
        merged_claimed[f"study_{st_name}"] = st_dict
        for k in (
            "buckling_blf",
            "f1_hz",
            "t_max_c",
            "t_max_C",
            "t_j_max_c",
            "delta_p_kpa",
            "dp_kpa",
            "delta_t_die_c",
            "full_3d_navier_stokes_cht_solved",
        ):
          if st_dict.get(k) is not None:
            merged_claimed[k] = st_dict[k]
    if isinstance(self._builder_claimed_metrics, dict):
      merged_claimed.update(self._builder_claimed_metrics)

    best_cae_png = self._last_cae_contour_png
    if not best_cae_png and self._cycle_all_cae_contour_pngs:
      best_cae_png = next(
          iter(reversed(list(self._cycle_all_cae_contour_pngs.values()))), ""
      )
    return {
        "remote_cad_path": self._last_saved_remote_cad_path,
        "local_cad_path": self._last_saved_local_cad_path,
        "leased_slot_index": leased_slot_snapshot,
        "leased_port": leased_port_snapshot,
        "saved_fresh_in_cycle": bool(self._cycle_saved_fresh),
        "used_prior_cycle_fallback_cad": bool(
            self._last_saved_local_cad_path and not self._cycle_saved_fresh
        ),
        "local_referenced_cad_paths": list(self._last_saved_local_ref_paths),
        "local_cwr_paths": list(self._last_saved_local_cwr_paths),
        "local_flowsim_paths": list(self._last_saved_local_flowsim_paths),
        "local_stl_path": self._last_saved_local_stl_path,
        "viewport_png_path": self._last_viewport_png,
        "cae_contour_png_path": best_cae_png,
        "all_cae_contour_png_paths": dict(self._cycle_all_cae_contour_pngs),
        "builder_python_code": "\n\n# --- STEP ---\n".join(
            self._executed_code_history
        ),
        "stdout_log": "\n".join(self._stdout_history),
        "stderr_log": "\n".join(self._stderr_history),
        "builder_claimed_metrics": merged_claimed,
    }

  # ============================================================================
  # Tool 9: sw_optimize_parameters
  # ============================================================================

  def sw_optimize_parameters(
      self,
      parameter_updates_json: str = "",
      target_mass_g: float = 0.0,
      parameter_bounds_json: str = "",
      run_sensitivity: bool = False,
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Inspects, updates, or runs DOE sensitivity optimization on Part or Assembly CAD dimensions.

    When called with no arguments, enumerates all active sketch and feature
    parameters (`D1@Sketch1`, `D1@Boss-Extrude1`, or child component dimensions
    `<D1@Boss-Extrude1>@<PartStem>` on `.SLDASM` assemblies) in `mm` or `deg`
    via `sw_get_parameters(doc)`. When `parameter_updates_json` is provided
    (e.g. `{"D1@Boss-Extrude1": 14.0}` or `{"D1@Boss-Extrude1@LinkArm": 18.0}`),
    updates those dimensions in-place via `sw_set_parameters` without recreating
    features and returns the updated mass and rebuild status. When
    `run_sensitivity=True` or `target_mass_g > 0`, runs finite-difference mass
    sensitivity (`dmass_g_per_mm`) and greedy coordinate search
    (`run_parametric_design_study_optimization`).

    Args:
      parameter_updates_json: Optional JSON dict mapping parameter names
        (`"D1@Boss-Extrude1"` or `"D1@Boss-Extrude1@LinkArm"`) to new values
        (`mm` for linear, `deg` for angular).
      target_mass_g: Optional target mass in grams (`g`) for automatic dimension
        tuning.
      parameter_bounds_json: Optional JSON dict mapping parameter names to
        `[min_mm, max_mm]` bounds for DOE optimization.
      run_sensitivity: If True, computes finite-difference `dmass_g_per_mm`
        gradients across adjustable dimensions.
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary containing `parameters`, `update_result`, and/or
      `optimization_result`.
    """
    port = self.ensure_leased()
    if isinstance(parameter_updates_json, dict):
      parameter_updates_json = json.dumps(parameter_updates_json)
    else:
      parameter_updates_json = str(parameter_updates_json or "")
    if isinstance(parameter_bounds_json, dict):
      parameter_bounds_json = json.dumps(parameter_bounds_json)
    else:
      parameter_bounds_json = str(parameter_bounds_json or "")
    target_mass_g = _safe_float(target_mass_g, 0.0)
    td_snip = _build_target_doc_snippet(target_doc)

    code = f"""
import json as _json

{td_snip}doc = sw_app.ActiveDoc
if doc is None:
  raise RuntimeError("No active SolidWorks document for parameter inspection/optimization.")

upd_dict = _json.loads({parameter_updates_json!r}) if {parameter_updates_json!r}.strip() else {{}}
bnds_dict = _json.loads({parameter_bounds_json!r}) if {parameter_bounds_json!r}.strip() else None
tgt_m = float({target_mass_g})
do_sens = bool({run_sensitivity})

out = {{}}
if upd_dict:
  out["update_result"] = sw_set_parameters(doc, upd_dict, auto_rebuild=True)

if do_sens or tgt_m > 0.0 or bnds_dict:
  out["optimization_result"] = run_parametric_design_study_optimization(
      doc,
      parameter_bounds_mm=bnds_dict,
      target_mass_g=(tgt_m if tgt_m > 0.0 else None),
  )

out["parameters"] = sw_get_parameters(doc)
out["mass_and_inertia"] = sw_inspect_mass_and_inertia(doc)
if "sw_get_exact_bounding_box" in globals():
  try:
    out["bounding_box"] = sw_get_exact_bounding_box(doc)
  except Exception:
    pass
if upd_dict or tgt_m > 0.0:
  try:
    doc.GraphicsRedraw2()
  except Exception:
    pass
result = out
"""
    mutates_geom = bool(parameter_updates_json.strip() or target_mass_g > 0.0)
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "capture_viewport_png": mutates_geom,
        },
        timeout_s=_normalize_optional_timeout(timeout_s),
    )
    local_png_path = ""
    b64_png = resp.get("viewport_png_b64")
    if b64_png and mutates_geom:
      try:
        png_bytes = _safe_b64decode(
            b64_png, context="geometry mutation viewport"
        )
        if len(png_bytes) >= 1024:
          renders_dir = os.path.join(self.local_workspace_dir, "renders")
          os.makedirs(renders_dir, exist_ok=True)
          self._step_counter += 1
          local_png_path = os.path.join(
              renders_dir, f"param_step_{self._step_counter:02d}_viewport.png"
          )
          with open(local_png_path, "wb") as pf:
            pf.write(png_bytes)
          self._last_viewport_png = local_png_path
      except Exception:  # pylint: disable=broad-exception-caught
        local_png_path = ""
    res_inner = (
        resp.get("result", {}) if isinstance(resp.get("result"), dict) else {}
    )
    upd_res = (
        res_inner.get("update_result")
        if isinstance(res_inner.get("update_result"), dict)
        else {}
    )
    upd_status = str(upd_res.get("status") or "").strip()
    top_status = resp.get("status", "error")
    top_error = str(resp.get("error") or "")
    if top_status == "ok" and upd_status and upd_status != "ok":
      top_status = upd_status
      if not top_error:
        top_error = str(
            upd_res.get("error")
            or f"Parameter update finished with status {upd_status!r}."
        )
    out_opt: dict[str, Any] = {
        "status": top_status,
        "parameter_optimization": res_inner,
        "stdout": resp.get("stdout", ""),
        "error": top_error,
    }
    if local_png_path:
      out_opt["viewport_png"] = local_png_path
    return copy_worker_diag_fields(resp, out_opt)

  # ============================================================================
  # Tool 10: sw_drawing_and_bom
  # ============================================================================

  def sw_drawing_and_bom(
      self,
      filename: str = "drawing.SLDDRW",
      export_pdf: bool = True,
      export_dxf: bool = False,
      insert_bom: bool = True,
      insert_model_annotations: bool = True,
      sheet_width_mm: float = 420.0,
      sheet_height_mm: float = 297.0,
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Generates a 2D `.SLDDRW` engineering drawing with 3rd-angle views, BOM table, and PDF/DXF exports.

    Creates an ASME 3rd-angle orthographic + `*Isometric` multi-view sheet
    (`IDrawingDoc.Create3rdAngleViews2` + `CreateDrawViewFromModelView3`) from
    the active `.SLDPRT` or `.SLDASM` model, optionally imports 3D driving
    dimensions (`InsertModelAnnotations3`), inserts a live Bill of Materials
    table (`IView.InsertBomTable4` using dynamically discovered
    `bom-standard.sldbomtbt`), and pulls the `.SLDDRW`, `.PDF`, and optional
    `.DXF` files into `local_workspace_dir` while restoring the 3D model as
    `sw_app.ActiveDoc`.

    Args:
      filename: Output drawing filename (e.g. `"bracket_drawing.SLDDRW"`).
      export_pdf: Whether to export a vector `.PDF` drawing sheet.
      export_dxf: Whether to export a 2D `.DXF` sheet for laser/waterjet/CAD.
      insert_bom: Whether to insert a Bill of Materials (`IBomTableAnnotation`)
        and return extracted cell rows.
      insert_model_annotations: Whether to import driving model dimensions onto
        orthographic views.
      sheet_width_mm: Sheet width in `mm` (default `420.0` for ISO A3).
      sheet_height_mm: Sheet height in `mm` (default `297.0` for ISO A3).
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary containing `views`, `bom` (`inserted`, `rows`), and pulled
      local paths (`local_slddrw_path`, `local_pdf_path`, `local_dxf_path`).
    """
    port = self.ensure_leased()
    sheet_width_mm = _safe_float(sheet_width_mm, 420.0)
    sheet_height_mm = _safe_float(sheet_height_mm, 297.0)
    base_drw = ntpath.basename(
        os.path.basename(str(filename or "").strip() or "drawing.SLDDRW")
    )
    if not base_drw.lower().endswith(".slddrw"):
      base_drw = os.path.splitext(base_drw)[0] + ".SLDDRW"
    stem = os.path.splitext(base_drw)[0]
    remote_drw = f"{self._remote_session_dir}\\{base_drw}"
    remote_pdf = f"{self._remote_session_dir}\\{stem}.PDF" if export_pdf else ""
    remote_dxf = f"{self._remote_session_dir}\\{stem}.DXF" if export_dxf else ""
    td_snip = _build_target_doc_snippet(target_doc)

    code = f"""
OUT_DIR = r"{self._remote_session_dir}"
SESSION_DIR = OUT_DIR
os.makedirs(OUT_DIR, exist_ok=True)
{td_snip}doc = sw_app.ActiveDoc
if doc is None:
  raise RuntimeError("No active 3D Part or Assembly open to generate a 2D drawing.")
dt_fn = getattr(doc, "GetType", None)
dtype = int(dt_fn() if callable(dt_fn) else (dt_fn or 1))
cur_p_fn = getattr(doc, "GetPathName", None)
cur_p = str(cur_p_fn() if callable(cur_p_fn) else (cur_p_fn or "")).strip()
if not cur_p or not os.path.isfile(cur_p):
  ext_sfx = ".SLDASM" if dtype == 2 else ".SLDPRT"
  cur_p = os.path.join(OUT_DIR, {stem!r} + "_model" + ext_sfx)
  sw_save_doc(cur_p, doc=doc, sw_app=sw_app)
else:
  try:
    doc.Save3(5 if dtype == 2 else 1, 0, 0)
  except Exception:
    pass
drw_res = sw_create_drawing_views_and_bom(
    model_path=cur_p,
    out_drw_path=r"{remote_drw}",
    out_pdf_path=r"{remote_pdf}",
    out_dxf_path=r"{remote_dxf}",
    insert_bom=bool({bool(insert_bom)!r}),
    insert_model_annotations=bool({bool(insert_model_annotations)!r}),
    sheet_width_mm=float({float(sheet_width_mm)}),
    sheet_height_mm=float({float(sheet_height_mm)}),
    keep_drawing_active=False,
    doc=doc,
    sw_app=sw_app,
)
result = drw_res
"""
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
        },
        timeout_s=_normalize_optional_timeout(timeout_s),
    )
    if resp.get("status") == "session_busy":
      return copy_worker_diag_fields(
          resp,
          {
              "status": "session_busy",
              "drawing_result": {},
              "local_slddrw_path": "",
              "local_pdf_path": "",
              "local_dxf_path": "",
              "stdout": resp.get("stdout", ""),
              "error": resp.get("error", ""),
          },
      )
    drw_info = (
        resp.get("result") if isinstance(resp.get("result"), dict) else {}
    )
    local_drw = os.path.join(self.local_workspace_dir, base_drw)
    p_drw = self.pull_remote_file(remote_drw, local_drw)
    local_pdf = ""
    if remote_pdf:
      cand_pdf = os.path.join(self.local_workspace_dir, f"{stem}.PDF")
      p_pdf = self.pull_remote_file(remote_pdf, cand_pdf)
      if p_pdf.get("status") == "ok":
        local_pdf = cand_pdf
    local_dxf = ""
    if remote_dxf:
      cand_dxf = os.path.join(self.local_workspace_dir, f"{stem}.DXF")
      p_dxf = self.pull_remote_file(remote_dxf, cand_dxf)
      if p_dxf.get("status") == "ok":
        local_dxf = cand_dxf
    return copy_worker_diag_fields(
        resp,
        {
            "status": resp.get("status", "error"),
            "drawing_result": drw_info,
            "local_slddrw_path": (
                local_drw if p_drw.get("status") == "ok" else ""
            ),
            "local_pdf_path": local_pdf,
            "local_dxf_path": local_dxf,
            "stdout": resp.get("stdout", ""),
            "error": resp.get("error", ""),
        },
    )

  # ============================================================================
  # Tool 11: sw_assembly_motion_and_kinematics
  # ============================================================================

  def sw_assembly_motion_and_kinematics(
      self,
      study_name: str = "",
      study_type: str = "animation",
      duration_s: float = 1.0,
      n_samples: int = 5,
      crank_comp_name: str = "",
      sweep_deg: float = 360.0,
      axis_origin_mm: Sequence[float] = (0.0, 0.0, 0.0),
      axis_dir: Sequence[float] = (0.0, 0.0, 1.0),
      follower_comp_name: str = "",
      follower_max_lift_mm: float = 4.0,
      check_interference: bool = True,
      motion_features_json: str = "",
      allow_animation_fallback: bool = False,
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs SOLIDWORKS Motion Study (`IMotionStudyManager`, `IMotionStudy`, `IMotionStudyResults`), DOF, and dynamic clash sweeps.

    Dynamically checks client Motion Study entitlements (`Animation` and `Basic
    Motion` in Core CAD; `Motion Analysis` via `SolidWorks.Motion` add-in +
    `cae_cosmosmotion` / `swofficepremium` / Simulation), auto-loads the Motion
    add-in when `study_type="motion_analysis"` (`swMotionStudyTypeAnalysis =
    4`),
    optionally inserts motors/springs/contacts/forces (`motion_features_json`),
    evaluates component pose timelines and interference volumes across
    `n_samples` steps (`sw_run_motion_study`), audits assembly DOF & mate health
    (`audit_assembly_kinematics_and_clashes`), and performs a
    rotational/follower
    kinematic articulation sweep (`sw_kinematic_sweep_and_clash_audit`) with
    fixed-camera OpenGL keyframe capture (`dynamic_sim.gif` /
    `kinematic_frames_b64`).

    Args:
      study_name: Optional Motion Study tab name (`""` uses/creates default).
      study_type: `"animation"`, `"basic_motion"`, or `"motion_analysis"`.
      duration_s: Motion timeline duration in seconds.
      n_samples: Number of time steps to sample for poses and clash detection.
      crank_comp_name: Optional assembly component name to rotate directly over
        `sweep_deg` for kinematic envelope clash auditing (auto-detects moving
        arm/rotor component when omitted).
      sweep_deg: Total rotation angle in degrees (e.g. `90.0` for a 0-90 deg
        hinge).
      axis_origin_mm: Optional `[x, y, z]` rotation axis origin in mm
        (auto-detects revolute pin/bore axis when left at `(0, 0, 0)`).
      axis_dir: Optional `[dx, dy, dz]` rotation axis vector (auto-detects
        revolute pin/bore axis when left at `(0, 0, 1)`).
      follower_comp_name: Optional translating cam-follower / detent plunger
        component name (auto-detected when omitted).
      follower_max_lift_mm: Max follower cam-lift search range in mm (default
        `4.0`).
      check_interference: Whether to run `IInterferenceDetectionMgr` at each
        sampled time step.
      motion_features_json: Optional JSON array of Motion Study feature specs
        (e.g. `'[{"type": "rotary_motor"|"spring"|"contact"|"gravity"|"force",
        "properties": {...}}]'`).
      allow_animation_fallback: If False (default), returns verbatim
        `IMotionStudy.SetStudyType` failure status when
        `study_type="motion_analysis"` is unavailable instead of silently
        downgrading to `"animation"`.
      target_doc: Optional open/sibling assembly title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary with `motion_study`, `dof_and_mate_audit`,
      `crank_sweep_audit`, and dynamic `capability_status` / `api_failure`.
    """
    port = self.ensure_leased()
    study_name = str(study_name or "")
    study_type = str(study_type or "animation")
    duration_s = _safe_float(duration_s, 1.0)
    n_samples = max(1, _safe_int(n_samples, 5))
    crank_comp_name = str(crank_comp_name or "")
    sweep_deg = _safe_float(sweep_deg, 360.0)
    follower_comp_name = str(follower_comp_name or "")
    follower_max_lift_mm = _safe_float(follower_max_lift_mm, 4.0)
    if isinstance(motion_features_json, (list, tuple, dict)):
      motion_features_json = json.dumps(motion_features_json)
    else:
      motion_features_json = str(motion_features_json or "")
    td_snip = _build_target_doc_snippet(target_doc)
    ax_orig_list = _parse_vec3_floats(axis_origin_mm, (0.0, 0.0, 0.0))
    ax_dir_list = _parse_vec3_floats(axis_dir, (0.0, 0.0, 1.0))
    code = f"""
{td_snip}doc = sw_app.ActiveDoc
if doc is None:
  raise RuntimeError("No active SOLIDWORKS document for Motion / Kinematics analysis.")
try:
  _mvm_m = getattr(doc, "ModelViewManager", None)
  if callable(_mvm_m) and type(_mvm_m).__name__ != "CDispatch":
    _mvm_m = _mvm_m()
  if _mvm_m is not None and hasattr(_mvm_m, "ActivateModelTab"):
    _mvm_m.ActivateModelTab()
except Exception:
  pass
dof_audit = None
dt_fn = getattr(doc, "GetType", None)
dtype = int(dt_fn() if callable(dt_fn) else (dt_fn or 1))
if dtype == 2:
  if "audit_assembly_kinematics_and_clashes" in globals():
    try:
      dof_audit = audit_assembly_kinematics_and_clashes(doc)
    except Exception as _da_e:
      dof_audit = sw_audit_assembly_kinematics_and_clashes(asm_doc=doc, sw_app=sw_app)
  else:
    dof_audit = sw_audit_assembly_kinematics_and_clashes(asm_doc=doc, sw_app=sw_app)
sweep_audit = None
crank_nm = {crank_comp_name!r}.strip()
eff_sweep_deg = float({float(sweep_deg)})
if not crank_nm and abs(eff_sweep_deg - 360.0) < 1e-3 and dtype == 2:
  try:
    for _cp_chk in (doc.GetComponents(False) or []):
      _cn_chk = str(getattr(_cp_chk, "Name2", "") or "").lower()
      if any(_k in _cn_chk for _k in ("arm", "hinge", "detent", "plunger", "clevis")):
        eff_sweep_deg = 90.0
        break
  except Exception:
    pass
if dtype == 2 and "sw_kinematic_sweep_and_clash_audit" in globals():
  try:
    sweep_audit = sw_kinematic_sweep_and_clash_audit(
        crank_comp_name=crank_nm,
        sweep_deg=eff_sweep_deg,
        num_steps=max(5, int({int(n_samples)})),
        axis_origin_mm={ax_orig_list!r},
        axis_dir={ax_dir_list!r},
        follower_comp_name={follower_comp_name!r},
        follower_max_lift_mm=float({float(follower_max_lift_mm)}),
        capture_keyframes=True,
        asm_doc=doc,
        sw_app=sw_app,
    )
  except Exception as _swp_e:
    sweep_audit = {{"warning": str(_swp_e)}}
motion_res = sw_run_motion_study(
    study_name={study_name!r},
    study_type={study_type!r},
    duration_s=float({float(duration_s)}),
    n_samples=int({int(n_samples)}),
    check_interference=bool({bool(check_interference)!r}),
    motion_features_spec={motion_features_json!r},
    allow_animation_fallback=bool({bool(allow_animation_fallback)!r}),
    doc=doc,
    sw_app=sw_app,
)
try:
  _mvm_m2 = getattr(doc, "ModelViewManager", None)
  if callable(_mvm_m2) and type(_mvm_m2).__name__ != "CDispatch":
    _mvm_m2 = _mvm_m2()
  if _mvm_m2 is not None and hasattr(_mvm_m2, "ActivateModelTab"):
    _mvm_m2.ActivateModelTab()
except Exception:
  pass
result = {{
    "motion_study": motion_res,
    "dof_and_mate_audit": dof_audit,
    "crank_sweep_audit": sweep_audit,
}}
"""
    eff_timeout_s = _normalize_optional_timeout(timeout_s)
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "timeout_s": eff_timeout_s,
        },
        timeout_s=(None if eff_timeout_s is None else (eff_timeout_s + 20.0)),
    )
    self._executed_code_history.append(
        "# sw_assembly_motion_and_kinematics\n" + code
    )
    kin_res = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    ms_dict = (
        kin_res.get("motion_study")
        if isinstance(kin_res.get("motion_study"), dict)
        else {}
    )
    swp_dict = (
        kin_res.get("crank_sweep_audit")
        if isinstance(kin_res.get("crank_sweep_audit"), dict)
        else {}
    )
    out_status = resp.get("status", "error")
    out_err = resp.get("error", "")
    if swp_dict:
      self._builder_claimed_metrics["crank_sweep_audit"] = dict(swp_dict)
    if ms_dict:
      if swp_dict.get("kinematic_frames_b64") and not ms_dict.get(
          "kinematic_frames_b64"
      ):
        ms_dict["kinematic_frames_b64"] = swp_dict["kinematic_frames_b64"]
      self._builder_claimed_metrics["motion_study"] = dict(ms_dict)
      if ms_dict.get("ok") is False:
        out_status = (
            "capability_unavailable"
            if ms_dict.get("requested_type_entitled") is False
            else "error"
        )
        if not out_err and ms_dict.get("error"):
          out_err = str(ms_dict["error"])
    # Strip raw base64 PNG strings from the tool response returned to the LLM context
    # while keeping them in self._builder_claimed_metrics for dossier extraction.
    for _d_clean in (kin_res, ms_dict, swp_dict):
      if isinstance(_d_clean, dict) and "kinematic_frames_b64" in _d_clean:
        _kf_raw = _d_clean.pop("kinematic_frames_b64", None) or []
        _d_clean["captured_keyframes_count"] = len(_kf_raw)
        _d_clean["captured_keyframes_meta"] = [
            {k: v for k, v in _f.items() if k != "png_b64"}
            for _f in _kf_raw
            if isinstance(_f, dict)
        ]
    out_payload: dict[str, Any] = {
        "status": out_status,
        "kinematics_result": kin_res,
        "stdout": resp.get("stdout", ""),
        "error": out_err,
    }
    if ms_dict.get("api_failure"):
      out_payload["api_failure"] = ms_dict["api_failure"]
    if ms_dict.get("capability_status"):
      out_payload["capability_status"] = ms_dict["capability_status"]
    return copy_worker_diag_fields(resp, out_payload)

  # ============================================================================
  # Tool 12: sw_addin_and_entitlement_audit
  # ============================================================================

  def sw_addin_and_entitlement_audit(
      self,
      probe_study_creation: bool = False,
      run_dimxpert: bool = False,
      run_sustainability: bool = False,
      ray_origins_mm_json: str = "",
      ray_directions_json: str = "",
      ray_radius_mm: float = 0.1,
      include_api_docs_catalog: bool = False,
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Audits client SOLIDWORKS version, FlexNet licenses, add-ins, DimXpert GD&T, Sustainability & Ray-Casting on Parts & Assemblies.

    Dynamically inspects the client machine's installed SOLIDWORKS release
    (`2024`, `2025`, etc.), registered COM TypeLibs (`HKCR\\TypeLib`), add-in
    DLLs (`cosworks.dll`, `flowsimulation`, `swmotion`, `pdmworks`, etc.), and
    live FlexNet license entitlements (`lmutil lmstat -a`: `solidworks`,
    `swofficepremium`, `cae_cwstd`, `cae_cwpro`, `cae_cwadvpro`,
    `cae_cosmosmotion`, `cfd_flow`) without any hardcoded assumptions. Also
    optionally runs on the active 3D Part or Assembly document:
    - Live `CreateNewStudy3` solver tier probe (`probe_study_creation=True`),
    - ASME Y14.5 / ISO 1101 MBD 3D GD&T auto-dimensioning (`run_dimxpert=True`),
    - SOLIDWORKS Sustainability environmental LCA (`run_sustainability=True`),
    - 3D B-Rep `RayIntersections` line-of-sight / wall-thickness ray-casting
      (`ray_origins_mm_json`, `ray_directions_json`; on assemblies, transforms
      rays via `IMathTransform.Inverse()` onto each child `IPartDoc` and returns
      world-space hits sorted by distance with `component_name`).

    Args:
      probe_study_creation: If True and a document is open, probes actual
        `ICWStudyManager.CreateNewStudy3` creation across `Static`, `Frequency`,
        `Buckling`, `Thermal`, `Nonlinear`, and `Topology`.
      run_dimxpert: If True, applies `IDimXpertManager` `AutoDimensionScheme`
        and returns extracted GD&T features and annotations.
      run_sustainability: If True, queries
        `IModelDocExtension.GetSustainability` lifecycle environmental impact
        (or reports dynamic license/MSI status).
      ray_origins_mm_json: Optional JSON list of `[x_mm, y_mm, z_mm]` ray
        origins for `IModelDoc2.RayIntersections` (e.g. `"[[0, 0, -50]]"`).
      ray_directions_json: Optional JSON list of `[dx, dy, dz]` ray direction
        vectors matching `ray_origins_mm_json` (e.g. `"[[0, 0, 1]]"`).
      ray_radius_mm: Cylinder radius (`mm`) for ray hit testing.
      include_api_docs_catalog: If True, includes the full 22-book official
        SOLIDWORKS API Help & code pointer catalog.
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` uses
        bounded default `DEFAULT_AUDIT_TIMEOUT_S` /
        `DEFAULT_AUDIT_ACTIVE_DOC_TIMEOUT_S`).

    Returns:
      Dictionary containing `client_capabilities` (installation, TypeLibs,
      FlexNet features, per-module `AVAILABLE_AND_ENTITLED` / `UNLICENSED` /
      `NOT_INSTALLED` classification) plus requested `dimxpert`,
      `sustainability`, and `ray_intersections` outputs.
    """
    ray_radius_mm = _safe_float(ray_radius_mm, 0.1)
    if isinstance(ray_origins_mm_json, (list, tuple)):
      ray_origins_mm_json = json.dumps(ray_origins_mm_json)
    else:
      ray_origins_mm_json = str(ray_origins_mm_json or "")
    if isinstance(ray_directions_json, (list, tuple)):
      ray_directions_json = json.dumps(ray_directions_json)
    else:
      ray_directions_json = str(ray_directions_json or "")
    has_active_doc_actions = bool(
        probe_study_creation
        or run_dimxpert
        or run_sustainability
        or (ray_origins_mm_json.strip() and ray_directions_json.strip())
    )
    td_snip = _build_target_doc_snippet(target_doc)
    flexnet_snippet = _build_bounded_flexnet_snippet(
        DEFAULT_FLEXNET_PROBE_TIMEOUT_S
    )

    code = f"""
import json as _json
{flexnet_snippet}
{td_snip}doc = sw_app.ActiveDoc if sw_app is not None else None
caps = _call_client_caps_bounded(
    sw_app=sw_app,
    probe_flexnet=True,
    auto_load_simulation=bool({bool(probe_study_creation)!r}),
    probe_study_creation=bool({bool(probe_study_creation)!r}),
    include_api_docs_catalog=bool({bool(include_api_docs_catalog)!r}),
    skip_com_bind=bool({not has_active_doc_actions!r}),
)
out = {{"client_capabilities": caps}}
if bool({bool(run_dimxpert)!r}):
  out["dimxpert"] = sw_dimxpert_auto_dimension_and_audit(doc=doc, sw_app=sw_app)
if bool({bool(run_sustainability)!r}):
  out["sustainability"] = sw_run_sustainability_audit(doc=doc, sw_app=sw_app)
r_orig_s = {ray_origins_mm_json!r}.strip()
r_dirs_s = {ray_directions_json!r}.strip()
if r_orig_s and r_dirs_s:
  r_orig = _json.loads(r_orig_s)
  r_dirs = _json.loads(r_dirs_s)
  out["ray_intersections"] = sw_cast_rays(
      origins_mm=r_orig,
      directions=r_dirs,
      radius_mm=float({float(ray_radius_mm)}),
      doc=doc,
      sw_app=sw_app,
  )
result = out
"""
    eff_timeout_s = _normalize_optional_timeout(timeout_s)
    if eff_timeout_s is None:
      eff_timeout_s = (
          DEFAULT_AUDIT_ACTIVE_DOC_TIMEOUT_S
          if has_active_doc_actions
          else DEFAULT_AUDIT_TIMEOUT_S
      )
    raw_exec_fn = getattr(self, "_raw_worker_exec", None)
    if not has_active_doc_actions and callable(raw_exec_fn):
      resp = raw_exec_fn(
          code,
          preload_sw_helpers=False,
          timeout_s=eff_timeout_s,
          allow_no_sw=True,
          no_kill_on_timeout=True,
          bind_existing_if_open=False,
          bypass_com_queue=True,
      )
    else:
      port = self.ensure_leased(
          lease_timeout_s=30.0 if has_active_doc_actions else 15.0
      )
      exec_req: dict[str, Any] = {
          "python_code": code,
          "close_all_before": False,
          "preload_sw_helpers": bool(has_active_doc_actions),
          "allow_no_sw": not has_active_doc_actions,
          "bind_existing_if_open": bool(has_active_doc_actions),
          "no_kill_on_timeout": True,
      }
      if not has_active_doc_actions:
        exec_req["bypass_com_queue"] = True
      resp = self._http_post_json(
          port,
          "/exec",
          exec_req,
          timeout_s=eff_timeout_s,
      )
    res_dict = (
        resp.get("result") if isinstance(resp.get("result"), dict) else {}
    )
    if isinstance(res_dict.get("client_capabilities"), dict):
      self._cached_client_capabilities = dict(res_dict["client_capabilities"])
    inst_info = (
        (res_dict.get("client_capabilities") or {}).get("installation")
    ) or {}
    if isinstance(inst_info, dict) and inst_info.get("revision"):
      self._sw_revision = str(inst_info["revision"])
    audit_out: dict[str, Any] = {
        "status": resp.get("status", "error"),
        "entitlement_and_audit": res_dict,
        "stdout": resp.get("stdout", ""),
        "error": resp.get("error", ""),
    }
    for passthrough_key in (
        "ok",
        "needs_ssh_reconnect",
        "uplink_disconnected",
        "windows_reconnect_command",
        "remediation",
    ):
      if passthrough_key in resp and passthrough_key not in audit_out:
        audit_out[passthrough_key] = resp[passthrough_key]
    if resp.get("non_destructive_timeout"):
      audit_out["non_destructive_timeout"] = True
      audit_out["user_session_preserved"] = True
    return copy_worker_diag_fields(resp, audit_out)

  # ============================================================================
  # Tool 13: sw_control_viewport
  # ============================================================================

  def sw_control_viewport(
      self,
      tag: str = "view",
      named_view: str = "",
      rotate_xy_deg: str = "",
      rotate_point_mm: str = "",
      roll_deg: float = 0.0,
      pan_xy_mm: str = "",
      zoom_factor: float = 0.0,
      zoom_box_mm: str = "",
      zoom_to_fit: bool = False,
      zoom_to_selection: bool = False,
      display_mode: str = "",
      section_plane: str = "",
      section_offset_mm: float = 0.0,
      section_rot_xy_deg: str = "",
      section_reverse: bool = False,
      clear_section: bool = False,
      visibility_json: str = "",
      activate_model_tab: bool = False,
      study_name: str = "",
      plot_name: str = "",
      create_plot_json: str = "",
      plot_options_json: str = "",
      target_doc: str = "",
      exploded_view: bool | None = None,
      section_exclude_components_json: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Controls the live SOLIDWORKS viewport, camera, section cuts, component visibility, and COSMOSWorks plots, capturing a PNG.

    Args:
      tag: Filename label for the captured PNG.
      named_view: Standard view (`"front"`, `"back"`, `"left"`, `"right"`,
        `"top"`, `"bottom"`, `"isometric"`, `"trimetric"`, `"dimetric"`,
        `"normal_to"`).
      rotate_xy_deg: `"rx_deg,ry_deg"` screen-space camera orbit.
      rotate_point_mm: `"x,y,z"` 3D orbit pivot in mm.
      roll_deg: Camera roll angle in degrees.
      pan_xy_mm: `"dx,dy"` camera pan in mm.
      zoom_factor: Zoom multiplier (e.g. `2.0`, `0.5`).
      zoom_box_mm: `"x1,y1,z1,x2,y2,z2"` 3D zoom box in mm.
      zoom_to_fit: Call `ViewZoomtofit2()`.
      zoom_to_selection: Call `ViewZoomToSelection()`.
      display_mode: `"shaded_with_edges"`, `"shaded"`, `"hidden_lines_grayed"`,
        `"hidden_lines_removed"`, or `"wireframe"`.
      section_plane: `"X"`, `"Y"`, `"Z"`, `"Front Plane"`, `"Top Plane"`, or
        `"Right Plane"`.
      section_offset_mm: Section plane offset in mm.
      section_rot_xy_deg: `"rot_x_deg,rot_y_deg"` section tilt angles.
      section_reverse: Flip section cut direction.
      clear_section: Remove active section view.
      visibility_json: JSON object (`hide_bodies`, `show_bodies`,
        `hide_components`, `show_components`, `isolate_components`,
        `exit_isolate`, `transparent_components`).
      activate_model_tab: Exit active simulation plot back to 3D CAD tab.
      study_name: COSMOSWorks study name to activate.
      plot_name: Existing COSMOSWorks plot name (e.g. `"Stress1"`).
      create_plot_json: JSON for `ICWResults.CreatePlot` (e.g.
        `'{"result_type":"stress","component":"von_mises","units":"mpa"}'`).
      plot_options_json: JSON for `ICWPlot` options (`show_deformed`,
        `deform_scale`, `iso_clip_value`, `hide_loads_and_fixtures`).
      target_doc: Open document title/filename to activate without closing tabs.
      exploded_view: Toggle `.SLDASM` exploded view.
      section_exclude_components_json: JSON array of component names kept uncut
        in section views.
      timeout_s: Execution timeout in seconds.

    Returns:
      Dict with `viewport_png`, `camera`, `active_doc`, `open_documents`,
      `simulation`, `section`, `visibility`, and `actions_applied`.
    """
    port = self.ensure_leased()
    tag = str(tag or "view")
    self._step_counter += 1
    safe_tag = (
        "".join(c if (c.isalnum() or c in ("_", "-")) else "_" for c in tag)
        or "view"
    )
    png_stem = f"{safe_tag}_{self._step_counter:02d}"
    inspect_existing = bool(self._cosmos_studies_history)

    def _decode_opt_json(raw_val: Any) -> dict[str, Any] | None:
      if isinstance(raw_val, dict):
        return dict(raw_val)
      s = str(raw_val or "").strip()
      if not s:
        return None
      parsed = json.loads(s)
      return dict(parsed) if isinstance(parsed, dict) else None

    def _decode_opt_list(raw_val: Any) -> list[str] | None:
      if isinstance(raw_val, (list, tuple)):
        return [str(x) for x in raw_val if str(x).strip()]
      s = str(raw_val or "").strip()
      if not s:
        return None
      if s.startswith("["):
        parsed = json.loads(s)
        if isinstance(parsed, list):
          return [str(x) for x in parsed if str(x).strip()]
      return [p.strip() for p in s.split(",") if p.strip()]

    try:
      vis_dict = _decode_opt_json(visibility_json)
      cplot_dict = _decode_opt_json(create_plot_json)
      popts_dict = _decode_opt_json(plot_options_json)
      sec_excl_list = _decode_opt_list(section_exclude_components_json)
    except Exception as parse_exc:  # pylint: disable=broad-exception-caught
      return {
          "status": "error",
          "error": f"Invalid JSON argument in sw_control_viewport: {parse_exc}",
      }

    nav_kwargs = {
        "target_doc": str(target_doc or ""),
        "named_view": str(named_view or ""),
        "rotate_xy_deg": str(rotate_xy_deg or ""),
        "rotate_point_mm": str(rotate_point_mm or ""),
        "roll_deg": _safe_float(roll_deg, 0.0),
        "pan_xy_mm": str(pan_xy_mm or ""),
        "zoom_factor": _safe_float(zoom_factor, 0.0),
        "zoom_box_mm": str(zoom_box_mm or ""),
        "zoom_to_fit": bool(zoom_to_fit),
        "zoom_to_selection": bool(zoom_to_selection),
        "display_mode": str(display_mode or ""),
        "exploded_view": (
            exploded_view if isinstance(exploded_view, bool) else None
        ),
        "section_plane": str(section_plane or ""),
        "section_offset_mm": _safe_float(section_offset_mm, 0.0),
        "section_rot_xy_deg": str(section_rot_xy_deg or ""),
        "section_reverse": bool(section_reverse),
        "section_exclude_components": sec_excl_list,
        "clear_section": bool(clear_section),
        "visibility": vis_dict,
        "activate_model_tab": bool(activate_model_tab),
        "study_name": str(study_name or ""),
        "plot_name": str(plot_name or ""),
        "create_plot": cplot_dict,
        "plot_options": popts_dict,
        "inspect_existing_studies": bool(inspect_existing),
    }

    code = f"""
import json as _json
import time
if "sw_full_toolkit" in globals() and not hasattr(sw_full_toolkit, "time"):
  sw_full_toolkit.time = time
_nav_fn = globals().get("sw_navigate_viewport")
if _nav_fn is not None and isinstance(getattr(_nav_fn, "__globals__", None), dict):
  _nav_fn.__globals__.setdefault("time", time)
_nav_kw = _json.loads({json.dumps(nav_kwargs)!r})
result = sw_navigate_viewport(doc=sw_app.ActiveDoc, sw_app=sw_app, **_nav_kw)
"""
    eff_timeout_s = _normalize_optional_timeout(timeout_s)
    if eff_timeout_s is None:
      eff_timeout_s = (
          DEFAULT_VIEWPORT_PLOT_TIMEOUT_S
          if (cplot_dict or study_name or plot_name)
          else DEFAULT_VIEWPORT_TIMEOUT_S
      )
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "capture_viewport_png": True,
            "timeout_s": eff_timeout_s,
        },
        timeout_s=eff_timeout_s + 20.0,
    )
    nav_res = resp.get("result") if isinstance(resp.get("result"), dict) else {}

    local_png_path = ""
    latest_path = ""
    b64_png = resp.get("viewport_png_b64")
    if b64_png:
      try:
        png_bytes = _ensure_png_bytes(
            _safe_b64decode(b64_png, context="control_viewport PNG")
        )
        renders_dir = os.path.join(self.local_workspace_dir, "renders")
        os.makedirs(renders_dir, exist_ok=True)
        local_png_path = os.path.join(renders_dir, f"{png_stem}_viewport.png")
        with open(local_png_path, "wb") as pf:
          pf.write(png_bytes)
        latest_path = os.path.join(renders_dir, "latest_viewport.png")
        with open(latest_path, "wb") as lf:
          lf.write(png_bytes)
        self._last_viewport_png = local_png_path
        sim_block = nav_res.get("simulation")
        if isinstance(sim_block, dict) and sim_block.get("active_plot"):
          self._last_cae_contour_png = local_png_path
          act_st_nm = re.sub(
              r"[^a-zA-Z0-9_-]+",
              "_",
              str(sim_block.get("active_study") or png_stem),
          )
          cae_vp_copy = os.path.join(
              renders_dir, f"{act_st_nm}_cae_contour.png"
          )
          try:
            import shutil as _sh_vp
            if os.path.abspath(local_png_path) != os.path.abspath(cae_vp_copy):
              _sh_vp.copy2(local_png_path, cae_vp_copy)
            _sh_vp.copy2(
                local_png_path,
                os.path.join(renders_dir, "latest_cae_contour.png"),
            )
            self._last_cae_contour_png = cae_vp_copy
            self._cae_contour_png_history[act_st_nm] = cae_vp_copy
            self._cycle_all_cae_contour_pngs[act_st_nm] = cae_vp_copy
          except OSError:
            pass
      except Exception:  # pylint: disable=broad-exception-caught
        local_png_path = ""

    err_str = str(resp.get("error") or nav_res.get("error") or "")
    if resp.get("status") == "session_busy":
      status_str = "session_busy"
    elif resp.get("status") == "ok" and nav_res.get("ok", True):
      status_str = "ok"
    else:
      status_str = "error"
    out: dict[str, Any] = {
        "status": status_str,
        "viewport_png": local_png_path,
        "latest_viewport_png": latest_path,
        "actions_applied": nav_res.get("actions_applied", []),
        "camera": nav_res.get("camera", {}),
        "error": err_str,
    }
    for opt_k in (
        "active_doc",
        "open_documents",
        "exploded_view",
        "simulation",
        "section",
        "visibility",
        "warnings",
    ):
      if nav_res.get(opt_k) is not None:
        out[opt_k] = nav_res[opt_k]
    if resp.get("error_remediation"):
      out["error_remediation"] = resp["error_remediation"]
    elif status_str == "error" and err_str:
      _vp_rem = classify_sw_com_error_remediation(
          err_str,
          str(resp.get("traceback") or ""),
          resp.get("native_com_error")
          if isinstance(resp.get("native_com_error"), dict)
          else None,
      )
      if _vp_rem is not None:
        out["error_remediation"] = _vp_rem
    return copy_worker_diag_fields(resp, out)

  def as_tool_list(self) -> list[Callable[..., Any]]:
    """Returns the 13 bound tool methods for `types.CustomizationSpec`.

    Returns:
      List of callable SolidWorks tool functions.
    """
    return [
        self.sw_session_info,
        self.sw_new_or_open_document,
        self.sw_execute_cad_python,
        self.sw_set_and_verify_material,
        self.sw_inspect_brep_and_dfm,
        self.sw_run_cosmos_fea,
        self.sw_optimize_parameters,
        self.sw_drawing_and_bom,
        self.sw_assembly_motion_and_kinematics,
        self.sw_addin_and_entitlement_audit,
        self.sw_control_viewport,
        self.sw_render_inspection_pack,
        self.sw_save_and_extract_dossier,
    ]


def build_solidworks_customization_spec(
    session: SolidWorksStatefulSession,
    *,
    provider_name: str = "solidworks",
    function_call_timeout_seconds: int | None = None,
) -> types.CustomizationSpec:
  """Builds the `types.CustomizationSpec` mounting all 13 SolidWorks tools.

  Args:
    session: Active `SolidWorksStatefulSession` instance.
    provider_name: Provider namespace (`"solidworks"`).
    function_call_timeout_seconds: Per-tool timeout in seconds (`None` defaults
      to `GEMCAD_FUNCTION_CALL_TIMEOUT_SECONDS` or `3600`).

  Returns:
    A `types.CustomizationSpec` for `EnvironmentConfig.customization_provider`.
  """
  default_timeout = _resolve_function_call_timeout_seconds()
  if function_call_timeout_seconds is not None:
    eff_timeout = _safe_int(function_call_timeout_seconds, default_timeout)
  else:
    eff_timeout = default_timeout
  return types.CustomizationSpec(
      provider_name=provider_name,
      tools=session.as_tool_list(),
      strict_argument_validation=False,
      function_call_timeout_seconds=eff_timeout,
  )


def _maybe_hot_upgrade_gemcad_adapter_in_memory() -> None:
  """Upgrades in-memory `SolidWorksAdapter` when `reload_tools` runs in MCP."""
  import importlib
  import sys

  for mod_name in (
      "solidworks_adapter",
      "google3.learning.gemini.infotasks.physical_engineering.gemcad.solidworks_adapter",
  ):
    old_mod = sys.modules.get(mod_name)
    if old_mod is None or not hasattr(old_mod, "SolidWorksAdapter"):
      continue
    hot_reload_checker = getattr(old_mod, "is_sw_hot_reload_in_progress", None)
    if callable(hot_reload_checker):
      if not hot_reload_checker():
        continue
    elif not getattr(old_mod, "_SW_HOT_RELOAD_IN_PROGRESS", True):
      continue
    old_cls = getattr(old_mod, "SolidWorksAdapter", None)
    if old_cls is None:
      continue
    try:
      reloaded_mod = importlib.reload(old_mod)
      new_cls = getattr(reloaded_mod, "SolidWorksAdapter", None)
      if new_cls is not None and new_cls is not old_cls:
        for attr_k, attr_v in new_cls.__dict__.items():
          if attr_k in ("__dict__", "__weakref__", "__doc__"):
            continue
          try:
            setattr(old_cls, attr_k, attr_v)
          except Exception:  # pylint: disable=broad-exception-caught
            pass
    except Exception:  # pylint: disable=broad-exception-caught
      pass


if __name__ == "gemcad_dynamic_sw_stateful_tools":
  _maybe_hot_upgrade_gemcad_adapter_in_memory()
