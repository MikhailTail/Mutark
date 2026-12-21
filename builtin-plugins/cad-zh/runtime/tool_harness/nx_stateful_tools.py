"""Stateful Siemens NX 2412 (`NXOpen` + `run_journal.exe`) 16-tool suite for GemCAD.

Provides a dedicated worker lease (`NxStatefulSession`) against Siemens NX 2412
workers on Windows Cloudtops (`127.0.0.1:18776..18779`) and Windows-on-XBox VMs
(`127.0.0.1:28776..28779`), executing native `NXOpen` journals via
`NXBIN\\run_journal.exe`, Parasolid / OpenCASCADE STEP AP214 translation,
Simcenter Nastran / CalculiX 3D FEA handoff, and multi-angle viewport rendering
with dual-tier CLH (`28000@localhost`) and DSPA
(`28000@localhost` / `28000@localhost`) `SPLM_LICENSE_SERVER`
licensing.
"""

from __future__ import annotations

import ast
import base64
from collections.abc import Callable, Mapping, Sequence
from concurrent import futures
import dataclasses
import errno
import getpass
import hashlib
import http.client
import importlib
import inspect
import json
import math
import os
import pathlib

try:
  import pwd  # type: ignore[import-not-found]
except ImportError:
  pwd = None  # type: ignore[assignment]
import re
import socket
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
  from absl import logging  # type: ignore[import-not-found]
except ImportError:
  import logging as std_logging  # pylint: disable=g-import-not-at-top

  logging = std_logging.getLogger("gemcad.nx")  # type: ignore[assignment]

try:
  from _unused_pkg.third_party.host_sdk.sdk.py import types  # type: ignore[import-not-found]
except ImportError:
  types = None  # type: ignore[assignment]

# pylint: disable=g-import-not-at-top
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
    try:
      _dhc_spec.loader.exec_module(_dhc_mod)
    except BaseException:
      _dhc_sys.modules.pop("daemon_http_core", None)
      raise
  daemon_http_core = _dhc_mod  # type: ignore[assignment,no-redef]
# pylint: enable=g-import-not-at-top


def _nx_loopback_headers(client_user: str = "", **extra: str) -> dict[str, str]:
  """Returns `X-GemCAD-Token` and client headers for NX daemon calls."""
  hdrs = daemon_http_core.loopback_auth_headers(
      env_keys=(
          "GEMCAD_NX_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      )
  )
  if client_user:
    hdrs["X-GemCad-Client-User"] = client_user
  hdrs.update(extra)
  return hdrs

# pylint: disable=g-import-not-at-top
try:
  import corp_overlay
except ImportError:
  try:
    import corp_overlay  # type: ignore[import-not-found,no-redef]
  except ImportError:
    corp_overlay = None  # type: ignore[assignment]

try:
  import license_preflight
except ImportError:
  try:
    import license_preflight  # type: ignore[import-not-found,no-redef]
  except ImportError:
    license_preflight = None  # type: ignore[assignment]
# pylint: enable=g-import-not-at-top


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


DEFAULT_NX_JOURNAL_TIMEOUT_S = 300.0
MAX_NX_TIMEOUT_CEILING_S = 600.0
DEFAULT_NX_HTTP_TIMEOUT_MARGIN_S = 60.0
DEFAULT_NX_PRINTWINDOW_TIMEOUT_S = 15.0
DEFAULT_NX_LIVE_FALLBACK_TIMEOUT_S = 45.0
DEFAULT_NX_SYNC_WAIT_S = 45.0
DEFAULT_NX_EXPORT_POLL_WAIT_S = 10.0
_MAX_TRACKED_NX_EXPORT_JOBS = 64
_TRANSIENT_NX_JOB_POLL_ERROR_CODES = frozenset({
    "worker_unreachable",
    "uplink_client_disconnected",
    "nx_job_status_unsupported",
    "nx_rpc_timeout",
})


def _rewrite_nx_in_progress_remediation(
    payload: Mapping[str, Any],
    *,
    tool_name: str,
    job_id: str = "",
) -> dict[str, Any]:
  """Rewrites NX poll remediation text to target `tool_name` instead of REPL."""
  out = dict(payload)
  raw_rem = out.get("remediation")
  if isinstance(raw_rem, list):
    out["remediation"] = [
        item.replace("nx_execute_nxopen_python", tool_name)
        if isinstance(item, str) and "nx_execute_nxopen_python" in item
        else item
        for item in raw_rem
    ]
    has_rem = any(
        bool(item.strip()) if isinstance(item, str) else bool(item)
        for item in raw_rem
    )
  elif isinstance(raw_rem, str):
    if "nx_execute_nxopen_python" in raw_rem:
      out["remediation"] = raw_rem.replace(
          "nx_execute_nxopen_python", tool_name
      )
    has_rem = bool(raw_rem.strip())
  else:
    has_rem = bool(raw_rem)
  if (
      not has_rem
      and out.get("status") == "in_progress"
      and (job_id or out.get("job_id"))
  ):
    eff_jid = job_id or str(out.get("job_id") or "")
    out["remediation"] = (
        f"Siemens NX export is still running. Poll `{tool_name}("
        f"job_id={eff_jid!r}, sync_wait_s=15)` without re-submitting."
    )
  return out


def _cap_nx_sync_wait_s(sync_wait_s: float | None) -> float | None:
  """Clamps caller-supplied sync_wait_s to [0.0, 60.0], or None if invalid."""
  if sync_wait_s is None:
    return None
  try:
    raw_sw = float(sync_wait_s)
    if math.isfinite(raw_sw):
      return 0.0 if raw_sw <= 0.0 else min(60.0, raw_sw)
  except (TypeError, ValueError):
    return None
  return None


def _resolve_nx_poll_wait_s(
    sync_wait_s: float | None, *, default_wait_s: float = 0.0
) -> float:
  """Resolves bounded /job_status long-poll wait_s in [0.0, 15.0]."""
  if sync_wait_s is None:
    return max(0.0, min(15.0, float(default_wait_s)))
  try:
    raw_wait = float(sync_wait_s)
    if math.isfinite(raw_wait) and raw_wait > 0.0:
      return min(15.0, raw_wait)
  except (TypeError, ValueError):
    return 0.0
  return 0.0


def _resolve_env_positive_float(
    env_key: str, default_s: float, *, minimum_s: float = 1.0
) -> float:
  raw = os.environ.get(env_key, "").strip()
  if raw:
    try:
      val = float(raw)
      if val > 0:
        return max(minimum_s, val)
    except ValueError:
      pass
  return max(minimum_s, float(default_s))


def _resolve_bounded_nx_timeout(
    raw: Any,
    *,
    default_s: float | None = None,
    max_s: float | None = None,
    minimum_s: float = 5.0,
) -> float:
  """Returns a finite bounded timeout in seconds (never None/infinite)."""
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


def _normalize_optional_timeout(
    raw: Any, minimum_s: float = 5.0
) -> float | None:
  """Parses optional positive timeout_s, returning None for unspecified runs."""
  return daemon_http_core.normalize_optional_timeout(raw, minimum_s=minimum_s)


@dataclasses.dataclass
class _FallbackCustomizationSpec:
  provider_name: str = ""
  tools: Sequence[Callable[..., Any]] = ()
  strict_argument_validation: bool = False
  function_call_timeout_seconds: int = _resolve_function_call_timeout_seconds()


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

DEFAULT_WORKER_PORTS: tuple[int, ...] = (18776, 18777, 18778, 18779)
DEFAULT_REMOTE_BASE_PORT = 8776
DEFAULT_XBOX_PORTS: tuple[int, ...] = (28776, 28777, 28778, 28779)
LOCK_DIR = (
    "/tmp/nx_worker_pool_locks"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "nx_worker_pool_locks")
)

CLH_NX_LIC_SERVER = (
    "28000@localhost;1717@license-server.local.example.invalid"
)
DSPA_NX_LIC_SERVERS = (
    "28000@127.0.0.8;28000@localhost;28000@localhost"
)
DSPA_VPN_TUNNEL_SERVICE = "license_vpn"
DSPA_VPN_TUNNEL_BACKEND_URL = "https://license_vpn.example.invalid"
DSPA_NX_PRIMARY_HOST = "127.0.0.1"
DSPA_NX_PRIMARY_PORT = 28000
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
UNIFIED_SPLM_LICENSE_SERVER = f"{CLH_NX_LIC_SERVER};{DSPA_NX_LIC_SERVERS}"
DEFAULT_UGS_LICENSE_BUNDLE = "NX91110;NX11110;NX93100"
NX_DAEMON_VERSION = "v11_gemcad_nx_dynamic_uplink"
_GENERIC_GUEST_USERS = frozenset(
    {"", "user", "root", "nobody", "administrator", "system"}
)
_TRANSPORT_ERRNOS = frozenset({
    errno.ENOTCONN,
    errno.ECONNRESET,
    errno.EPIPE,
    errno.ECONNREFUSED,
    errno.ETIMEDOUT,
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    107,
})
_strip_nx_title_part_annotations = (
    daemon_http_core.strip_nx_title_part_annotations
)
_extract_outer_bracket_content = daemon_http_core.extract_outer_bracket_content


def is_nx_teamcenter_part_id(path_str: str) -> bool:
  """Returns True when `path_str` is a Teamcenter-managed NX item/rev ID."""
  clean = str(path_str or "").strip()
  if not clean:
    return False
  if clean.upper().startswith(("@DB", "%UGMGR")):
    return True
  is_windows_path = bool(
      re.match(r"^[A-Za-z]:[\\/]", clean)
      or clean.startswith("\\\\")
      or "\\" in clean
  )
  is_unix_path = bool(clean.startswith(("/", "./", "../", "~/")))
  return bool(
      "/" in clean
      and not is_windows_path
      and not is_unix_path
      and not clean.lower().endswith(".prt")
  )


def nx_part_display_name(path_str: str, default: str = "nx_model.prt") -> str:
  """Returns a readable part leaf name without truncating Teamcenter IDs."""
  clean = str(path_str or "").strip()
  if not clean:
    return default
  if is_nx_teamcenter_part_id(clean):
    return clean
  return pathlib.PureWindowsPath(clean.replace("/", "\\")).name or default


parse_nx_window_part_info = daemon_http_core.parse_nx_window_part_info


def classify_nx_transport_exception(
    exc: BaseException,
    windows_host: str = "",
) -> dict[str, Any] | None:
  """Classifies socket/SSH/uplink transport failures into structured diagnostics."""
  err_no = getattr(exc, "errno", None)
  reason_obj = getattr(exc, "reason", None)
  if err_no is None and isinstance(reason_obj, BaseException):
    err_no = getattr(reason_obj, "errno", None)
  msg = str(exc or "")
  low_msg = msg.lower()
  is_transport = (
      isinstance(
          exc,
          (
              TimeoutError,
              urllib.error.URLError,
              http.client.HTTPException,
              ConnectionError,
          ),
      )
      and not isinstance(exc, urllib.error.HTTPError)
  ) or (
      isinstance(exc, OSError)
      and (
          err_no in _TRANSPORT_ERRNOS
          or "transport endpoint is not connected" in low_msg
          or "broken pipe" in low_msg
          or "connection reset" in low_msg
          or "connection refused" in low_msg
          or "timed out" in low_msg
      )
  )
  is_uplink_disc = (
      "uplink_client_disconnected" in low_msg
      or "no reachable siemens nx" in low_msg
      or "transport endpoint is not connected" in low_msg
  )
  if not is_transport and not is_uplink_disc:
    return None
  host_desc = windows_host or "your Windows Cloudtop"
  return {
      "status": "needs_ssh_reconnect",
      "needs_ssh_reconnect": True,
      "uplink_disconnected": True,
      "transport_error": msg,
      "errno": int(err_no) if isinstance(err_no, int) else None,
      "windows_host": windows_host,
      "windows_reconnect_command": "gemcad-connect",
      "dspa_vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
      "dspa_vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
      "dspa_vpn_tunnel_remediation_powershell": DSPA_VPN_TUNNEL_REMEDIATION_PS,
      "powershell_paste_warning": DSPA_VPN_TUNNEL_PASTE_WARNING,
      "error": (
          f"Uplink/SSH transport to {host_desc} is disconnected ({msg}). Run"
          " `gemcad-connect` in Windows PowerShell or Command Prompt to"
          " restore the bridge."
      ),
  }


def _load_runtime_script_source(filename: str) -> str:
  """Loads a standalone helper script from `tool_harness/runtime_scripts/`."""
  raw_dir = pathlib.Path(__file__).parent
  res_dir = pathlib.Path(__file__).resolve().parent
  candidates = (
      raw_dir / "runtime_scripts" / filename,
      res_dir / "runtime_scripts" / filename,
      raw_dir / "tool_harness" / "runtime_scripts" / filename,
      res_dir / "tool_harness" / "runtime_scripts" / filename,
      raw_dir.parent / "tool_harness" / "runtime_scripts" / filename,
      res_dir.parent / "tool_harness" / "runtime_scripts" / filename,
  )
  for cand in candidates:
    try:
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
    except OSError:
      continue
  searched = ", ".join(str(c) for c in candidates)
  raise FileNotFoundError(
      f"Could not locate runtime script {filename!r}; searched: {searched}"
  )


NX_ERROR_ENRICHER_SOURCE = _load_runtime_script_source("nx_error_enricher.py")

_NX_ERROR_ENRICHER_NS: dict[str, Any] = {"re": re}
exec(  # pylint: disable=exec-used
    compile(NX_ERROR_ENRICHER_SOURCE, "<gemcad_nx_error_enricher>", "exec"),
    _NX_ERROR_ENRICHER_NS,
    _NX_ERROR_ENRICHER_NS,
)


def enrich_nxopen_error_message(
    error_msg: str,
    traceback_text: str = "",
    user_src: str = "",
) -> str:
  """Appends actionable NX 2412 Python remediation hints to raw NXOpen errors."""
  return _NX_ERROR_ENRICHER_NS["enrich_nxopen_error_message"](
      error_msg, traceback_text, user_src
  )


def _hoist_nx_runtime_introspection(
    res: dict[str, Any], inner: Mapping[str, Any]
) -> None:
  """Hoists nested `runtime_introspection` to top level on an NX response."""
  if res.get("runtime_introspection"):
    return
  details_obj = (
      res.get("details") if isinstance(res.get("details"), Mapping) else {}
  )
  nested_rt = inner.get("runtime_introspection") or details_obj.get(
      "runtime_introspection"
  )
  if isinstance(nested_rt, dict) and nested_rt:
    res["runtime_introspection"] = nested_rt


def _extract_nx_result_error(
    payload: Mapping[str, Any] | None,
    inner_res: Mapping[str, Any] | None = None,
) -> str:
  """Extracts any surfaced or nested `py_err` / `error` from an NX tool reply."""
  if (
      isinstance(payload, Mapping)
      and isinstance(payload.get("ok"), bool)
      and not payload.get("ok")
  ):
    top_err = payload.get("error")
    if isinstance(top_err, str) and top_err.strip():
      return top_err.strip()
  res_obj: Mapping[str, Any] = {}
  if isinstance(inner_res, Mapping):
    res_obj = inner_res
  elif isinstance(payload, Mapping) and isinstance(
      payload.get("result"), Mapping
  ):
    res_obj = payload["result"]
  for err_key in ("py_err", "error"):
    val = res_obj.get(err_key)
    if isinstance(val, str) and val.strip():
      return val.strip()
  res_ok = res_obj.get("ok")
  if (isinstance(res_ok, bool) and not res_ok) or str(
      res_obj.get("status") or ""
  ).strip().lower() == "error":
    for err_key in ("message", "reason", "traceback"):
      val = res_obj.get(err_key)
      if isinstance(val, str) and val.strip():
        return val.strip()
    return "user_script_error"
  return ""


def build_dspa_vpn_tunnel_remediation_info(
    capabilities: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds DSPA `license_vpn` (`127.0.0.1:28000`) tunnel diagnostics."""
  caps = dict(capabilities or {})
  vpn_tunnel_info = (
      dict(caps.get("vpn_tunnel_status") or {})
      if isinstance(caps.get("vpn_tunnel_status"), Mapping)
      else {}
  )
  tcp_probes = (
      dict(caps.get("tcp_probes") or {})
      if isinstance(caps.get("tcp_probes"), Mapping)
      else {}
  )
  lic_tiers = (
      dict(caps.get("licenses") or {})
      if isinstance(caps.get("licenses"), Mapping)
      else {}
  )
  dspa_entry = (
      dict(lic_tiers.get("dspa_vpn_tunnel") or {})
      if isinstance(lic_tiers.get("dspa_vpn_tunnel"), Mapping)
      else {}
  )
  dspa_tcp_key = f"{DSPA_NX_PRIMARY_HOST}:{DSPA_NX_PRIMARY_PORT}"
  if dspa_tcp_key in tcp_probes:
    dspa_reachable = bool(tcp_probes[dspa_tcp_key])
  elif "tcp_reachable" in dspa_entry:
    dspa_reachable = bool(dspa_entry["tcp_reachable"])
  else:
    dspa_reachable = bool(dspa_entry.get("reachable", False))

  raw_status_txt = str(vpn_tunnel_info.get("raw_concise_output") or "")
  ds_listed = bool(
      vpn_tunnel_info.get("ds_sys_lic_listed")
      or ("license_vpn" in raw_status_txt.lower())
  )
  stale_tunnel = bool(
      vpn_tunnel_info.get("stale_ds_sys_lic_tunnel")
      or (ds_listed and not dspa_reachable)
  )
  clh_entry = (
      dict(lic_tiers.get("clh") or {})
      if isinstance(lic_tiers.get("clh"), Mapping)
      else {}
  )
  any_lic_up = bool(
      (caps.get("license_status") or {}).get("reachable")
      if isinstance(caps.get("license_status"), Mapping)
      else (dspa_reachable or bool(clh_entry.get("reachable")))
  )
  needs_dspa_reconnect = bool(
      stale_tunnel or (not any_lic_up and not dspa_reachable)
  )
  if stale_tunnel:
    rem_note = (
        "Stale `license_vpn` Cloud VpnTunnel tunnel detected (`license_vpn`"
        " appears in `vpn_tunnel status` while TCP 127.0.0.1:28000 is"
        " unreachable, typically after ~20h SSO expiry). Run the single-line"
        " `powershell_remediation_command` to disconnect stale `license_vpn`"
        " before reconnecting."
    )
  else:
    rem_note = (
        "DSPA/Teamcenter Siemens NX (`28000@localhost`) uses the `license_vpn`"
        " Cloud VpnTunnel backend (`https://license_vpn.example.invalid`), not"
        " `license-network`."
    )
  return {
      "dspa_license_server": f"{DSPA_NX_PRIMARY_PORT}@{DSPA_NX_PRIMARY_HOST}",
      "dspa_tcp_reachable": dspa_reachable,
      "vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
      "vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
      "ds_sys_lic_listed_in_vpn_tunnel": ds_listed,
      "stale_ds_sys_lic_tunnel": stale_tunnel,
      "needs_dspa_vpn_tunnel_reconnect": needs_dspa_reconnect,
      "powershell_remediation_command": DSPA_VPN_TUNNEL_REMEDIATION_PS,
      "powershell_paste_warning": DSPA_VPN_TUNNEL_PASTE_WARNING,
      "note": rem_note,
  }


_NX_LICENSE_DEFAULT_PORT = 28000
_NX_INTERNAL_LICENSE_ENV_VARS: tuple[str, ...] = (
    "SPLM_LICENSE_SERVER",
    "UGS_LICENSE_SERVER",
    "SALT_LICENSE_SERVER",
    "UGSLMD_LICENSE_FILE",
)
_NX_LICENSE_ENV_VARS: tuple[str, ...] = (
    *_NX_INTERNAL_LICENSE_ENV_VARS,
    "LM_LICENSE_FILE",
)
_NX_LOOPBACK_TUNNEL_ENDPOINTS: tuple[tuple[str, int], ...] = (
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
  """Returns non-NX corporate license hosts (empty in external mode)."""
  return daemon_http_core.resolve_nx_non_serving_license_hosts(
      corp_overlay, env=env
  )


def _resolve_nx_corp_default_endpoints(
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[str, int], ...]:
  """Returns corporate NX license endpoints ONLY in internal mode."""
  return daemon_http_core.resolve_nx_corp_default_endpoints(
      corp_overlay, _NX_LOOPBACK_TUNNEL_ENDPOINTS, env=env
  )


def fast_nx_license_tcp_preflight(
    *,
    targets: Sequence[tuple[str, int]] | None = None,
    # Keep in sync with `DEFAULT_DSPA_LICENSE_TCP_TIMEOUT_S` in
    # `nx_pool_daemon.py`.
    timeout_s: float = 2.0,
    tcp_probe_fn: Any = None,
    env: Mapping[str, str] | None = None,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    has_live_session: bool = False,
    now_fn: Any = None,
) -> dict[str, Any]:
  """Bounded `<1.5s` parallel TCP preflight for NX FlexLM / SALT servers.

  Delegates env/file discovery (`SPLM_LICENSE_SERVER`, `UGS_LICENSE_SERVER`,
  `SALT_LICENSE_SERVER`, `UGSLMD_LICENSE_FILE`, `LM_LICENSE_FILE`, `.lic`
  `SERVER` lines, nodelocked fail-open), TTL caching (45s positive / 3s
  negative), and bounded parallel TCP probing to `license_preflight`.
  Corporate DSPA endpoints are strictly gated on internal mode so external
  installations never probe internal corporate servers.

  Args:
    targets: Optional explicit `(host, port)` endpoints to probe.
    timeout_s: Overall wall-clock deadline and TCP connect timeout (default
      2.0s).
    tcp_probe_fn: Optional callable `(host, port, timeout_s) -> bool` override.
    env: Optional environment mapping (defaults to `os.environ`).
    force_refresh: Bypass TTL cache and run fresh TCP probes.
    allow_in_tests: Allow probing even when `TEST_TMPDIR` is set.
    has_live_session: True when a live `ugraf.exe` or warm headless NX session
      already holds a seat (strictly fail-open).
    now_fn: Optional injectable monotonic clock for deterministic TTL tests.

  Returns:
    Dictionary with canonical `license_preflight` fields (`ok`, `status`,
    `reachable`, `suite`, `checked_endpoints`, `license_endpoints_checked`,
    `elapsed_ms`, `cache_hit`, and on failure
    `error_code="license_unreachable"`,
    `error`, `remediation`) plus backward-compatible NX fields
    (`dspa_tcp_reachable`, `needs_dspa_vpn_tunnel_reconnect`, `elapsed_s`,
    `tcp_probes`, `powershell_remediation_command`, `dspa_vpn_tunnel_remediation`).
  """
  eff_env = os.environ if env is None else env
  eff_timeout = max(0.05, min(5.0, float(timeout_s)))
  is_ext = _is_nx_external_mode(env=eff_env)

  if license_preflight is None:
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

  has_nodelocked = False
  sources: list[str] = []
  used_defaults = False
  if targets is not None:
    raw_endpoints = [(str(h), int(p)) for h, p in targets]
    sources = ["explicit"]
  else:
    spec = license_preflight.LicensePreflightSpec(
        suite="nx",
        env_vars=(
            _NX_LICENSE_ENV_VARS if is_ext else _NX_INTERNAL_LICENSE_ENV_VARS
        ),
        default_port=_NX_LICENSE_DEFAULT_PORT,
        default_endpoints=(),
        allow_default_endpoints_when_unconfigured=False,
        timeout_s=eff_timeout,
        skip_env_var="GEMCAD_SKIP_NX_LICENSE_PREFLIGHT",
    )
    discovered = license_preflight.discover_license_endpoints(
        spec=spec,
        env=eff_env,
        is_windows=(os.name == "nt"),
    )
    raw_endpoints = list(discovered.endpoints)
    has_nodelocked = discovered.has_nodelocked_or_local_file
    sources = list(discovered.sources)

  # Non-NX corporate license hosts (e.g. CLH) must not mask a missing NX
  # license server in internal mode.
  non_serving_hosts = _resolve_nx_non_serving_clh_hosts(env=eff_env)
  nx_endpoints = [
      (h, p) for h, p in raw_endpoints if h.lower() not in non_serving_hosts
  ]
  if targets is None and not nx_endpoints and not has_nodelocked and not is_ext:
    corp_defaults = _resolve_nx_corp_default_endpoints(env=eff_env)
    if corp_defaults:
      nx_endpoints = list(corp_defaults)
      used_defaults = True
      if "default" not in sources:
        sources.append("default")

  # If explicit targets consisted ONLY of non-serving CLH hosts in internal
  # mode, route through `check_license_endpoints_reachable` with an always-False
  # probe (and 0s cache TTL) so fail-open guards (`has_live_session`,
  # `GEMCAD_SKIP_*`, `TEST_TMPDIR`) still apply cleanly.
  clh_only_explicit = (
      targets is not None
      and bool(raw_endpoints)
      and not nx_endpoints
      and not is_ext
  )
  if clh_only_explicit:
    pf = license_preflight.check_license_endpoints_reachable(
        raw_endpoints,
        suite="nx",
        timeout_s=eff_timeout,
        positive_ttl_s=0.0,
        negative_ttl_s=0.0,
        force_refresh=True,
        allow_in_tests=bool(allow_in_tests or callable(tcp_probe_fn)),
        has_live_session=has_live_session,
        has_nodelocked_or_local_file=has_nodelocked,
        skip_env_var="GEMCAD_SKIP_NX_LICENSE_PREFLIGHT",
        env=eff_env,
        probe_fn=lambda _h, _p, _to: False,
        now_fn=now_fn,
    )
  else:
    custom_probe_no_clock = callable(tcp_probe_fn) and now_fn is None
    wrapped_probe = (
        (
            lambda h, p, _rem, _fn=tcp_probe_fn, _to=eff_timeout: bool(
                _fn(h, p, _to)
            )
        )
        if callable(tcp_probe_fn)
        else None
    )
    pf = license_preflight.check_license_endpoints_reachable(
        nx_endpoints,
        suite="nx",
        timeout_s=eff_timeout,
        positive_ttl_s=0.0 if custom_probe_no_clock else 45.0,
        negative_ttl_s=0.0 if custom_probe_no_clock else 3.0,
        force_refresh=bool(force_refresh or custom_probe_no_clock),
        allow_in_tests=bool(allow_in_tests or callable(tcp_probe_fn)),
        has_live_session=has_live_session,
        has_nodelocked_or_local_file=has_nodelocked,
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
  dspa_key = f"{DSPA_NX_PRIMARY_HOST}:{DSPA_NX_PRIMARY_PORT}"
  dspa_up = bool(results.get(dspa_key, False))
  corp_ep_keys = (
      frozenset()
      if is_ext
      else frozenset({
          dspa_key,
          *(
              f"{h}:{p}"
              for h, p in _resolve_nx_corp_default_endpoints(env=eff_env)
          ),
      })
  )
  is_dspa_target = (
      used_defaults
      or clh_only_explicit
      or any(
          str(ep) in corp_ep_keys or dspa_key in str(ep) for ep in checked_eps
      )
  )
  needs_reconnect = (not any_up) and (not is_ext) and is_dspa_target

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
      "sources": sources,
      "used_defaults": used_defaults,
      "dspa_tcp_reachable": dspa_up,
      "needs_dspa_vpn_tunnel_reconnect": needs_reconnect,
      "tcp_probes": results,
      "powershell_remediation_command": (
          DSPA_VPN_TUNNEL_REMEDIATION_PS if needs_reconnect else ""
      ),
  }
  if not is_ext and is_dspa_target:
    out["dspa_vpn_tunnel_remediation"] = {
        "dspa_license_server": f"{DSPA_NX_PRIMARY_PORT}@{DSPA_NX_PRIMARY_HOST}",
        "dspa_tcp_reachable": dspa_up,
        "vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
        "vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
        "needs_dspa_vpn_tunnel_reconnect": needs_reconnect,
        "powershell_remediation_command": DSPA_VPN_TUNNEL_REMEDIATION_PS,
        "powershell_paste_warning": DSPA_VPN_TUNNEL_PASTE_WARNING,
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


def resolve_caller_ldap(explicit_user: str | None = None) -> str:
  """Resolves the corporate LDAP username of whoever is running the job."""
  candidates: list[str] = []
  if explicit_user:
    candidates.append(explicit_user.strip())
  for env_key in (
      "GEMCAD_CLIENT_USER",
      "BORG_USER",
      "SUDO_USER",
      "LOGNAME",
      "USER",
      "USERNAME",
  ):
    val = os.environ.get(env_key, "").strip()
    if val:
      candidates.append(val)
  if pwd is not None and hasattr(os, "getuid"):
    try:
      candidates.append(pwd.getpwuid(os.getuid()).pw_name.strip())
    except (KeyError, OSError):
      pass
  try:
    candidates.append(getpass.getuser().strip())
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    cwd = os.getcwd()
  except OSError:
    cwd = ""
  m = re.search(r"/nonexistent/workspace/([^/]+)/", cwd)
  if m:
    candidates.append(m.group(1))
  m_home = re.search(r"/home/([^/]+)", os.path.expanduser("~"))
  if m_home:
    candidates.append(m_home.group(1))

  for cand in candidates:
    clean = re.sub(r"[^a-zA-Z0-9._-]", "", cand.split("@", 1)[0])
    if clean.lower() not in _GENERIC_GUEST_USERS:
      return clean[:20]
  return "user"


def verify_native_nx_prt_bytes(raw: bytes) -> tuple[bool, str]:
  """Verifies whether `raw` has a valid Siemens NX `.prt` container header."""
  if len(raw) < 128:
    return False, f"File too small ({len(raw)} bytes < 128 bytes)."
  head = raw[:512]
  if head.startswith(b"\xd0\xcf\x11\xe0"):
    return True, "Verified Microsoft Compound File / NX .prt container."
  if b"#NX:" in head or b"UG" in head or b"PARASOLID" in head:
    return True, "Verified Siemens NX / Parasolid .prt container header."
  return False, "Missing Siemens NX .prt container header signature."


def _upgrade_step_with_opencascade_if_needed(local_stp_path: str) -> str:
  """No-op kept for backward import compatibility; never overwrites NX STEP."""
  return local_stp_path


_try_flock_nb = daemon_http_core.try_flock_nb
_funlock = daemon_http_core.funlock


NX_SAFE_HELPERS_SOURCE: str = r"""
def _nx_to_point3d(val):
  if hasattr(val, "X") and hasattr(val, "Y") and hasattr(val, "Z"):
    return NXOpen.Point3d(float(val.X), float(val.Y), float(val.Z))
  if isinstance(val, (list, tuple)) and len(val) == 3:
    return NXOpen.Point3d(float(val[0]), float(val[1]), float(val[2]))
  raise TypeError(
      "Expected NXOpen.Point3d or 3-element (x, y, z) sequence, got "
      + type(val).__name__
  )


def _nx_to_vector3d(val):
  if hasattr(val, "X") and hasattr(val, "Y") and hasattr(val, "Z"):
    vx, vy, vz = float(val.X), float(val.Y), float(val.Z)
  elif isinstance(val, (list, tuple)) and len(val) == 3:
    vx, vy, vz = float(val[0]), float(val[1]), float(val[2])
  else:
    raise TypeError(
        "Expected NXOpen.Vector3d or 3-element (nx, ny, nz) sequence, got "
        + type(val).__name__
    )
  if vx == 0.0 and vy == 0.0 and vz == 0.0:
    raise ValueError("Direction/normal vector cannot be zero (0, 0, 0).")
  return NXOpen.Vector3d(vx, vy, vz)


def _nx_resolve_tag(obj_or_tag):
  if isinstance(obj_or_tag, int):
    return obj_or_tag
  tag_attr = getattr(obj_or_tag, "Tag", None)
  if tag_attr is not None:
    return tag_attr
  return obj_or_tag


def _nx_is_readonly_or_tc_path(path_str):
  p = str(path_str or "").strip()
  if not p:
    return False
  low = p.replace("/", "\\").lower()
  if (
      p.upper().startswith("@DB")
      or p.upper().startswith("%UGMGR")
      or "\\fcccache\\" in low
      or "\\fcc_cache\\" in low
      or "\\tc_cache\\" in low
      or "\\tc_root\\" in low
      or "\\tc_data\\" in low
  ):
    return True
  if os.path.exists(p):
    if os.name == "nt":
      try:
        import ctypes as _nx_ctypes
        attrs = _nx_ctypes.windll.kernel32.GetFileAttributesW(p)
        if attrs != 0xFFFFFFFF and (attrs & 0x1):
          return True
      except Exception:
        pass
    else:
      try:
        st_mode = os.stat(p).st_mode
        if not (st_mode & 0o222):
          return True
      except OSError:
        pass
  return False


def _nx_resolve_geom_boolean_type(boolean_type):
  geom_mod = getattr(NXOpen, "GeometricUtilities", None)
  bool_op_cls = (
      getattr(geom_mod, "BooleanOperation", None)
      if geom_mod is not None
      else None
  )
  bool_enum = (
      getattr(bool_op_cls, "BooleanType", None)
      if bool_op_cls is not None
      else None
  )
  name_map = {
      "create": "Create",
      "unite": "Unite",
      "subtract": "Subtract",
      "intersect": "Intersect",
  }
  if isinstance(boolean_type, str):
    key = name_map.get(boolean_type.strip().lower())
    if key is None:
      raise ValueError(
          "Unsupported boolean_type "
          + repr(boolean_type)
          + "; expected 'Create', 'Unite', 'Subtract', or 'Intersect'."
      )
    if bool_enum is not None and hasattr(bool_enum, key):
      return getattr(bool_enum, key)
    return key
  if bool_enum is not None:
    cand_name = getattr(boolean_type, "name", None) or str(boolean_type)
    low_cand = str(cand_name).split(".")[-1].strip().lower()
    if low_cand in name_map and hasattr(bool_enum, name_map[low_cand]):
      return getattr(bool_enum, name_map[low_cand])
  return boolean_type


def _nx_resolve_feature_boolean_type(op):
  feat_mod = getattr(NXOpen, "Features", None)
  feat_cls = getattr(feat_mod, "Feature", None) if feat_mod is not None else None
  bool_enum = (
      getattr(feat_cls, "BooleanType", None) if feat_cls is not None else None
  )
  if bool_enum is None and feat_mod is not None:
    bf_cls = getattr(feat_mod, "BooleanFeature", None)
    bool_enum = (
        getattr(bf_cls, "BooleanType", None) if bf_cls is not None else None
    )
  name_map = {
      "create": "Create",
      "unite": "Unite",
      "subtract": "Subtract",
      "intersect": "Intersect",
  }
  if isinstance(op, str):
    key = name_map.get(op.strip().lower())
    if key is None:
      raise ValueError(
          "Unsupported boolean op "
          + repr(op)
          + "; expected 'Unite', 'Subtract', 'Intersect', or 'Create'."
      )
    if bool_enum is not None and hasattr(bool_enum, key):
      return getattr(bool_enum, key)
    return key
  if bool_enum is not None:
    cand_name = getattr(op, "name", None) or str(op)
    low_cand = str(cand_name).split(".")[-1].strip().lower()
    if low_cand in name_map and hasattr(bool_enum, name_map[low_cand]):
      return getattr(bool_enum, name_map[low_cand])
  return op


def _nx_exact_bbox_to_aabb6(exact_res):
  if not isinstance(exact_res, (list, tuple)) or len(exact_res) < 3:
    return None
  min_c, dirs, dists = exact_res[0], exact_res[1], exact_res[2]
  if len(min_c) < 3 or len(dists) < 3:
    return None
  origin = [float(min_c[i]) for i in range(3)]
  lens = [float(dists[i]) for i in range(3)]
  axes = []
  if len(dirs) == 3 and all(
      isinstance(row, (list, tuple)) and len(row) >= 3 for row in dirs
  ):
    axes = [[float(dirs[a][c]) for c in range(3)] for a in range(3)]
  elif len(dirs) >= 9:
    axes = [
        [float(dirs[a * 3 + c]) for c in range(3)]
        for a in range(3)
    ]
  else:
    axes = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
  xs, ys, zs = [], [], []
  for b0 in (0.0, 1.0):
    for b1 in (0.0, 1.0):
      for b2 in (0.0, 1.0):
        px = (
            origin[0]
            + b0 * lens[0] * axes[0][0]
            + b1 * lens[1] * axes[1][0]
            + b2 * lens[2] * axes[2][0]
        )
        py = (
            origin[1]
            + b0 * lens[0] * axes[0][1]
            + b1 * lens[1] * axes[1][1]
            + b2 * lens[2] * axes[2][1]
        )
        pz = (
            origin[2]
            + b0 * lens[0] * axes[0][2]
            + b1 * lens[1] * axes[1][2]
            + b2 * lens[2] * axes[2][2]
        )
        xs.append(px)
        ys.append(py)
        zs.append(pz)
  return [
      round(min(xs), 4),
      round(min(ys), 4),
      round(min(zs), 4),
      round(max(xs), 4),
      round(max(ys), 4),
      round(max(zs), 4),
  ]


def _nx_try_ask_bbox(body_obj):
  try:
    tag = _nx_resolve_tag(body_obj)
    uf_cls = getattr(getattr(NXOpen, "UF", None), "UFSession", None)
    if uf_cls is None or not hasattr(uf_cls, "GetUFSession"):
      return None
    uf_inst = uf_cls.GetUFSession()
    mg = getattr(uf_inst, "ModlGeneral", None)
    md = getattr(uf_inst, "Modl", None)
    for owner in (mg, md):
      exact_fn = (
          getattr(owner, "AskBoundingBoxExact", None)
          if owner is not None
          else None
      )
      if callable(exact_fn):
        try:
          exact_aabb = _nx_exact_bbox_to_aabb6(exact_fn(tag, 0))
          if exact_aabb is not None:
            return exact_aabb
        except Exception:
          pass
    fn = getattr(mg, "AskBoundingBox", None) if mg is not None else None
    if not callable(fn):
      fn = getattr(md, "AskBoundingBox", None) if md is not None else None
    if callable(fn):
      raw = fn(tag)
      return [round(float(v), 4) for v in raw]
  except Exception:
    return None
  return None


def nx_enum_val(val):
  if hasattr(val, "value"):
    raw = getattr(val, "value")
    if not callable(raw):
      return raw
  return val


def nx_create_plane(work_part, origin_or_datum, normal=None):
  if normal is None:
    plane_cls = getattr(NXOpen, "Plane", None)
    if (
        isinstance(plane_cls, type)
        and isinstance(origin_or_datum, plane_cls)
        and not hasattr(origin_or_datum, "DatumPlane")
    ):
      return origin_or_datum
    datum_obj = getattr(origin_or_datum, "DatumPlane", origin_or_datum)
    if hasattr(datum_obj, "Origin") and hasattr(datum_obj, "Normal"):
      origin_pt = _nx_to_point3d(datum_obj.Origin)
      normal_vec = _nx_to_vector3d(datum_obj.Normal)
    else:
      raise TypeError(
          "nx_create_plane requires either a DatumPlane/DatumPlaneFeature"
          " (with .Origin and .Normal) or explicit (origin, normal) arguments."
      )
  else:
    origin_pt = _nx_to_point3d(origin_or_datum)
    normal_vec = _nx_to_vector3d(normal)
  smart_cls = getattr(NXOpen, "SmartObject", None)
  upd_opt = (
      getattr(smart_cls, "UpdateOption", None)
      if smart_cls is not None
      else None
  )
  within_mod = (
      getattr(upd_opt, "WithinModeling", 0) if upd_opt is not None else 0
  )
  return work_part.Planes.CreatePlane(origin_pt, normal_vec, within_mod)


def nx_create_cylinder(
    work_part,
    origin,
    direction,
    diameter,
    height,
    boolean_type="Create",
    target_body=None,
):
  feat_mod = getattr(NXOpen, "Features", None)
  null_feat = (
      getattr(getattr(feat_mod, "Feature", None), "Null", None)
      if feat_mod is not None
      else None
  )
  builder = work_part.Features.CreateCylinderBuilder(null_feat)
  try:
    cyl_cls = (
        getattr(feat_mod, "CylinderBuilder", None)
        if feat_mod is not None
        else None
    )
    cyl_types = (
        getattr(cyl_cls, "Types", None) if cyl_cls is not None else None
    )
    axis_type = (
        getattr(cyl_types, "AxisDiameterAndHeight", None)
        if cyl_types is not None
        else None
    )
    if axis_type is not None and hasattr(builder, "Type"):
      builder.Type = axis_type
    builder.Origin = _nx_to_point3d(origin)
    builder.Direction = _nx_to_vector3d(direction)
    if hasattr(builder, "Diameter") and hasattr(
        builder.Diameter, "RightHandSide"
    ):
      builder.Diameter.RightHandSide = str(diameter)
    else:
      builder.Diameter = str(diameter)
    if hasattr(builder, "Height") and hasattr(builder.Height, "RightHandSide"):
      builder.Height.RightHandSide = str(height)
    else:
      builder.Height = str(height)
    if hasattr(builder, "BooleanOption"):
      builder.BooleanOption.Type = _nx_resolve_geom_boolean_type(boolean_type)
      if target_body is not None and hasattr(
          builder.BooleanOption, "SetTargetBodies"
      ):
        targets = _nx_unwrap_bodies(target_body)
        if not targets:
          raise ValueError(
              f"target_body resolved to no NXOpen.Body for {boolean_type!r}."
          )
        builder.BooleanOption.SetTargetBodies(targets)
    if hasattr(builder, "CommitFeature"):
      return builder.CommitFeature()
    return builder.Commit()
  finally:
    if builder is not None and hasattr(builder, "Destroy"):
      builder.Destroy()


def nx_create_block(
    work_part,
    origin,
    dx,
    dy,
    dz,
    boolean_type="Create",
    target_body=None,
):
  feat_mod = getattr(NXOpen, "Features", None)
  null_feat = (
      getattr(getattr(feat_mod, "Feature", None), "Null", None)
      if feat_mod is not None
      else None
  )
  builder = work_part.Features.CreateBlockFeatureBuilder(null_feat)
  try:
    builder.SetOriginAndLengths(
        _nx_to_point3d(origin), str(dx), str(dy), str(dz)
    )
    if hasattr(builder, "BooleanOption"):
      builder.BooleanOption.Type = _nx_resolve_geom_boolean_type(boolean_type)
      if target_body is not None and hasattr(
          builder.BooleanOption, "SetTargetBodies"
      ):
        targets = _nx_unwrap_bodies(target_body)
        if not targets:
          raise ValueError(
              f"target_body resolved to no NXOpen.Body for {boolean_type!r}."
          )
        builder.BooleanOption.SetTargetBodies(targets)
    if hasattr(builder, "CommitFeature"):
      return builder.CommitFeature()
    return builder.Commit()
  finally:
    if builder is not None and hasattr(builder, "Destroy"):
      builder.Destroy()


def _nx_unwrap_bodies(obj):
  # Unwraps NXOpen BodyFeature / BodyCollection / nested iterables into a flat
  # list of NXOpen.Body instances suitable for CreateRuleBodyDumb.
  if obj is None:
    return []
  if isinstance(obj, (list, tuple, set, frozenset)):
    out = []
    for item in obj:
      out.extend(_nx_unwrap_bodies(item))
    return out
  get_bodies = getattr(obj, "GetBodies", None)
  if callable(get_bodies):
    try:
      raw_bodies = list(get_bodies() or ())
    except Exception:
      raw_bodies = []
    return [body for body in raw_bodies if body is not None]
  if not isinstance(obj, (str, bytes)) and not hasattr(obj, "Tag"):
    try:
      iterator = iter(obj)
    except TypeError:
      iterator = None
    if iterator is not None:
      out = []
      for item in iterator:
        out.extend(_nx_unwrap_bodies(item))
      return out
  return [obj]


def _nx_validate_body_list(bodies, role):
  body_cls = getattr(NXOpen, "Body", None)
  if isinstance(body_cls, type):
    for item in bodies:
      if not isinstance(item, body_cls):
        raise TypeError(
            f"nx_boolean {role} expected NXOpen.Body (or BodyFeature exposing"
            f" .GetBodies()), got {type(item).__name__}."
        )


def _nx_rule_fallback_errors():
  errs = [TypeError, ValueError]
  nx_exc = getattr(NXOpen, "NXException", None)
  if isinstance(nx_exc, type) and issubclass(nx_exc, BaseException):
    errs.append(nx_exc)
  return tuple(errs)


def _nx_create_body_dumb_rule(work_part, bodies):
  # Recorded NX journals use the 3-arg overload
  # CreateRuleBodyDumb(bodies, includeSheetBodies, ruleOptions) (unverified on
  # live NX 2412); the 1-arg CreateRuleBodyDumb(bodies) form is live-verified
  # (e3bac309 step 144) and remains the fallback.
  body_list = list(bodies)
  rule_factory = work_part.ScRuleFactory
  create_opts = getattr(rule_factory, "CreateRuleOptions", None)
  if callable(create_opts):
    rule_opts = None
    try:
      rule_opts = create_opts()
      set_inactive = getattr(rule_opts, "SetSelectedFromInactive", None)
      if callable(set_inactive):
        set_inactive(False)
      return rule_factory.CreateRuleBodyDumb(body_list, True, rule_opts)
    except _nx_rule_fallback_errors():
      pass
    finally:
      dispose_fn = getattr(rule_opts, "Dispose", None)
      if callable(dispose_fn):
        dispose_fn()
  return rule_factory.CreateRuleBodyDumb(body_list)


def nx_boolean(work_part, target_body, tool_bodies, op="Unite"):
  targets = _nx_unwrap_bodies(target_body)
  if not targets:
    raise ValueError("nx_boolean requires a target body.")
  _nx_validate_body_list(targets, "target_body")
  if len(targets) > 1:
    raise ValueError(
        f"nx_boolean target_body resolved to {len(targets)} bodies; NX booleans"
        " take exactly one target body (pass the intended NXOpen.Body)."
    )
  target_body = targets[0]
  tools = _nx_unwrap_bodies(tool_bodies)
  if not tools:
    raise ValueError("nx_boolean requires at least one tool body.")
  _nx_validate_body_list(tools, "tool_bodies")
  feat_mod = getattr(NXOpen, "Features", None)
  null_bf = (
      getattr(getattr(feat_mod, "BooleanFeature", None), "Null", None)
      if feat_mod is not None
      else None
  )
  builder = work_part.Features.CreateBooleanBuilderUsingCollector(null_bf)
  try:
    builder.Operation = _nx_resolve_feature_boolean_type(op)
    if hasattr(builder, "TargetBodyCollector"):
      target_col = work_part.ScCollectors.CreateCollector()
      target_rule = _nx_create_body_dumb_rule(work_part, [target_body])
      target_col.ReplaceRules([target_rule], False)
      builder.TargetBodyCollector = target_col
    elif hasattr(builder, "Targets") and hasattr(builder.Targets, "Add"):
      builder.Targets.Add(target_body)
    elif hasattr(builder, "Target"):
      builder.Target = target_body
    if hasattr(builder, "ToolBodyCollector"):
      tool_col = work_part.ScCollectors.CreateCollector()
      tool_rule = _nx_create_body_dumb_rule(work_part, tools)
      tool_col.ReplaceRules([tool_rule], False)
      builder.ToolBodyCollector = tool_col
    elif hasattr(builder, "Tools") and hasattr(builder.Tools, "Add"):
      builder.Tools.Add(tools)
    try:
      if hasattr(builder, "CommitFeature"):
        return builder.CommitFeature()
      return builder.Commit()
    except Exception as exc:
      t_bbox = _nx_try_ask_bbox(target_body)
      tool_bboxes = [_nx_try_ask_bbox(tb) for tb in tools]
      if t_bbox is not None or any(b is not None for b in tool_bboxes):
        raise RuntimeError(
            f"{exc} | nx_boolean bbox diagnostic: op={op!r}, "
            f"target_bbox={t_bbox}, tool_bboxes={tool_bboxes}"
        ) from exc
      raise
  finally:
    if builder is not None and hasattr(builder, "Destroy"):
      builder.Destroy()


def nx_save_part_as(part, target_path, overwrite=True):
  target_str = str(target_path or "").strip()
  if not target_str:
    raise ValueError("nx_save_part_as requires a non-empty target_path.")
  if _nx_is_readonly_or_tc_path(target_str):
    raise PermissionError(
        "Refusing to overwrite read-only or Teamcenter cache path: "
        + target_str
    )
  cur_full = str(getattr(part, "FullPath", "") or "").strip()
  same_open_file = bool(
      cur_full
      and os.path.normcase(os.path.abspath(cur_full))
      == os.path.normcase(os.path.abspath(target_str))
  )
  if same_open_file:
    base_part = getattr(NXOpen, "BasePart", None)
    save_comp = getattr(
        getattr(base_part, "SaveComponents", None), "TrueValue", True
    )
    close_after = getattr(
        getattr(base_part, "CloseAfterSave", None), "FalseValue", False
    )
    return part.Save(save_comp, close_after)
  parent_dir = os.path.dirname(os.path.abspath(target_str))
  if parent_dir:
    os.makedirs(parent_dir, exist_ok=True)
  if overwrite and os.path.exists(target_str):
    os.remove(target_str)
  return part.SaveAs(target_str)


def _nx_call_min_dist(modl_gen, obj1_tag, obj2_tag, *extra_args):
  fn = getattr(modl_gen, "MinimumDist3", None)
  if callable(fn):
    if extra_args:
      try:
        return fn(obj1_tag, obj2_tag, *extra_args)
      except TypeError:
        pass
    try:
      return fn(obj1_tag, obj2_tag, 0, [0.0, 0.0, 0.0], 0, [0.0, 0.0, 0.0])
    except TypeError:
      try:
        return fn(1, obj1_tag, obj2_tag, 0, [0.0, 0.0, 0.0], 0, [0.0, 0.0, 0.0])
      except TypeError:
        return fn(obj1_tag, obj2_tag)
  fallback_fn = getattr(modl_gen, "AskMinimumDist", None)
  if callable(fallback_fn):
    if extra_args:
      return fallback_fn(obj1_tag, obj2_tag, *extra_args)
    return fallback_fn(
        obj1_tag, obj2_tag, 0, [0.0, 0.0, 0.0], 0, [0.0, 0.0, 0.0]
    )
  raise AttributeError(
      "NXOpen.UF.ModlGeneral has neither MinimumDist3 nor AskMinimumDist."
  )


def nx_ask_min_dist(obj1_tag_or_obj, obj2_tag_or_obj):
  tag1 = _nx_resolve_tag(obj1_tag_or_obj)
  tag2 = _nx_resolve_tag(obj2_tag_or_obj)
  uf_cls = getattr(getattr(NXOpen, "UF", None), "UFSession", None)
  if uf_cls is None or not hasattr(uf_cls, "GetUFSession"):
    raise RuntimeError("NXOpen.UF.UFSession is unavailable.")
  uf_inst = uf_cls.GetUFSession()
  modl_gen = getattr(uf_inst, "ModlGeneral", None)
  if modl_gen is not None and (
      callable(getattr(modl_gen, "MinimumDist3", None))
      or callable(getattr(modl_gen, "AskMinimumDist", None))
  ):
    return _nx_call_min_dist(modl_gen, tag1, tag2)
  modl = getattr(uf_inst, "Modl", None)
  if modl is not None and hasattr(modl, "AskMinimumDist"):
    return modl.AskMinimumDist(
        tag1, tag2, 0, [0.0, 0.0, 0.0], 0, [0.0, 0.0, 0.0]
    )
  sess_cls = getattr(NXOpen, "Session", None)
  sess_inst = (
      sess_cls.GetSession()
      if sess_cls is not None and hasattr(sess_cls, "GetSession")
      else None
  )
  work_part = getattr(getattr(sess_inst, "Parts", None), "Work", None)
  if work_part is not None and hasattr(work_part, "MeasureManager"):
    mgr = getattr(getattr(NXOpen, "Utilities", None), "NXObjectManager", None)
    obj1 = (
        mgr.Get(tag1)
        if not hasattr(obj1_tag_or_obj, "Tag") and mgr is not None
        else obj1_tag_or_obj
    )
    obj2 = (
        mgr.Get(tag2)
        if not hasattr(obj2_tag_or_obj, "Tag") and mgr is not None
        else obj2_tag_or_obj
    )
    unit_null = getattr(getattr(NXOpen, "Unit", None), "Null", None)
    m_cls = getattr(NXOpen, "MeasureManager", None)
    m_type = getattr(getattr(m_cls, "MeasureType", None), "Minimum", None)
    dist_obj = work_part.MeasureManager.NewDistance(
        unit_null, m_type, obj1, obj2
    )
    return (float(getattr(dist_obj, "Value", 0.0)),)
  raise AttributeError(
      "NXOpen.UF.UFSession has no ModlGeneral.MinimumDist3 or"
      " Modl.AskMinimumDist."
  )


class _NxModlCompatProxy:
  def __init__(self, modl_obj, modl_general_obj=None):
    object.__setattr__(self, "_modl", modl_obj)
    object.__setattr__(self, "_modl_general", modl_general_obj)

  def __getattr__(self, name):
    modl = object.__getattribute__(self, "_modl")
    if modl is not None and hasattr(modl, name):
      return getattr(modl, name)
    mg = object.__getattribute__(self, "_modl_general")
    if (
        name == "AskBoundingBox"
        and mg is not None
        and hasattr(mg, "AskBoundingBox")
    ):
      def _ask_bbox(*args, **kwargs):
        try:
          return mg.AskBoundingBox(*args, **kwargs)
        except TypeError:
          if not args and "object_tag" in kwargs and len(kwargs) == 1:
            return mg.AskBoundingBox(kwargs["object_tag"])
          raise
      return _ask_bbox
    if (
        name == "AskBoundingBoxExact"
        and mg is not None
        and hasattr(mg, "AskBoundingBoxExact")
    ):
      def _ask_bbox_exact(*args, **kwargs):
        try:
          return mg.AskBoundingBoxExact(*args, **kwargs)
        except TypeError:
          if not args and "object_tag" in kwargs:
            return mg.AskBoundingBoxExact(
                kwargs["object_tag"], kwargs.get("csys_tag", 0)
            )
          if len(args) == 1 and not kwargs:
            return mg.AskBoundingBoxExact(args[0], 0)
          raise
      return _ask_bbox_exact
    if (
        name == "AskMinimumDist"
        and mg is not None
        and (hasattr(mg, "MinimumDist3") or hasattr(mg, "AskMinimumDist"))
    ):
      def _ask_min_dist(obj1, obj2, *extra_args):
        return _nx_call_min_dist(
            mg, _nx_resolve_tag(obj1), _nx_resolve_tag(obj2), *extra_args
        )
      return _ask_min_dist
    raise AttributeError(
        "NXOpen.UF.Modl object has no attribute " + repr(name)
    )


class _NxUfCompatProxy:
  def __init__(self, uf_sess):
    object.__setattr__(self, "_uf", uf_sess)
    modl_proxy = _NxModlCompatProxy(
        getattr(uf_sess, "Modl", None),
        getattr(uf_sess, "ModlGeneral", None),
    )
    object.__setattr__(self, "_modl_proxy", modl_proxy)

  @property
  def Modl(self):
    return object.__getattribute__(self, "_modl_proxy")

  def __getattr__(self, name):
    uf = object.__getattribute__(self, "_uf")
    if name == "Modeling":
      return object.__getattribute__(self, "_modl_proxy")
    return getattr(uf, name)


def _install_nx2412_compat_shims(nx_mod=None, uf_sess=None):
  target_nx = nx_mod if nx_mod is not None else globals().get("NXOpen")
  target_uf = uf_sess
  if target_uf is None and target_nx is not None:
    try:
      uf_cls = getattr(getattr(target_nx, "UF", None), "UFSession", None)
      if uf_cls is not None and hasattr(uf_cls, "GetUFSession"):
        target_uf = uf_cls.GetUFSession()
    except Exception:
      target_uf = None
  try:
    if target_uf is not None:
      modl = getattr(target_uf, "Modl", None)
      modl_gen = getattr(target_uf, "ModlGeneral", None)
      if modl is not None and modl_gen is not None:
        if not hasattr(modl, "AskBoundingBox") and hasattr(
            modl_gen, "AskBoundingBox"
        ):
          def _modl_ask_bbox(*args, **kwargs):
            try:
              return modl_gen.AskBoundingBox(*args, **kwargs)
            except TypeError:
              if not args and "object_tag" in kwargs and len(kwargs) == 1:
                return modl_gen.AskBoundingBox(kwargs["object_tag"])
              raise
          try:
            setattr(modl, "AskBoundingBox", _modl_ask_bbox)
          except (AttributeError, TypeError):
            try:
              def _modl_ask_bbox_cls(_self, *args, **kwargs):
                return _modl_ask_bbox(*args, **kwargs)
              setattr(type(modl), "AskBoundingBox", _modl_ask_bbox_cls)
            except (AttributeError, TypeError):
              pass
        if not hasattr(modl, "AskMinimumDist") and (
            hasattr(modl_gen, "MinimumDist3")
            or hasattr(modl_gen, "AskMinimumDist")
        ):
          def _modl_ask_min_dist(obj1, obj2, *extra_args):
            return _nx_call_min_dist(
                modl_gen,
                _nx_resolve_tag(obj1),
                _nx_resolve_tag(obj2),
                *extra_args,
            )
          try:
            setattr(modl, "AskMinimumDist", _modl_ask_min_dist)
          except (AttributeError, TypeError):
            try:
              def _modl_ask_min_dist_cls(_self, obj1, obj2, *extra_args):
                return _modl_ask_min_dist(obj1, obj2, *extra_args)
              setattr(type(modl), "AskMinimumDist", _modl_ask_min_dist_cls)
            except (AttributeError, TypeError):
              pass
      uf_mod = getattr(target_nx, "UF", None) if target_nx is not None else None
      if uf_mod is not None and not hasattr(uf_mod, "UFDisp"):
        disp_obj = getattr(target_uf, "Disp", None)
        if disp_obj is not None:
          try:
            setattr(uf_mod, "UFDisp", disp_obj)
          except (AttributeError, TypeError):
            pass
  except Exception:
    pass
  try:
    if target_nx is not None:
      feat_mod = getattr(target_nx, "Features", None)
      fc_cls = (
          getattr(feat_mod, "FeatureCollection", None)
          if feat_mod is not None
          else None
      )
      if fc_cls is not None and not hasattr(fc_cls, "BaseFeatures"):
        try:
          setattr(fc_cls, "BaseFeatures", property(lambda self: list(self)))
        except (AttributeError, TypeError):
          pass
  except Exception:
    pass
  if target_uf is not None:
    try:
      return _NxUfCompatProxy(target_uf)
    except Exception:
      return None
  return None
"""


def check_nxopen_2412_script(python_code: str) -> list[dict[str, Any]]:
  """Runs a `<1ms` AST pre-flight check for NX 2412 Python syntax errors.

  Args:
    python_code: Candidate NXOpen Python script text.

  Returns:
    List of structured issue dicts (`line`, `code`, `message`, `fix`), empty
    when the script passes pre-flight validation.
  """
  if not python_code or not python_code.strip():
    return []
  try:
    tree = ast.parse(python_code)
    compile(tree, "<nxopen_exec>", "exec")
  except SyntaxError as exc:
    line_no = int(exc.lineno or 1)
    near_txt = f" near {exc.text.strip()!r}" if exc.text else ""
    return [{
        "line": line_no,
        "code": "NX2412_SYNTAX_ERROR",
        "message": f"Python SyntaxError before Windows dispatch: {exc.msg}",
        "fix": (
            f"Fix Python syntax on line {line_no}{near_txt} before calling"
            " nx_execute_nxopen_python."
        ),
    }]
  issues: list[dict[str, Any]] = []
  for node in ast.walk(tree):
    if isinstance(node, ast.FormattedValue):
      seg = ast.get_source_segment(python_code, node.value) or ""
      if "\\" in seg:
        issues.append({
            "line": int(getattr(node, "lineno", 1)),
            "code": "NX2412_PY311_FSTRING_BACKSLASH",
            "message": (
                "F-string expression contains a backslash, which raises"
                " SyntaxError on NX 2412's embedded Python 3.11."
            ),
            "fix": (
                "Bind strings or escapes containing backslashes (e.g. `sep ="
                " '\\n'`) to a variable before the f-string instead of placing"
                " them inside `{...}`."
            ),
        })
  return issues


def format_nxopen_2412_preflight_error(
    issues: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
  """Builds a structured error payload for failed NX 2412 AST pre-flight checks."""
  lines = [
      (
          f"- Line {it.get('line', 1)} [{it.get('code', 'NX2412_PREFLIGHT')}]:"
          f" {it.get('message', '')} Fix: {it.get('fix', '')}"
      )
      for it in issues
  ]
  return {
      "status": "error",
      "ok": False,
      "reason": "nxopen_preflight_lint_failed",
      "preflight_lint_failed": True,
      "user_script_error": True,
      "preflight_issues": [dict(it) for it in issues],
      "error": (
          "Pre-flight NX 2412 AST validator blocked script before Windows"
          " dispatch. Fix the flagged issue(s) and retry:\n"
          + "\n".join(lines)
      ),
  }


def _load_pool_daemon_source(filename: str) -> str:
  """Loads an adjacent standalone Windows pool daemon source file."""
  raw_dir = pathlib.Path(__file__).parent
  res_dir = pathlib.Path(__file__).resolve().parent
  candidates = (
      raw_dir / filename,
      res_dir / filename,
      raw_dir / "runtime" / filename,
      res_dir / "runtime" / filename,
      raw_dir.parent / "tool_harness" / filename,
      res_dir.parent / "tool_harness" / filename,
  )
  for cand in candidates:
    try:
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
    except OSError:
      continue
  searched = ", ".join(str(c) for c in candidates)
  raise FileNotFoundError(
      f"Could not locate standalone pool daemon {filename!r}; searched:"
      f" {searched}"
  )


NX_WINDOWS_WORKER_DAEMON_PY = _load_pool_daemon_source("nx_pool_daemon.py")

NX_WINDOWS_WORKER_DAEMON_PY = (
    NX_WINDOWS_WORKER_DAEMON_PY.replace(
        "__GEMCAD_NX_SAFE_HELPERS_SOURCE__",
        repr(NX_SAFE_HELPERS_SOURCE),
        1,
    )
    .replace(
        "__GEMCAD_NX_ERROR_ENRICHER_SOURCE__",
        repr(NX_ERROR_ENRICHER_SOURCE),
        1,
    )
    .replace(
        "__GEMCAD_NX_WARM_HEADLESS_HOST_PY__",
        repr(_load_runtime_script_source("nx_warm_headless_host.py")),
        1,
    )
    .replace(
        '"__GEMCAD_RUNTIME_INTROSPECT_SOURCE__"',
        repr(_load_runtime_script_source("runtime_introspect.py")),
        1,
    )
    .replace(
        "__GEMCAD_NX_LIVE_WRAPPER_HELPERS_SOURCE__",
        repr(_load_runtime_script_source("nx_live_wrapper_helpers.py")),
        1,
    )
    .replace(
        "__GEMCAD_NX_LIVE_WRAPPER_BODY_SOURCE__",
        repr(_load_runtime_script_source("nx_live_wrapper.py")),
        1,
    )
    .replace(
        "__GEMCAD_NX_COLD_JOURNAL_WRAPPER_TEMPLATE__",
        repr(_load_runtime_script_source("nx_cold_journal_wrapper.py")),
        1,
    )
    .replace(
        "__GEMCAD_NX_OPTIMIZE_EXPRESSIONS_JOURNAL_TEMPLATE__",
        repr(_load_runtime_script_source("nx_optimize_expressions_journal.py")),
        1,
    )
)

_NX_DAEMON_HASH = hashlib.sha256(
    NX_WINDOWS_WORKER_DAEMON_PY.encode("utf-8")
).hexdigest()[:12]
NX_DAEMON_VERSION = f"v13_gemcad_nx2412_{_NX_DAEMON_HASH}"  # pylint: disable=invalid-name
NX_WINDOWS_WORKER_DAEMON_PY = re.sub(
    r'^DAEMON_VERSION = "[^"]+"',
    f"DAEMON_VERSION = {NX_DAEMON_VERSION!r}",
    NX_WINDOWS_WORKER_DAEMON_PY,
    count=1,
    flags=re.MULTILINE,
)


def _auto_crop_png_in_place(
    png_path: str,
    pad_fraction: float = 0.04,
    bg_tolerance: int = 12,
) -> bool:
  """Trims uniform background borders from `png_path` with ~4% padding.

  Args:
    png_path: Local path to the PNG image to crop in place.
    pad_fraction: Border padding fraction relative to image dimensions.
    bg_tolerance: Max per-channel RGB delta considered background.

  Returns:
    True if the image was cropped and overwritten; False (no-op) when Pillow is
    unavailable, the file is unreadable, the border is not uniform, or the
    image is solid or already tightly cropped.
  """
  if not png_path or not os.path.isfile(png_path):
    return False
  try:
    pil_image = importlib.import_module("PIL.Image")
    pil_chops = importlib.import_module("PIL.ImageChops")
  except Exception:  # pylint: disable=broad-exception-caught
    return False
  try:
    with pil_image.open(png_path) as raw_img:
      rgb = raw_img.convert("RGB")
      w, h = rgb.size
      if w <= 2 or h <= 2:
        return False
      corners = (
          rgb.getpixel((0, 0)),
          rgb.getpixel((w - 1, 0)),
          rgb.getpixel((0, h - 1)),
          rgb.getpixel((w - 1, h - 1)),
      )
      bg = corners[0]
      matching_corners = sum(
          1
          for c in corners
          if max(abs(c[0] - bg[0]), abs(c[1] - bg[1]), abs(c[2] - bg[2]))
          <= bg_tolerance
      )
      if matching_corners < 3:
        return False
      bg_img = pil_image.new("RGB", (w, h), bg)
      diff = pil_chops.difference(rgb, bg_img)
      mask = diff.convert("L").point(lambda p: 255 if p > bg_tolerance else 0)
      bbox = mask.getbbox()
      if bbox is None:
        return False
      pad_x = max(1, int(round(w * max(0.0, float(pad_fraction)))))
      pad_y = max(1, int(round(h * max(0.0, float(pad_fraction)))))
      left = max(0, bbox[0] - pad_x)
      top = max(0, bbox[1] - pad_y)
      right = min(w, bbox[2] + pad_x)
      bottom = min(h, bbox[3] + pad_y)
      if (
          (left, top, right, bottom) == (0, 0, w, h)
          or right <= left
          or bottom <= top
      ):
        return False
      cropped = raw_img.crop((left, top, right, bottom))
      cropped.save(png_path, format="PNG")
      return True
  except Exception:  # pylint: disable=broad-exception-caught
    return False


@dataclasses.dataclass
class NxStatefulSession:
  """Stateful Siemens NX 2412 (`NXOpen`) 16-tool worker lease for GemCAD & XBox."""

  worker_ports: Sequence[int] = DEFAULT_WORKER_PORTS
  lock_dir: str = LOCK_DIR
  scratch_dir: str = ""
  preferred_slot: int = -1
  client_user: str = ""
  windows_host: str = ""

  def __post_init__(self) -> None:
    self._leased_slot: int = -1
    self._leased_port: int = 0
    self._lock_fd: Any = None
    self._active_part_path: str = ""
    self._headless_sandbox_last_part: str = ""
    self._material_name: str = "AL6061_T6"
    self._density_kg_m3: float = 2700.0
    self._youngs_modulus_mpa: float = 68900.0
    self._poissons_ratio: float = 0.33
    self._ui_first_bias: bool = True
    self._attach_live_mode: bool = False
    self._attached_pid: int = 0
    self._verified_healthy_ports: tuple[float, frozenset[int]] = (
        0.0,
        frozenset(),
    )
    self.client_user = resolve_caller_ldap(self.client_user)
    if not self.scratch_dir:
      self.scratch_dir = tempfile.mkdtemp(prefix="gemcad_nx_")
    os.makedirs(self.scratch_dir, exist_ok=True)
    os.makedirs(self.lock_dir, exist_ok=True)

  @property
  def leased_port(self) -> int:
    return self._leased_port

  @property
  def leased_slot(self) -> int:
    return self._leased_slot

  def _send_best_effort_detach(self, timeout_s: float = 3.5) -> bool:
    """Sends bounded best-effort `POST /detach` before releasing a live slot."""
    if self._leased_port <= 0 or not bool(
        getattr(self, "_attach_live_mode", False)
    ):
      return False
    prev_pid = int(getattr(self, "_attached_pid", 0) or 0)
    self._attach_live_mode = False
    self._attached_pid = 0
    payload: dict[str, Any] = {"prev_pid": prev_pid} if prev_pid > 0 else {}
    try:
      resp = self._rpc("POST", "/detach", payload, timeout=timeout_s)
      return bool(isinstance(resp, dict) and resp.get("status") == "ok")
    except Exception:  # pylint: disable=broad-exception-caught
      return False

  def close(self, *, send_detach: bool = True) -> None:
    """Detaches live session (best-effort) and releases the NX worker slot lock."""
    if (
        send_detach
        and self._leased_port > 0
        and bool(getattr(self, "_attach_live_mode", False))
    ):
      self._send_best_effort_detach(timeout_s=3.5)
    else:
      self._attach_live_mode = False
      self._attached_pid = 0
    if self._lock_fd is not None:
      _funlock(self._lock_fd)
      try:
        self._lock_fd.close()
      except OSError:
        pass
      self._lock_fd = None
    self._leased_slot = -1
    self._leased_port = 0
    self._verified_healthy_ports = (0.0, frozenset())
    self._uplink_active_cold_boot_retry: bool = False

  def _ensure_lease(self) -> int:
    if self._leased_port > 0:
      return self._leased_port
    health_timeout_s = 2.0
    raw_timeout = os.environ.get("GEMCAD_NX_LEASE_HEALTH_TIMEOUT_S", "").strip()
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

    verified_ts, verified_ports = getattr(
        self, "_verified_healthy_ports", (0.0, frozenset())
    )
    recently_verified = (
        verified_ports
        if (verified_ts > 0.0 and (time.monotonic() - verified_ts) < 5.0)
        else frozenset()
    )

    def _classify_probe_error(exc: BaseException) -> str:
      if isinstance(exc, urllib.error.HTTPError):
        raw_body = ""
        try:
          raw_body = exc.read().decode("utf-8", "replace")
        except OSError:
          pass
        if exc.code == 503 and "uplink_client_disconnected" in raw_body.lower():
          return "uplink_client_disconnected"
        if exc.code == 504:
          return "timeout"
        return f"http_{exc.code}"
      if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
      if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)) or (
            "timed out" in str(reason or exc).lower()
        ):
          return "timeout"
      return "refused"

    def _run_probe_pass(
        probe_candidates: Sequence[tuple[int, int, Any]], timeout_s: float
    ) -> tuple[bool, list[tuple[int, int, Any]], bool]:
      def _probe_health(port_num: int) -> tuple[bool, str]:
        try:
          req = urllib.request.Request(
              f"http://127.0.0.1:{port_num}/health",
              headers=_nx_loopback_headers(self.client_user),
              method="GET",
          )
          with _LOOPBACK_OPENER.open(req, timeout=timeout_s) as resp:
            return (resp.status == 200), (
                "ok" if resp.status == 200 else f"http_{resp.status}"
            )
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
          return False, _classify_probe_error(exc)

      nonlocal selected_fd
      timed_out: list[tuple[int, int, Any]] = []
      saw_uplink_disc = False
      executor = futures.ThreadPoolExecutor(max_workers=len(probe_candidates))
      try:
        candidate_futs = [
            (idx, port, fd, executor.submit(_probe_health, port))
            for idx, port, fd in probe_candidates
        ]
        deadline = time.monotonic() + timeout_s
        for idx, port, fd, fut in candidate_futs:
          remaining_s = max(0.0, deadline - time.monotonic())
          try:
            healthy, status_tag = fut.result(timeout=remaining_s)
          except futures.TimeoutError:
            healthy, status_tag = False, "timeout"
          if healthy:
            self._leased_slot = idx
            self._leased_port = port
            self._lock_fd = fd
            selected_fd = fd
            return True, timed_out, saw_uplink_disc
          if status_tag == "uplink_client_disconnected":
            saw_uplink_disc = True
          elif status_tag == "timeout":
            timed_out.append((idx, port, fd))
      finally:
        executor.shutdown(wait=False, cancel_futures=True)
      return False, timed_out, saw_uplink_disc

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
        if port in recently_verified:
          self._leased_slot = idx
          self._leased_port = port
          self._lock_fd = fd
          selected_fd = fd
          candidates.append((idx, port, fd))
          return port
        candidates.append((idx, port, fd))

      if candidates:
        leased, timed_out_candidates, saw_uplink_disconnected = _run_probe_pass(
            candidates, health_timeout_s
        )
        if leased:
          return self._leased_port
        # A loopback socket accepted /health and timed out waiting for a cold
        # Windows daemon boot; perform one bounded cold-boot grace pass unless
        # an explicit GEMCAD_NX_LEASE_HEALTH_TIMEOUT_S override requested
        # fail-fast timing.
        if (
            not raw_timeout
            and bool(getattr(self, "_uplink_active_cold_boot_retry", False))
            and timed_out_candidates
            and not saw_uplink_disconnected
        ):
          leased, timed_out_candidates, retry_disc = _run_probe_pass(
              timed_out_candidates, 6.5
          )
          saw_uplink_disconnected = saw_uplink_disconnected or retry_disc
          if leased:
            return self._leased_port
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
          "No reachable Siemens NX 2412 worker slots on ports "
          f"{list(self.worker_ports)} (GemCAD Windows uplink broker is active "
          "but no Windows `gemcad-connect` client is connected: "
          "uplink_client_disconnected). Run `gemcad-connect` in Windows "
          "PowerShell or Command Prompt."
      )
    if timed_out_candidates:
      raise RuntimeError(
          "No reachable Siemens NX 2412 worker slots on ports "
          f"{list(self.worker_ports)} (worker bridge accepted connections but "
          "`/health` timed out; Windows worker daemon may still be "
          "cold-starting or hung). Retry once or inspect your Windows "
          "`gemcad-connect` console."
      )
    raise RuntimeError(
        "No reachable Siemens NX 2412 worker slots on ports "
        f"{list(self.worker_ports)}. Run `gemcad_setup(adapter='nx')` or "
        "`gemcad-connect`."
    )

  def _rpc(
      self,
      method: str,
      path: str,
      payload: Mapping[str, Any] | None = None,
      timeout: float | None = None,
  ) -> dict[str, Any]:
    port = self._ensure_lease()
    url = f"http://127.0.0.1:{port}{path}"
    eff_payload = dict(payload or {})
    max_http_s = (
        _resolve_env_positive_float(
            "GEMCAD_NX_MAX_TIMEOUT_S", MAX_NX_TIMEOUT_CEILING_S, minimum_s=5.0
        )
        + DEFAULT_NX_HTTP_TIMEOUT_MARGIN_S
    )
    default_http_s = min(
        _resolve_env_positive_float(
            "GEMCAD_NX_DEFAULT_TIMEOUT_S",
            DEFAULT_NX_JOURNAL_TIMEOUT_S,
            minimum_s=5.0,
        )
        + DEFAULT_NX_HTTP_TIMEOUT_MARGIN_S,
        max_http_s,
    )
    if timeout is not None:
      parsed_t = _normalize_optional_timeout(timeout, minimum_s=0.5)
      eff_timeout = (
          min(parsed_t, max_http_s) if parsed_t is not None else default_http_s
      )
    elif "timeout_s" in eff_payload:
      req_t = _normalize_optional_timeout(eff_payload.get("timeout_s"))
      eff_timeout = (
          min(req_t + DEFAULT_NX_HTTP_TIMEOUT_MARGIN_S, max_http_s)
          if req_t is not None
          else default_http_s
      )
    else:
      eff_timeout = default_http_s
    if method == "POST":
      eff_payload.setdefault("client_user", self.client_user)
      eff_payload.setdefault("host_utc_epoch", int(time.time()))
    data = json.dumps(eff_payload).encode("utf-8") if method == "POST" else None
    headers = _nx_loopback_headers(
        self.client_user,
        **{
            "X-GemCad-Host-Utc": str(int(time.time())),
            "X-GemCAD-Timeout-Seconds": (
                "none" if eff_timeout is None else str(eff_timeout)
            ),
        },
    )
    if data is not None:
      headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method=method,
    )
    try:
      with _LOOPBACK_OPENER.open(req, timeout=eff_timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
      raw_body = ""
      try:
        raw_body = exc.read().decode("utf-8", "replace")
      except OSError:
        pass
      if exc.code == 503 and "uplink_client_disconnected" in raw_body.lower():
        self.close(send_detach=False)
      parsed_err: Any = None
      if raw_body:
        try:
          parsed_err = json.loads(raw_body)
        except ValueError:
          parsed_err = None
      if (
          path.startswith("/job_status")
          and 400 <= int(exc.code) < 500
          and int(exc.code) not in (401, 403)
          and isinstance(parsed_err, dict)
      ):
        return parsed_err
      if (
          isinstance(parsed_err, dict)
          and str(parsed_err.get("error") or "").strip()
      ):
        raise RuntimeError(
            f"NX worker HTTP {exc.code}: {str(parsed_err['error']).strip()}"
        ) from exc
      raise
    except (
        TimeoutError,
        socket.timeout,
        urllib.error.URLError,
    ) as exc:
      reason_obj = getattr(exc, "reason", None)
      is_timeout = (
          isinstance(exc, (TimeoutError, socket.timeout))
          or isinstance(reason_obj, (TimeoutError, socket.timeout))
          or "timed out" in str(exc).lower()
      )
      if not is_timeout:
        self.close(send_detach=False)
        raise
      health_diag: dict[str, Any] = {}
      if path != "/health":
        try:
          h_req = urllib.request.Request(
              f"http://127.0.0.1:{port}/health",
              headers=_nx_loopback_headers(self.client_user),
              method="GET",
          )
          with _LOOPBACK_OPENER.open(h_req, timeout=5.0) as h_resp:
            h_parsed = json.loads(h_resp.read().decode("utf-8", "replace"))
            if isinstance(h_parsed, dict):
              health_diag = h_parsed
        except Exception:  # pylint: disable=broad-exception-caught
          health_diag = {}
      action_name = (
          str(eff_payload.get("action") or path)
          if isinstance(eff_payload, dict)
          else str(path)
      )
      probe_path = path.split("?", 1)[0]
      is_status_probe = probe_path in ("/health", "/capabilities")
      if is_status_probe:
        err_msg = (
            f"Siemens NX worker `{probe_path}` probe timed out after"
            f" {eff_timeout:.1f}s waiting for the Windows worker or SSH/Uplink"
            f" bridge to respond (`{probe_path}` is non-blocking): {exc}"
        )
        rem_msg = (
            f"Worker `{probe_path}` probe did not respond; verify the GemCAD"
            " Windows uplink/SSH tunnel by running `gemcad-connect` (or"
            r" `%USERPROFILE%\.local\bin\gemcad-connect.cmd`) on Windows, or"
            " re-run `gemcad_setup(adapter='nx')`."
        )
      else:
        err_msg = (
            f"Siemens NX RPC {action_name!r} timed out after"
            f" {eff_timeout:.1f}s (worker /health"
            f" reachable={bool(health_diag)}): {exc}"
        )
        rem_msg = (
            "Check Siemens NX on Windows for a long Teamcenter load, modal"
            " dialog, or heavy regeneration; if the worker /health probe is"
            " unreachable, run `gemcad-connect` (or"
            r" `%USERPROFILE%\.local\bin\gemcad-connect.cmd`) on Windows."
        )
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_rpc_timeout",
          "timed_out": True,
          "leased_port": port,
          "action": action_name,
          "timeout_s": eff_timeout,
          "worker_health": health_diag,
          "error": err_msg,
          "remediation": rem_msg,
      }
    except (
        http.client.HTTPException,
        OSError,
    ):
      self.close(send_detach=False)
      raise

  def nx_session_info(self, include_live_ui: bool = False) -> dict[str, Any]:
    """Inspects Siemens NX 2412 worker lease health, `UGII_BASE_DIR`, live `ugraf.exe` UX state, and optional live `SelectionManager`/`WorkView` context.

    Args:
      include_live_ui: If `True` and `ugraf.exe` is running, queries the live
        in-process UI bridge for active `SelectionManager` selections,
        `WorkView` camera orientation, and `Part Navigator` features.
    """
    health = self._rpc("GET", "/health", timeout=12.0)
    ux_pref = (
        dict(health.get("ux_preference"))
        if isinstance(health.get("ux_preference"), dict)
        else {}
    )
    live_running = bool(
        ux_pref.get("live_ugraf_running")
        or health.get("live_ugraf_running")
        or ux_pref.get("live_ugraf_pids")
        or ux_pref.get("live_ugraf_window_titles")
    )
    win_titles = list(ux_pref.get("live_ugraf_window_titles") or [])
    recent_hist = list(ux_pref.get("recent_history_parts") or [])
    if live_running and win_titles:
      parsed_win = parse_nx_window_part_info(
          win_titles, recent_history_parts=recent_hist
      )
    else:
      parsed_win = {
          "open_part_name": "",
          "open_part_title": "",
          "live_active_part": "",
      }
    if live_running:
      live_part = str(
          ux_pref.get("live_active_part")
          or parsed_win["live_active_part"]
          or health.get("live_active_part")
          or ""
      ).strip()
      if (
          not live_part
          and not win_titles
          and getattr(self, "_active_part_path", "")
      ):
        live_part = str(getattr(self, "_active_part_path", ""))
    else:
      live_part = ""

    headless_last = str(
        getattr(self, "_headless_sandbox_last_part", "")
        or health.get("headless_sandbox_last_part")
        or ""
    )
    out: dict[str, Any] = {
        "status": "ok",
        "leased_slot": self._leased_slot,
        "leased_port": self._leased_port,
        "scratch_dir": self.scratch_dir,
        "active_part_path": live_part,
        "live_active_part": live_part,
        "headless_sandbox_last_part": headless_last,
        "ux_preference": ux_pref,
        "worker_health": health,
    }
    if include_live_ui:
      try:
        probe = self._rpc(
            "POST", "/rpc", {"action": "live_ui_probe"}, timeout=25.0
        )
        out["live_ui_probe"] = probe
        out["selection_context"] = probe.get("selection_context", {})
        out["work_view"] = probe.get("work_view", {})
        p_ctx = probe.get("part_context", {})
        out["part_context"] = p_ctx
        out["features"] = probe.get("features", [])
        if (
            isinstance(p_ctx, Mapping)
            and str(p_ctx.get("full_path") or "").strip()
        ):
          exact_fp = str(p_ctx["full_path"]).strip()
          out["active_part_path"] = exact_fp
          out["live_active_part"] = exact_fp
      except Exception as exc:  # pylint: disable=broad-exception-caught
        out["live_ui_probe"] = {"status": "warning", "note": str(exc)}
    return out

  def nx_entitlement_audit(
      self,
      probe_flexnet: bool = True,
      force_refresh: bool = False,
  ) -> dict[str, Any]:
    r"""Audits Siemens NX 2412 binaries (`ugraf.exe`, `run_journal.exe`, `step214ug.exe`) and `SPLM_LICENSE_SERVER` seats.

    Args:
      probe_flexnet: Whether to run `UGFLEXLM\lmutil.exe lmstat` against
        configured `SPLM_LICENSE_SERVER` endpoints.
      force_refresh: Whether to bypass the 60s daemon FlexNet probe cache and
        run a fresh `lmutil lmstat` check.

    Returns:
      Entitlement audit status, license remediation info, and capabilities.
    """
    query_parts = []
    if not probe_flexnet:
      query_parts.append("probe_flexnet=0")
    if force_refresh:
      query_parts.append("force_refresh=1")
    path = (
        f"/capabilities?{'&'.join(query_parts)}"
        if query_parts
        else "/capabilities"
    )
    try:
      caps = self._rpc("GET", path, timeout=45.0 if probe_flexnet else 15.0)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      diag = classify_nx_transport_exception(
          exc, windows_host=getattr(self, "windows_host", "")
      )
      if diag is not None:
        return {
            **diag,
            "dspa_vpn_tunnel_remediation": build_dspa_vpn_tunnel_remediation_info({}),
            "capabilities": {},
        }
      raise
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
    dspa_rem = build_dspa_vpn_tunnel_remediation_info(caps)
    if isinstance(caps, dict):
      caps.setdefault("dspa_vpn_tunnel_remediation", dspa_rem)
    out_status = "ok"
    if caps_failed:
      out_status = (
          caps_status
          if caps_status in ("worker_unreachable", "needs_ssh_reconnect")
          else "error"
      )
    out: dict[str, Any] = {
        "status": out_status,
        "stale_ds_sys_lic_tunnel": dspa_rem["stale_ds_sys_lic_tunnel"],
        "dspa_vpn_tunnel_remediation": dspa_rem,
        "capabilities": caps,
    }
    if caps_failed:
      out["ok"] = False
      for err_key in (
          "error_code",
          "error",
          "http_code",
          "note",
          "remediation",
      ):
        if caps_dict.get(err_key) not in (None, ""):
          out[err_key] = caps_dict[err_key]
      if "error" not in out:
        out["error"] = str(
            caps_dict.get("note")
            or caps_dict.get("error_code")
            or "Windows NX worker bridge audit failed."
        )
    return out

  def nx_new_or_open_document(
      self,
      model_name: str = "nx_model.prt",
      windows_file_path: str = "",
      units: str = "millimeters",
      open_in_gui: bool | None = None,
      headless: bool = False,
      timeout_s: float | None = None,
      seed_starter_block: bool = False,
  ) -> dict[str, Any]:
    """Creates or opens a Siemens NX `.prt` or `.stp` model in `C:\\NXWork` and (by default on desktop NX hosts) opens/routes it into the live `NX - Modeling` GUI window via `ugs_router.exe`.

    Args:
      model_name: Target `.prt` model filename to create or activate in
        `C:\\NXWork`.
      windows_file_path: Optional full Windows `.prt` path to open directly.
      units: Model units (`'millimeters'` or `'inches'`).
      open_in_gui: Whether to open/focus the `.prt` inside the interactive
        `ugraf.exe` (`NX - Modeling`) window. Defaults to `True` when the user
        has Siemens NX installed or open on their desktop (`ui_first_bias`),
        unless `headless=True`.
      headless: Set `True` to explicitly run headlessly (`run_journal.exe` only)
        without opening or focusing the interactive `ugraf.exe` GUI (useful for
        background parameter sweeps, batch checks, or automated benchmarks).
      timeout_s: Optional explicit timeout in seconds (bounded by the NX timeout
        ceiling).
      seed_starter_block: If `True`, seeds a starter block solid when the part
        has no solid bodies. Defaults to `False` (clean empty part).
    """
    clean_name = os.path.basename((model_name or "").strip() or "nx_model.prt")
    if not clean_name.lower().endswith(".prt"):
      clean_name += ".prt"
    target_path = (
        windows_file_path or ""
    ).strip() or f"C:\\NXWork\\{clean_name}"
    opening_existing = bool((windows_file_path or "").strip())
    should_save = bool(seed_starter_block or not opening_existing)
    if headless:
      eff_open_in_gui = False
    elif open_in_gui is not None:
      eff_open_in_gui = bool(open_in_gui)
    else:
      eff_open_in_gui = bool(getattr(self, "_ui_first_bias", True))
    starter_block_snippet = (
        "if '_gemcad_ensure_solid_body' in globals():\n"
        "  _gemcad_ensure_solid_body(session)\n"
        if seed_starter_block
        else ""
    )
    journal = f"""
import os
import NXOpen

target_p = {target_path!r}
os.makedirs(os.path.dirname(target_p), exist_ok=True)
_existed_before = os.path.isfile(target_p) and os.path.getsize(target_p) > 10000
if '_gemcad_open_or_activate_part' in globals():
  base_part = _gemcad_open_or_activate_part(
      session,
      target_p,
      units={units!r},
      create_if_missing=True,
      make_displayed=True,
      protect_user_session=globals().get('protect_user_session', True),
  )
elif session.Parts.Work is not None and os.path.normcase(getattr(session.Parts.Work, 'FullPath', '')) == os.path.normcase(target_p):
  base_part = session.Parts.Work
elif _existed_before:
  try:
    os.chmod(target_p, 0o666)
    base_part, _ = session.Parts.OpenBaseDisplay(target_p)
  except Exception:
    base_part = session.Parts.Work
else:
  if os.path.isfile(target_p):
    try:
      os.chmod(target_p, 0o666)
      os.remove(target_p)
    except OSError:
      pass
  _u_enum = (
      NXOpen.BasePart.Units.Inches
      if str({units!r}).strip().lower().startswith("in")
      else NXOpen.BasePart.Units.Millimeters
  )
  base_part = session.Parts.NewBaseDisplay(target_p, _u_enum)
_gemcad_skip_epilogue_save = bool(_existed_before and not {bool(seed_starter_block)!r})
if not _existed_before and not {should_save!r}:
  _wp_new = getattr(getattr(session, 'Parts', None), 'Work', None) or base_part
  if _wp_new is not None and not bool(getattr(_wp_new, 'IsDisposed', False)):
    try:
      _wp_new.Save(NXOpen.BasePart.SaveComponents.TrueValue, NXOpen.BasePart.CloseAfterSave.FalseValue)
    except Exception:
      pass
{starter_block_snippet}work_part = session.Parts.Work
result = {{
    "model_file_name": os.path.basename(target_p),
    "saved_part_path": target_p,
    "units": {units!r},
}}
"""
    res = self.nx_execute_nxopen_journal(
        journal_python_code=journal,
        windows_part_path=target_path,
        save_part=should_save,
        open_in_gui=eff_open_in_gui,
        headless=headless,
        timeout_s=timeout_s,
    )
    if headless or (open_in_gui is not None and not open_in_gui):
      self._headless_sandbox_last_part = target_path
    else:
      self._active_part_path = target_path
    return res

  def nx_execute_nxopen_journal(
      self,
      journal_python_code: str = "",
      windows_part_path: str = "",
      linux_part_path: str = "",
      save_part: bool | None = None,
      journal_code: str = "",
      python_code: str = "",
      open_in_gui: bool | None = None,
      headless: bool = False,
      prefer_live_ugraf: bool | None = None,
      undo_label: str = "",
      undo_last: bool = False,
      timeout_s: float | None = None,
      skip_preflight_lint: bool = False,
      job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes native `NXOpen` Python code (`STRICT_REAL_SOLVE = True`) with named `UndoMark` (`Ctrl+Z`) and live `ugraf.exe` in-process / `ugs_router.exe` sync.

    Args:
      journal_python_code: Python code importing/using `NXOpen`, `session`,
        `work_dir`, `active_part_path`, and populating `result` dict.
      windows_part_path: Optional `.prt` file on Windows to set as
        `active_part_path`.
      linux_part_path: Optional `.prt` file on Linux/CitC to upload into the NX
        sandbox before running.
      save_part: Whether to save the active `Work` part on completion. Defaults
        to `None` (auto: `False` in live `attach_live` GUI sessions so edits
        stay in memory with `Ctrl+Z` until saved; `True` in headless or
        `ugs_router.exe` staging mode).
      journal_code: Optional alias for `journal_python_code`.
      python_code: Optional alias for `journal_python_code`.
      open_in_gui: Whether to open/sync the `.prt` into the interactive
        `ugraf.exe` (`NX - Modeling`) window. Defaults to `True` unless
        `headless=True` or `save_part=False` (read-only query).
      headless: Set `True` to explicitly run in headless batch mode without
        touching or launching the interactive `ugraf.exe` GUI.
      prefer_live_ugraf: If `True` (default when `ui_first_bias` is active and
        `not headless`), executes inside the already-running `ugraf.exe` UI
        session when a `Modeling` window is active, reading `SelectionManager`
        and keeping `UndoMark` (`Ctrl+Z`) history live.
      undo_label: Visible undo mark label shown in Siemens NX `Edit -> Undo
        List` (`session.SetUndoMark`).
      undo_last: Set `True` to undo the last visible `GemCAD` undo mark
        (`session.UndoToLastVisibleMark()`).
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded so long NXOpen operations can complete).
      skip_preflight_lint: Only set `True` if a confirmed false positive blocks
        a valid script (default `False`).
      job_id: Optional async job identifier returned by a prior `in_progress`
        handoff. Performs a lock-free `/job_status` poll without re-executing
        the journal.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running journal off to non-error `in_progress` + `job_id` polling
        (caller values capped at `60s`; daemon default `45s` via
        `GEMCAD_NX_SYNC_WAIT_S`).
    """
    clean_job_id = str(job_id or "").strip()
    if clean_job_id:
      res: dict[str, Any] = self._poll_nx_job_status(
          clean_job_id,
          sync_wait_s=sync_wait_s,
          default_poll_wait_s=0.0,
      )
      if isinstance(res, dict) and res.get("status") in (
          "in_progress",
          "session_busy",
      ):
        return res
      if isinstance(res, dict) and int(res.get("ugraf_pid") or 0) > 0:
        self._attached_pid = int(res["ugraf_pid"])
      inner = res.get("result") if isinstance(res.get("result"), dict) else {}
      if isinstance(res, dict):
        nested_err = _extract_nx_result_error(res, inner)
        res_ok = res.get("ok", True)
        if nested_err and (
            not (isinstance(res_ok, bool) and not res_ok)
            or not res.get("error")
        ):
          res["status"] = "error"
          res["ok"] = False
          res.setdefault("reason", "user_script_error")
          res["user_script_error"] = True
          res["error"] = nested_err
        if res.get("error"):
          res["error"] = enrich_nxopen_error_message(
              str(res["error"]),
              str(res.get("traceback") or inner.get("traceback") or ""),
              "",
          )
        _hoist_nx_runtime_introspection(res, inner)
      saved_out = str(inner.get("saved_part_path") or "").strip()
      if saved_out:
        if headless:
          self._headless_sandbox_last_part = saved_out
        else:
          self._active_part_path = saved_out
      return res
    if undo_last:
      return self._rpc("POST", "/rpc", {"action": "undo_last"})
    norm_timeout = _normalize_optional_timeout(timeout_s)
    eff_code = (
        (journal_python_code or "").strip()
        or (journal_code or "").strip()
        or (python_code or "").strip()
    )
    if not skip_preflight_lint and eff_code:
      lint_issues = check_nxopen_2412_script(eff_code)
      if lint_issues:
        return format_nxopen_2412_preflight_error(lint_issues)
    b64 = ""
    part_name = "nx_staged_part.prt"
    if linux_part_path and os.path.isfile(linux_part_path):
      b64 = base64.b64encode(pathlib.Path(linux_part_path).read_bytes()).decode(
          "ascii"
      )
      part_name = os.path.basename(linux_part_path)

    save_intent_for_gui = True if save_part is None else bool(save_part)
    if headless:
      should_open_in_gui = False
    elif open_in_gui is not None:
      should_open_in_gui = bool(open_in_gui)
    else:
      should_open_in_gui = bool(
          save_intent_for_gui and getattr(self, "_ui_first_bias", True)
      )
    norm_req_p = str(windows_part_path or "").strip().replace("/", "\\").lower()
    norm_act_p = (
        str(getattr(self, "_active_part_path", "") or "")
        .strip()
        .replace("/", "\\")
        .lower()
    )
    same_or_no_part_override = (
        not norm_req_p or not norm_act_p or norm_req_p == norm_act_p
    )
    should_prefer_live = (
        False
        if (
            headless
            or (
                open_in_gui is not None
                and not open_in_gui
                and prefer_live_ugraf is None
            )
            or bool(b64 and not should_open_in_gui)
        )
        else (
            bool(prefer_live_ugraf)
            if prefer_live_ugraf is not None
            else bool(
                getattr(self, "_ui_first_bias", True) and should_open_in_gui
            )
        )
    )
    is_headless_call = bool(
        headless or (not should_open_in_gui and not should_prefer_live)
    )
    if windows_part_path:
      eff_win_path = windows_part_path
    elif is_headless_call:
      eff_win_path = getattr(
          self, "_headless_sandbox_last_part", ""
      ) or getattr(self, "_active_part_path", "")
    else:
      eff_win_path = getattr(self, "_active_part_path", "")
    require_live_ugraf = bool(
        (getattr(self, "_attach_live_mode", False) or bool(prefer_live_ugraf))
        and should_prefer_live
        and not is_headless_call
        and not b64
        and same_or_no_part_override
    )
    eff_save_part = (
        bool(save_part) if save_part is not None else (not require_live_ugraf)
    )
    epilogue = ""
    if eff_save_part:
      epilogue = """
try:
  _wp_save = getattr(getattr(session, 'Parts', None), 'Work', None)
  if _wp_save is not None and not bool(getattr(_wp_save, 'IsDisposed', False)):
    _full_p = str(getattr(_wp_save, 'FullPath', '') or '')
    if _full_p:
      try:
        if hasattr(session, 'ApplicationSwitchImmediate'):
          session.ApplicationSwitchImmediate('UG_APP_MODELING')
      except Exception:
        pass
      try:
        _ro = ('_gemcad_is_readonly_or_tc' in globals() and _gemcad_is_readonly_or_tc(_full_p))
        if not _ro and not globals().get('_gemcad_skip_epilogue_save', False):
          if os.path.isfile(_full_p):
            os.chmod(_full_p, 0o666)
          _norm_save_p = '/' + _full_p.replace(chr(92), '/').lower() + '/'
          _is_sandbox_save = '/gemcad_sandboxes/' in _norm_save_p
          _save_opts = getattr(getattr(session, 'Parts', None), 'SaveOptions', None)
          _prev_cgm = None
          _changed_cgm = False
          if _is_sandbox_save and _save_opts is not None and hasattr(_save_opts, 'DrawingCgmData'):
            try:
              _prev_cgm = _save_opts.DrawingCgmData
              _save_opts.DrawingCgmData = False
              _changed_cgm = True
            except Exception:
              _changed_cgm = False
          try:
            _wp_save.Save(NXOpen.BasePart.SaveComponents.TrueValue, NXOpen.BasePart.CloseAfterSave.FalseValue)
          finally:
            if _changed_cgm:
              try:
                _save_opts.DrawingCgmData = _prev_cgm
              except Exception:
                pass
      except Exception:
        pass
      if isinstance(result, dict):
        result.setdefault("saved_part_path", _full_p)
except Exception:
  pass
"""
    capped_sync_wait_s = _cap_nx_sync_wait_s(sync_wait_s)
    attached_pid = int(getattr(self, "_attached_pid", 0) or 0)
    res = self._rpc(
        "POST",
        "/rpc",
        {
            "action": "run_journal",
            "journal_code": eff_code + "\n" + epilogue,
            "windows_part_path": eff_win_path,
            "part_bytes_b64": b64,
            "part_name": part_name,
            "headless": is_headless_call,
            "open_in_gui": should_open_in_gui,
            "launch_if_closed": should_open_in_gui,
            "prefer_live_ugraf": should_prefer_live,
            "require_live_ugraf": require_live_ugraf,
            "use_warm_headless": True,
            "undo_label": undo_label or "GemCAD: NXOpen Action",
            **({"preferred_pid": attached_pid} if attached_pid > 0 else {}),
            **({"timeout_s": norm_timeout} if norm_timeout is not None else {}),
            **(
                {"sync_wait_s": capped_sync_wait_s}
                if capped_sync_wait_s is not None
                else {}
            ),
        },
    )
    if isinstance(res, dict) and res.get("status") in (
        "in_progress",
        "session_busy",
    ):
      res["execution_mode_bias"] = (
          "headless_override"
          if headless
          else ("interactive_gui" if should_open_in_gui else "headless")
      )
      return res
    if isinstance(res, dict) and int(res.get("ugraf_pid") or 0) > 0:
      self._attached_pid = int(res["ugraf_pid"])
    res["execution_mode_bias"] = (
        "headless_override"
        if headless
        else ("interactive_gui" if should_open_in_gui else "headless")
    )
    inner = res.get("result") if isinstance(res.get("result"), dict) else {}
    if isinstance(res, dict):
      nested_err = _extract_nx_result_error(res, inner)
      res_ok = res.get("ok", True)
      if nested_err and (
          not (isinstance(res_ok, bool) and not res_ok) or not res.get("error")
      ):
        res["status"] = "error"
        res["ok"] = False
        res.setdefault("reason", "user_script_error")
        res["user_script_error"] = True
        res["error"] = nested_err
      if res.get("error"):
        res["error"] = enrich_nxopen_error_message(
            str(res["error"]),
            str(res.get("traceback") or inner.get("traceback") or ""),
            eff_code,
        )
      _hoist_nx_runtime_introspection(res, inner)
    saved_out = str(inner.get("saved_part_path") or "").strip()
    if saved_out:
      if is_headless_call:
        self._headless_sandbox_last_part = saved_out
      else:
        self._active_part_path = saved_out
    elif windows_part_path:
      if is_headless_call:
        self._headless_sandbox_last_part = windows_part_path
      else:
        self._active_part_path = windows_part_path
    return res

  def nx_execute_nxopen_python(
      self,
      python_code: str = "",
      journal_python_code: str = "",
      windows_part_path: str = "",
      linux_part_path: str = "",
      save_part: bool | None = None,
      open_in_gui: bool | None = None,
      headless: bool = False,
      prefer_live_ugraf: bool | None = None,
      undo_label: str = "",
      undo_last: bool = False,
      timeout_s: float | None = None,
      skip_preflight_lint: bool = False,
      job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes Python code against Siemens NX 2412 `NXOpen` (`session`, `work_dir`, `active_part_path`, `result`) with named `UndoMark`, live `ugraf.exe` in-process support, or `headless=True` batch solves.

    Args:
      python_code: Python script using `NXOpen` / `session` and writing output
        keys into `result` (may be empty when polling `job_id`).
      journal_python_code: Optional alias parameter for `python_code`.
      windows_part_path: Optional Windows `.prt` path to open as the work part.
      linux_part_path: Optional Linux `.prt` path to stage into the Windows NX
        sandbox.
      save_part: Whether to save the active `Work` part after executing.
        Defaults to `None` (auto: `False` in live `attach_live` GUI sessions so
        edits stay in memory with `Ctrl+Z` until saved; `True` in headless or
        `ugs_router.exe` staging mode).
      open_in_gui: Whether to open/route the `.prt` into the live `ugraf.exe`
        (`NX - Modeling`) window via `ugs_router.exe`. Defaults to `True` on
        local NX desktop hosts unless `headless=True` or `save_part=False`.
      headless: Set `True` to explicitly run headlessly (`run_journal.exe` only)
        without opening or focusing the interactive `ugraf.exe` GUI (ideal for
        batch parameter sweeps, read-only metrology queries, or background
        checks).
      prefer_live_ugraf: Execute directly inside a live desktop `ugraf.exe`
        Modeling window when open, exposing
        `NXOpen.UI.GetUI().SelectionManager`.
      undo_label: Visible undo label registered via `session.SetUndoMark`.
      undo_last: Undo the last visible mark (`UndoToLastVisibleMark()`).
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).
      skip_preflight_lint: Only set `True` if a confirmed false positive blocks
        a valid script (default `False`).
      job_id: Optional async job identifier returned by a prior `in_progress`
        handoff to poll status without re-executing `python_code`.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running journal off to non-error `in_progress` + `job_id` polling
        (caller values capped at `60s`; daemon default `45s` via
        `GEMCAD_NX_SYNC_WAIT_S`).
    """
    code = (python_code or "").strip() or (journal_python_code or "").strip()
    return self.nx_execute_nxopen_journal(
        journal_python_code=code,
        windows_part_path=windows_part_path,
        linux_part_path=linux_part_path,
        save_part=save_part,
        open_in_gui=open_in_gui,
        headless=headless,
        prefer_live_ugraf=prefer_live_ugraf,
        undo_label=undo_label,
        undo_last=undo_last,
        timeout_s=timeout_s,
        skip_preflight_lint=skip_preflight_lint,
        job_id=job_id,
        sync_wait_s=sync_wait_s,
    )

  def nx_set_and_verify_material(
      self,
      material_name: str = "AL6061_T6",
      density_kg_m3: float = 2700.0,
      youngs_modulus_mpa: float = 68900.0,
      poissons_ratio: float = 0.33,
  ) -> dict[str, Any]:
    """Assigns and verifies an isotropic engineering material and density on the active Siemens NX part.

    Args:
      material_name: Engineering material identifier (e.g. `'AL6061_T6'`,
        `'TI_6AL_4V'`, `'SS316L'`).
      density_kg_m3: Mass density in `kg/m^3`.
      youngs_modulus_mpa: Elastic modulus in `MPa`.
      poissons_ratio: Dimensionless Poisson's ratio.
    """
    self._material_name = material_name
    self._density_kg_m3 = float(density_kg_m3)
    self._youngs_modulus_mpa = float(youngs_modulus_mpa)
    self._poissons_ratio = float(poissons_ratio)
    ui_first = bool(getattr(self, "_ui_first_bias", True))
    active_part = str(
        getattr(self, "_active_part_path", "")
        or (
            "" if ui_first else getattr(self, "_headless_sandbox_last_part", "")
        )
        or ""
    )
    payload: dict[str, Any] = {
        "action": "set_material",
        "material_name": material_name,
        "density_kg_m3": float(density_kg_m3),
        "youngs_modulus_mpa": float(youngs_modulus_mpa),
        "poissons_ratio": float(poissons_ratio),
        "require_live_ugraf": bool(getattr(self, "_attach_live_mode", False)),
    }
    if active_part:
      payload["windows_part_path"] = active_part
    res = self._rpc("POST", "/rpc", payload)
    if isinstance(res, dict) and (
        res.get("status") == "error" or not res.get("ok", True)
    ):
      err_txt = str(res.get("error") or "")
      if (
          res.get("error_code") == "no_active_work_part"
          or "no active siemens nx work part" in err_txt.lower()
      ):
        res["error_code"] = "no_active_work_part"
        rem = res.get("remediation")
        rem_txt = (
            " ".join(str(x) for x in rem)
            if isinstance(rem, list)
            else str(rem or "")
        )
        if (
            "nx_attach_or_open_project" not in rem_txt
            and "nx_new_or_open_document" not in rem_txt
        ):
          res["remediation"] = [
              (
                  "Call nx_attach_or_open_project to attach/open an existing"
                  " Siemens NX .prt, or nx_new_or_open_document to create one,"
                  " then retry nx_set_and_verify_material."
              ),
          ]
    return res

  def nx_inspect_brep_and_mass(
      self,
      windows_part_path: str = "",
      density_kg_m3: float = 0.0,
      headless: bool = False,
  ) -> dict[str, Any]:
    """Extracts exact Siemens NX B-Rep solid/face/edge topology, bounding box, DFM, and mass properties via `NXOpen`.

    Args:
      windows_part_path: Optional Windows `.prt` path; defaults to the active
        session `.prt`.
      density_kg_m3: Material density in `kg/m^3` used to compute mass from
        exact B-Rep volume (`mm^3`).
      headless: Set `True` to route inspection straight to the warm headless NX
        worker without touching the live `ugraf.exe` GUI.
    """
    eff_density = (
        float(density_kg_m3)
        if density_kg_m3 and float(density_kg_m3) > 0
        else self._density_kg_m3
    )
    norm_req_p = str(windows_part_path or "").strip().replace("/", "\\").lower()
    norm_act_p = (
        str(getattr(self, "_active_part_path", "") or "")
        .strip()
        .replace("/", "\\")
        .lower()
    )
    prefer_live_for_inspect = bool(
        not headless
        and getattr(self, "_ui_first_bias", True)
        and (not norm_req_p or not norm_act_p or norm_req_p == norm_act_p)
    )
    target_part = (
        windows_part_path
        or getattr(self, "_active_part_path", "")
        or (
            ""
            if prefer_live_for_inspect
            else getattr(self, "_headless_sandbox_last_part", "")
        )
    )
    journal = f"""
import os
import NXOpen
import NXOpen.UF

p_path = {target_part!r} or active_part_path

if p_path and '_gemcad_open_or_activate_part' in globals():
  base_part = _gemcad_open_or_activate_part(
      session,
      p_path,
      create_if_missing=False,
      make_displayed=True,
      protect_user_session=globals().get('protect_user_session', True),
  )
elif p_path and (session.Parts.Work is None or getattr(session.Parts, 'Display', None) is None or os.path.normcase(getattr(session.Parts.Work, 'FullPath', '')) != os.path.normcase(p_path)):
  try:
    if os.path.isfile(p_path) and os.path.getsize(p_path) > 10000:
      os.chmod(p_path, 0o666)
      base_part, _ = session.Parts.OpenBaseDisplay(p_path)
  except Exception:
    base_part = session.Parts.Work
work_part = session.Parts.Work
if work_part is None:
  work_part = getattr(session.Parts, "Display", None)
if work_part is None:
  try:
    for _pt in session.Parts:
      if _pt is not None and not bool(getattr(_pt, "IsDisposed", False)):
        work_part = _pt
        break
  except Exception:
    pass
if work_part is not None and getattr(session.Parts, "Display", None) is None:
  try:
    session.Parts.SetActiveDisplay(
        work_part,
        NXOpen.DisplayPartOption.AllowAdditional,
        NXOpen.PartDisplayPartWorkPartOption.SameAsDisplay,
    )
  except Exception:
    try:
      session.Parts.SetDisplay(work_part, False, False)
    except Exception:
      pass
    try:
      session.Parts.SetWork(work_part)
    except Exception:
      pass
if work_part is None:
  result = {{
      "status": "error",
      "ok": False,
      "part_path": p_path,
      "error": (
          "No active or displayed Siemens NX part found for B-Rep inspection. "
          "Pass windows_part_path=r'C:\\\\NXWork\\\\<part>.prt' or call "
          "nx_new_or_open_document() / nx_attach_or_open_project() first."
      ),
  }}
else:
  uf_sess = NXOpen.UF.UFSession.GetUFSession()

  solid_bodies = []
  total_faces = 0
  total_edges = 0
  bbox_min = [1e18, 1e18, 1e18]
  bbox_max = [-1e18, -1e18, -1e18]

  for body in work_part.Bodies:
    if not body.IsSolidBody:
      continue
    faces = body.GetFaces()
    edges = body.GetEdges()
    total_faces += len(faces)
    total_edges += len(edges)
    bb = getattr(uf_sess, "ModlGeneral", uf_sess.Modl).AskBoundingBox(body.Tag)
    for axis in range(3):
      bbox_min[axis] = min(bbox_min[axis], float(bb[axis]))
      bbox_max[axis] = max(bbox_max[axis], float(bb[axis + 3]))
    solid_bodies.append(body)

  def _find_nx_unit(uc, *names):
    for _nm in names:
      try:
        _u = uc.FindObject(_nm)
        if _u is not None:
          return _u
      except Exception:
        pass
    return None

  u_len = _find_nx_unit(work_part.UnitCollection, "MilliMeter", "Millimeter")
  u_vol = _find_nx_unit(work_part.UnitCollection, "CubicMilliMeter", "CubicMillimeter")
  u_area = _find_nx_unit(work_part.UnitCollection, "SquareMilliMeter", "SquareMillimeter")
  u_mass = _find_nx_unit(work_part.UnitCollection, "Kilogram")
  ibodies = list(solid_bodies)
  vol_mm3 = 0.0
  area_mm2 = 0.0
  centroid_mm = [0.0, 0.0, 0.0]
  if ibodies:
    mp = None
    try:
      if u_area is not None and u_vol is not None and u_mass is not None and u_len is not None:
        mp = work_part.MeasureManager.NewMassProperties([u_area, u_vol, u_mass, u_len], 0.99, ibodies)
    except Exception:
      mp = None
    if mp is None:
      mp = work_part.MeasureManager.NewMassProperties([u_len, u_vol, u_area], 0.99, ibodies)
    vol_mm3 = float(mp.Volume)
    area_mm2 = float(mp.Area)
    centroid_mm = [float(mp.Centroid.X), float(mp.Centroid.Y), float(mp.Centroid.Z)]
    try:
      if hasattr(mp, "Dispose"):
        mp.Dispose()
    except Exception:
      pass

  density = float({float(eff_density)})
  mass_kg = vol_mm3 * 1e-9 * density
  resolved_part_path = str(
      getattr(work_part, "FullPath", "")
      or getattr(work_part, "Leaf", "")
      or p_path
      or ""
  )
  result = {{
      "part_path": resolved_part_path,
      "solid_body_count": len(solid_bodies),
      "face_count": total_faces,
      "edge_count": total_edges,
      "volume_mm3": vol_mm3,
      "surface_area_mm2": area_mm2,
      "density_kg_m3": density,
      "mass_kg": round(mass_kg, 6),
      "mass_g": round(mass_kg * 1000.0, 3),
      "centroid_mm": centroid_mm,
      "bounding_box_mm": [bbox_min, bbox_max] if solid_bodies else [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
      "dfm_checks": {{
          "watertight_manifold": len(solid_bodies) >= 1,
          "min_wall_thickness_mm": None,
          "wall_thickness_measured": False,
          "dfm_status": (
              "TOPOLOGY_ONLY_WALL_NOT_MEASURED"
              if solid_bodies
              else "NO_SOLID_BODIES"
          ),
          "note": (
              "NXOpen mass/topology inspection verified solid bodies; wall "
              "thickness was not measured here. Use native NX Wall Thickness "
              "Analysis or export .STEP and run gemcad_check_step(checks=['dfm'])."
          ),
      }},
  }}
"""
    res = self._rpc(
        "POST",
        "/rpc",
        {
            "action": "run_journal",
            "journal_code": journal,
            "windows_part_path": target_part,
            "headless": not prefer_live_for_inspect,
            "open_in_gui": False,
            "prefer_live_ugraf": prefer_live_for_inspect,
            "require_live_ugraf": bool(
                getattr(self, "_attach_live_mode", False)
                and prefer_live_for_inspect
                and not headless
            ),
            "use_warm_headless": True,
            "restore_ui_state": True,
        },
    )
    if isinstance(res, dict):
      if res.get("status") in ("session_busy", "in_progress"):
        return res
      inner = res.get("result") if isinstance(res.get("result"), dict) else {}
      if inner.get("status") == "error" and inner.get("error"):
        res["status"] = "error"
        res["ok"] = False
        res["error"] = str(inner["error"])
      if res.get("error"):
        res["error"] = enrich_nxopen_error_message(
            str(res["error"]),
            str(res.get("traceback") or ""),
            journal,
        )
    return res

  def nx_inspect_brep_and_dfm(
      self,
      windows_part_path: str = "",
      density_kg_m3: float = 0.0,
      headless: bool = False,
  ) -> dict[str, Any]:
    """Extracts exact Siemens NX B-Rep solid/face/edge topology, bounding box, mass properties, and DFM checks.

    Args:
      windows_part_path: Optional Windows `.prt` path; defaults to the active
        session `.prt`.
      density_kg_m3: Optional density override in `kg/m^3`.
      headless: Set `True` to route inspection straight to the warm headless NX
        worker without touching the live `ugraf.exe` GUI.
    """
    return self.nx_inspect_brep_and_mass(
        windows_part_path=windows_part_path,
        density_kg_m3=density_kg_m3,
        headless=headless,
    )

  def nx_extract_model_snapshot(
      self,
      *,
      windows_part_path: str = "",
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
      headless: bool = False,
  ) -> dict[str, Any]:
    """Single-pass NXOpen extractor for GemCAD's relational SQLite model DB.

    Extracts Tier-1 metadata (`components` with `load_state` without forcing
    Teamcenter partial loads, per-body bboxes/topology, `features` with parent
    IDs and direction/origin vectors, and `parameters`/expressions), plus Tier-2
    analytic B-Rep `faces` (`UF.Modl.AskFaceData`) when `detail_level='faces'`
    or `total_faces <= max_faces`.

    Args:
      windows_part_path: Optional NX `.prt` or `@DB/...` identifier.
      detail_level: Extraction tier (`auto`, `summary`, or `faces`).
      component_filter: Optional substring filter for component/body names.
      max_faces: Hard cap on analytic faces extracted in Tier-2.
      headless: Whether to run in headless NX mode instead of live GUI.

    Returns:
      Canonical model snapshot dictionary ready for `model_db.ModelDbStore`.
    """
    prefer_live = bool(not headless and getattr(self, "_ui_first_bias", True))
    target_part = (
        windows_part_path
        or getattr(self, "_active_part_path", "")
        or (
            ""
            if prefer_live
            else getattr(self, "_headless_sandbox_last_part", "")
        )
    )
    eff_detail = str(detail_level or "auto").strip().lower()
    if eff_detail not in ("auto", "summary", "faces"):
      eff_detail = "auto"
    eff_max_faces = max(1, min(10000, int(max_faces or 2000)))
    comp_flt = str(component_filter or "").strip().lower()
    journal = f"""
import os
import NXOpen
import NXOpen.UF

p_path = {target_part!r} or active_part_path
eff_detail = {eff_detail!r}
eff_max_faces = {eff_max_faces}
comp_flt = {comp_flt!r}

if p_path and '_gemcad_open_or_activate_part' in globals():
  try:
    _gemcad_open_or_activate_part(
        session,
        p_path,
        create_if_missing=False,
        make_displayed=True,
        protect_user_session=globals().get('protect_user_session', True),
    )
  except Exception:
    pass

wp = getattr(getattr(session, 'Parts', None), 'Work', None)
if wp is None or bool(getattr(wp, 'IsDisposed', False)):
  wp = getattr(getattr(session, 'Parts', None), 'Display', None)

if wp is None:
  result = {{
      "status": "error",
      "ok": False,
      "error": "No active Siemens NX work part available for model DB snapshot.",
  }}
else:
  uf_sess = NXOpen.UF.UFSession.GetUFSession()
  mg = getattr(uf_sess, "ModlGeneral", None)
  md = getattr(uf_sess, "Modl", None)
  bb_exact_fn = (
      getattr(mg, "AskBoundingBoxExact", None) if mg is not None else None
  )
  if not callable(bb_exact_fn) and md is not None:
    bb_exact_fn = getattr(md, "AskBoundingBoxExact", None)
  bb_fn = getattr(mg, "AskBoundingBox", None) if mg is not None else None
  if not callable(bb_fn) and md is not None:
    bb_fn = getattr(md, "AskBoundingBox", None)
  face_fn = getattr(md, "AskFaceData", None) if md is not None else None
  part_full = str(getattr(wp, "FullPath", "") or p_path or "")
  part_units = str(getattr(wp, "PartUnits", "") or "").lower()
  scale_mm = 25.4 if part_units.endswith("inches") else 1.0

  def _bbox_mm(tag_obj):
    raw_tag = getattr(tag_obj, "Tag", tag_obj)
    if callable(bb_exact_fn):
      try:
        ex_res = bb_exact_fn(raw_tag, 0)
        if isinstance(ex_res, (list, tuple)) and len(ex_res) >= 3:
          mc, dirs, dists = ex_res[0], ex_res[1], ex_res[2]
          if len(mc) >= 3 and len(dists) >= 3:
            if len(dirs) == 3 and all(isinstance(r, (list, tuple)) and len(r) >= 3 for r in dirs):
              axes = [[float(dirs[a][c]) for c in range(3)] for a in range(3)]
            elif len(dirs) >= 9:
              axes = [[float(dirs[a * 3 + c]) for c in range(3)] for a in range(3)]
            else:
              axes = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
            xs, ys, zs = [], [], []
            for b0 in (0.0, 1.0):
              for b1 in (0.0, 1.0):
                for b2 in (0.0, 1.0):
                  xs.append(float(mc[0]) + b0 * float(dists[0]) * axes[0][0] + b1 * float(dists[1]) * axes[1][0] + b2 * float(dists[2]) * axes[2][0])
                  ys.append(float(mc[1]) + b0 * float(dists[0]) * axes[0][1] + b1 * float(dists[1]) * axes[1][1] + b2 * float(dists[2]) * axes[2][1])
                  zs.append(float(mc[2]) + b0 * float(dists[0]) * axes[0][2] + b1 * float(dists[1]) * axes[1][2] + b2 * float(dists[2]) * axes[2][2])
            return [
                [round(min(xs) * scale_mm, 4), round(min(ys) * scale_mm, 4), round(min(zs) * scale_mm, 4)],
                [round(max(xs) * scale_mm, 4), round(max(ys) * scale_mm, 4), round(max(zs) * scale_mm, 4)],
            ]
      except Exception:
        pass
    if not callable(bb_fn):
      return None
    try:
      bb6 = bb_fn(raw_tag)
      if bb6 and len(bb6) >= 6:
        return [
            [round(float(bb6[i]) * scale_mm, 4) for i in range(3)],
            [round(float(bb6[i + 3]) * scale_mm, 4) for i in range(3)],
        ]
    except Exception:
      return None
    return None

  components_out = []
  try:
    ca = getattr(wp, "ComponentAssembly", None)
    root_c = getattr(ca, "RootComponent", None) if ca is not None else None
    if root_c is not None:
      stack = [(root_c, "")]
      while stack and len(components_out) < 500:
        cur_c, par_id = stack.pop(0)
        jid = str(getattr(cur_c, "JournalIdentifier", "") or "")
        cname = str(getattr(cur_c, "DisplayName", "") or getattr(cur_c, "Name", "") or jid)
        cid = jid or cname or f"nx_comp_{{len(components_out)}}"
        proto = None
        try:
          proto = getattr(cur_c, "Prototype", None)
        except Exception:
          proto = None
        load_state = "full" if proto is not None else "partial"
        c_path = ""
        if proto is not None:
          try:
            c_path = str(getattr(proto, "FullPath", "") or "")
          except Exception:
            c_path = ""
        sup = False
        try:
          sup = bool(getattr(cur_c, "IsSuppressed", False))
        except Exception:
          sup = False
        t44 = None
        try:
          pos, orient = cur_c.GetPosition()
          t44 = [
              [round(float(orient.Xx), 6), round(float(orient.Xy), 6), round(float(orient.Xz), 6), round(float(pos.X) * scale_mm, 4)],
              [round(float(orient.Yx), 6), round(float(orient.Yy), 6), round(float(orient.Yz), 6), round(float(pos.Y) * scale_mm, 4)],
              [round(float(orient.Zx), 6), round(float(orient.Zy), 6), round(float(orient.Zz), 6), round(float(pos.Z) * scale_mm, 4)],
              [0.0, 0.0, 0.0, 1.0],
          ]
        except Exception:
          t44 = None
        components_out.append({{
            "comp_id": cid,
            "parent_id": par_id,
            "name": cname,
            "native_id": jid,
            "part_path": c_path,
            "suppressed": sup,
            "load_state": load_state,
            "coord_frame": "world_asm",
            "transform_4x4": t44,
            "bounding_box_mm": _bbox_mm(cur_c),
        }})
        try:
          for ch in cur_c.GetChildren():
            stack.append((ch, cid))
        except Exception:
          pass
  except Exception:
    pass

  bodies_out = []
  total_faces = 0
  body_objs = []
  for idx_b, bd in enumerate(getattr(wp, "Bodies", [])):
    try:
      is_solid = bool(getattr(bd, "IsSolidBody", False))
      faces_b = list(bd.GetFaces()) if hasattr(bd, "GetFaces") else []
      edges_b = list(bd.GetEdges()) if hasattr(bd, "GetEdges") else []
      total_faces += len(faces_b)
      jid = str(getattr(bd, "JournalIdentifier", "") or "")
      bname = str(getattr(bd, "Name", "") or jid or f"Body_{{idx_b}}")
      bid = jid or f"nx_body_{{idx_b}}"
      bb_mm = _bbox_mm(bd)
      dims = None
      if bb_mm:
        dims = {{
            "dx": round(bb_mm[1][0] - bb_mm[0][0], 4),
            "dy": round(bb_mm[1][1] - bb_mm[0][1], 4),
            "dz": round(bb_mm[1][2] - bb_mm[0][2], 4),
        }}
      bodies_out.append({{
          "body_id": bid,
          "name": bname,
          "native_id": jid,
          "journal_identifier": jid,
          "is_solid": is_solid,
          "coord_frame": "part_local",
          "bounding_box_mm": bb_mm,
          "dimensions_mm": dims,
          "face_count": len(faces_b),
          "edge_count": len(edges_b),
      }})
      body_objs.append((bid, bname, faces_b))
    except Exception:
      pass

  features_out = []
  for idx_f, ft in enumerate(getattr(wp, "Features", [])):
    if len(features_out) >= 1000:
      break
    try:
      jid = str(getattr(ft, "JournalIdentifier", "") or "")
      fnm = str(getattr(ft, "Name", "") or jid or f"Feat_{{idx_f}}")
      ftype = str(getattr(ft, "FeatureType", "") or "")
      sup = bool(getattr(ft, "Suppressed", False))
      parents = []
      try:
        for pr in ft.GetParents():
          p_jid = str(getattr(pr, "JournalIdentifier", "") or getattr(pr, "Name", "") or "")
          if p_jid:
            parents.append(p_jid)
      except Exception:
        pass
      orig_mm = None
      try:
        loc = getattr(ft, "Location", None)
        if loc is not None and hasattr(loc, "X"):
          orig_mm = [
              round(float(loc.X) * scale_mm, 4),
              round(float(loc.Y) * scale_mm, 4),
              round(float(loc.Z) * scale_mm, 4),
          ]
      except Exception:
        orig_mm = None
      features_out.append({{
          "feat_id": jid or f"nx_feat_{{idx_f}}",
          "order_idx": idx_f,
          "name": fnm,
          "native_id": jid,
          "journal_identifier": jid,
          "feature_type": ftype,
          "suppressed": sup,
          "parent_ids": parents,
          "origin_mm": orig_mm,
      }})
    except Exception:
      pass

  params_out = []
  for ex in getattr(wp, "Expressions", []):
    if len(params_out) >= 2000:
      break
    try:
      enm = str(getattr(ex, "Name", "") or "")
      if not enm:
        continue
      rhs = str(getattr(ex, "RightHandSide", "") or "")
      val_num = None
      val_txt = ""
      try:
        val_num = float(getattr(ex, "Value"))
      except Exception:
        val_txt = rhs
      u_obj = getattr(ex, "Units", None)
      u_abbr = str(getattr(u_obj, "Abbreviation", "") or getattr(u_obj, "Name", "") or "") if u_obj is not None else ""
      params_out.append({{
          "name": enm,
          "formula_rhs": rhs,
          "value_num": val_num,
          "value_text": val_txt,
          "units": u_abbr,
          "native_units": u_abbr,
          "is_driven": bool(getattr(ex, "IsUserLocked", False)),
          "owner_type": "expression",
      }})
    except Exception:
      pass

  faces_out = []
  want_faces = (eff_detail == "faces") or (eff_detail == "auto" and total_faces <= eff_max_faces)
  surf_map = {{
      16: "cylinder",
      17: "cone",
      18: "sphere",
      19: "torus",
      22: "plane",
      43: "bspline",
  }}
  if want_faces and callable(face_fn):
    for bid, bname, f_list in body_objs:
      if comp_flt and comp_flt not in bname.lower() and comp_flt not in bid.lower():
        continue
      for idx_fc, fc in enumerate(f_list):
        if len(faces_out) >= eff_max_faces:
          break
        try:
          f_jid = str(getattr(fc, "JournalIdentifier", "") or f"{{bid}}_f{{idx_fc}}")
          ftype_id, pt, dvec, _box, rad, _r_data, _norm_dir = face_fn(fc.Tag)
          stype = surf_map.get(int(ftype_id), f"nx_type_{{ftype_id}}")
          r_mm = round(float(rad) * scale_mm, 4) if rad and float(rad) > 0 else None
          faces_out.append({{
              "face_id": f_jid,
              "body_id": bid,
              "native_id": f_jid,
              "surf_type": stype,
              "coord_frame": "part_local",
              "origin_mm": [round(float(pt[i]) * scale_mm, 4) for i in range(3)] if pt and len(pt) >= 3 else None,
              "axis": [round(float(dvec[i]), 6) for i in range(3)] if dvec and len(dvec) >= 3 else None,
              "radius_mm": r_mm,
              "diameter_mm": round(2.0 * r_mm, 4) if r_mm is not None else None,
              "bounding_box_mm": _bbox_mm(fc),
          }})
        except Exception:
          pass

  fp_str = ""
  if part_full and os.path.isfile(part_full):
    try:
      st = os.stat(part_full)
      fp_str = f"{{st.st_size}}:{{int(st.st_mtime_ns)}}"
    except OSError:
      fp_str = ""

  result = {{
      "part_path": part_full,
      "doc_path": part_full,
      "doc_type": "assembly" if len(components_out) > 1 else "part",
      "domain": "mcad",
      "units": "mm",
      "coord_frame": "part_local",
      "part_units": part_units,
      "source_fingerprint": fp_str,
      "detail_level": "faces" if faces_out else "summary",
      "components": components_out,
      "bodies": bodies_out,
      "features": features_out,
      "parameters": params_out,
      "faces": faces_out,
      "total_faces": total_faces,
      "faces_capped": total_faces > eff_max_faces,
  }}
"""
    res = self._rpc(
        "POST",
        "/rpc",
        {
            "action": "run_journal",
            "journal_code": journal,
            "windows_part_path": target_part,
            "headless": not prefer_live,
            "open_in_gui": False,
            "prefer_live_ugraf": prefer_live,
            "require_live_ugraf": bool(
                getattr(self, "_attach_live_mode", False)
                and prefer_live
                and not headless
            ),
            "use_warm_headless": True,
            "restore_ui_state": True,
        },
    )
    if isinstance(res, dict) and isinstance(res.get("result"), dict):
      inner = dict(res["result"])
      if inner.get("status") == "error":
        return inner
      return inner
    return res

  def nx_optimize_expressions(
      self,
      expression_updates_json: str = "{}",
      suppress_features_json: str = "[]",
      unsuppress_features_json: str = "[]",
      undo_label: str = "",
      open_in_gui: bool | None = None,
      headless: bool = False,
      save_part: bool = False,
  ) -> dict[str, Any]:
    """Updates Siemens NX expressions and regenerates the solid model.

    Uses `EditWithUnits` (with `Edit` fallback), creates a named `UndoMark`
    (`Ctrl+Z`), clears `UpdatePending`, executes `UpdateManager.DoUpdate`, and
    refreshes live `ugraf.exe` when open.

    Args:
      expression_updates_json: JSON object `{expression_name: value_or_formula}`
        (empty `{}` inspects current expressions and B-Rep bounding box).
      suppress_features_json: Optional JSON list of feature names or
        `JournalIdentifier`s to suppress (`wp.Features.SuppressFeatures`).
      unsuppress_features_json: Optional JSON list of feature names or
        `JournalIdentifier`s to unsuppress (`wp.Features.UnsuppressFeatures`).
      undo_label: Visible undo label registered via `session.SetUndoMark`.
      open_in_gui: Whether to sync updated expressions/features into the live
        `ugraf.exe` (`NX - Modeling`) window. Defaults to `True` when
        `_ui_first_bias` is enabled, unless `headless=True`.
      headless: Set `True` to run batch parameter sweeps headlessly without
        focusing or opening the interactive `ugraf.exe` GUI.
      save_part: Set `True` to also save the `.prt` after live GUI expression
        updates (headless updates always save when writable).

    Returns:
      Dictionary containing `status`, `ok`, and `result` with post-update
      `applied`, `failed_updates`, `bounding_box_mm`, `dimensions_mm`
      (`dx`, `dy`, `dz`), `bodies`, `mass_kg`, `mass_g`, `volume_mm3`,
      `surface_area_mm2`, `centroid_mm`, and `update_errors`.
    """
    try:
      updates = (
          json.loads(expression_updates_json or "{}")
          if isinstance(expression_updates_json, str)
          else dict(expression_updates_json or {})
      )
      sup_feats = (
          json.loads(suppress_features_json or "[]")
          if isinstance(suppress_features_json, str)
          else list(suppress_features_json or [])
      )
      unsup_feats = (
          json.loads(unsuppress_features_json or "[]")
          if isinstance(unsuppress_features_json, str)
          else list(unsuppress_features_json or [])
      )
    except (TypeError, ValueError) as exc:
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_optimize_expressions_invalid_args",
          "error": f"Invalid JSON argument for nx_optimize_expressions: {exc}",
      }
    if not isinstance(updates, dict):
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_optimize_expressions_invalid_args",
          "error": (
              "expression_updates_json must decode to a JSON object mapping"
              f" expression names to values; got {type(updates).__name__}."
          ),
      }
    should_open_in_gui = (
        False
        if headless
        else (
            bool(open_in_gui)
            if open_in_gui is not None
            else bool(getattr(self, "_ui_first_bias", True))
        )
    )
    is_headless_opt = bool(headless or not should_open_in_gui)
    if is_headless_opt:
      target_part = getattr(self, "_headless_sandbox_last_part", "") or getattr(
          self, "_active_part_path", ""
      )
    else:
      target_part = getattr(self, "_active_part_path", "") or getattr(
          self, "_headless_sandbox_last_part", ""
      )
    attached_pid = int(getattr(self, "_attached_pid", 0) or 0)
    return self._rpc(
        "POST",
        "/rpc",
        {
            "action": "optimize_expressions",
            "updates": updates,
            "suppress_features": sup_feats,
            "unsuppress_features": unsup_feats,
            "undo_label": (
                undo_label or "GemCAD: Optimize Expressions & Features"
            ),
            "open_in_gui": should_open_in_gui,
            "headless": bool(headless),
            "require_live_ugraf": bool(
                getattr(self, "_attach_live_mode", False)
                and should_open_in_gui
                and not headless
            ),
            "save_part": bool(save_part),
            "density_kg_m3": float(
                getattr(self, "_density_kg_m3", 2700.0) or 2700.0
            ),
            "windows_part_path": target_part,
            "launch_if_closed": False,
            **({"preferred_pid": attached_pid} if attached_pid > 0 else {}),
        },
    )

  def nx_control_viewport(
      self,
      standard_view: str = "ISOMETRIC",
      refit: bool = True,
      sync_live_ui: bool | None = None,
      capture_live_window: bool | None = None,
      background: str = "original",
      section_plane: str = "",
      section_offset_mm: float = 0.0,
  ) -> dict[str, Any]:
    """Orients the active Siemens NX model view (`ISOMETRIC`, `TRIMETRIC`, `FRONT`, `TOP`, `RIGHT`, `LEFT`, `BACK`, `BOTTOM`) and captures a native NX viewport PNG when `ugraf.exe` is open.

    Args:
      standard_view: Standard NX `View.Canned` orientation (`'ISOMETRIC'`,
        `'TRIMETRIC'`, `'FRONT'`, `'TOP'`, `'RIGHT'`, `'LEFT'`, `'BACK'`,
        `'BOTTOM'`).
      refit: Whether to fit the model bounding box to the viewport before
        capturing.
      sync_live_ui: Whether to also orient and `Fit()` the live `ugraf.exe`
        `WorkView` (defaults to `True` when `ui_first_bias` is active).
      capture_live_window: Whether to capture directly from live `ugraf.exe` via
        native NX `CreateImage` / `ImageExportBuilder` (with GDI `PrintWindow`
        fallback). Defaults to `None` (auto: `True` whenever a live `ugraf.exe`
        window is open; `False` when headless).
      background: Native NX image export background (`'original'` or `'white'`).
      section_plane: Optional temporary dynamic section plane (`'XY'`, `'XZ'`,
        `'YZ'`, `'X'`, `'Y'`, `'Z'`) cleaned up automatically after capture.
      section_offset_mm: Optional offset in `mm` along the section plane normal.
    """
    eff_sync = (
        bool(sync_live_ui)
        if sync_live_ui is not None
        else bool(getattr(self, "_ui_first_bias", True))
    )
    payload: dict[str, Any] = {
        "action": "render_viewport",
        "standard_view": standard_view,
        "refit": bool(refit),
        "sync_live_ui": eff_sync,
        "background": str(background or "original").strip().lower(),
    }
    if str(section_plane or "").strip():
      payload["section_plane"] = str(section_plane).strip().upper()
      payload["section_offset_mm"] = float(section_offset_mm or 0.0)
    if capture_live_window is not None:
      payload["capture_live_window"] = bool(capture_live_window)
    attached_pid = int(getattr(self, "_attached_pid", 0) or 0)
    if attached_pid > 0:
      payload["preferred_pid"] = attached_pid
    res = self._rpc("POST", "/rpc", payload)
    inner = res.get("result") if isinstance(res.get("result"), dict) else {}
    rendered_part_path = str(
        res.get("rendered_part_path")
        or inner.get("rendered_part_path")
        or getattr(self, "_active_part_path", "")
        or ""
    ).strip()
    rendered_part_leaf = str(
        res.get("rendered_part_leaf")
        or inner.get("rendered_part_leaf")
        or (
            pathlib.PureWindowsPath(rendered_part_path.replace("/", "\\")).name
            if rendered_part_path
            else ""
        )
    ).strip()
    if rendered_part_path:
      res.setdefault("rendered_part_path", rendered_part_path)
      if isinstance(inner, dict):
        inner.setdefault("rendered_part_path", rendered_part_path)
    if rendered_part_leaf:
      res.setdefault("rendered_part_leaf", rendered_part_leaf)
      if isinstance(inner, dict):
        inner.setdefault("rendered_part_leaf", rendered_part_leaf)
    b64 = str(inner.pop("viewport_png_b64", "") or "")
    if b64:
      out_p = os.path.join(
          self.scratch_dir,
          f"nx_view_{standard_view.lower()}_{int(time.time()*1000)}.png",
      )
      pathlib.Path(out_p).write_bytes(base64.b64decode(b64))
      inner["viewport_png"] = out_p
      res["viewport_png"] = out_p
    return res

  def nx_render_inspection_pack(
      self,
      views: str = "FRONT,TOP,RIGHT,ISOMETRIC",
      background: str = "original",
      capture_live_window: bool | None = None,
      section_plane: str = "",
      section_offset_mm: float = 0.0,
      hide_wcs: bool = False,
      auto_crop: bool = False,
  ) -> dict[str, Any]:
    """Captures multi-view engineering PNGs from Siemens NX in a single batched live pass when `ugraf.exe` is open.

    Args:
      views: Comma-separated NX `View.Canned` view names (default
        `'FRONT,TOP,RIGHT,ISOMETRIC'`; supports `ISOMETRIC`, `TRIMETRIC`,
        `FRONT`, `TOP`, `RIGHT`, `LEFT`, `BACK`, `BOTTOM`).
      background: Native NX image export background (`'original'` or `'white'`).
      capture_live_window: Whether to capture directly from live `ugraf.exe` via
        native NX `CreateImage` / `ImageExportBuilder` (with GDI `PrintWindow`
        fallback). Defaults to `None` (auto: `True` when `ugraf.exe` is open).
      section_plane: Optional temporary dynamic section plane (`'XY'`, `'XZ'`,
        `'YZ'`, `'X'`, `'Y'`, `'Z'`) cleaned up automatically after capture.
      section_offset_mm: Optional offset in `mm` along the section plane normal.
      hide_wcs: If `True`, temporarily hides `work_part.WCS.Visibility` during
        capture and restores its prior state afterward (default `False`).
      auto_crop: If `True`, trims uniform background margins with ~4% padding
        when Pillow is available (default `False`).
    """
    view_list = [
        v.strip().upper()
        for v in str(views or "FRONT,TOP,RIGHT,ISOMETRIC").split(",")
        if v.strip()
    ] or ["FRONT", "TOP", "RIGHT", "ISOMETRIC"]
    payload: dict[str, Any] = {
        "action": "render_inspection_pack",
        "views": view_list,
        "refit": True,
        "background": str(background or "original").strip().lower(),
    }
    if str(section_plane or "").strip():
      payload["section_plane"] = str(section_plane).strip().upper()
      payload["section_offset_mm"] = float(section_offset_mm or 0.0)
    if capture_live_window is not None:
      payload["capture_live_window"] = bool(capture_live_window)
    if hide_wcs:
      payload["hide_wcs"] = True
    if auto_crop:
      payload["auto_crop"] = True
    attached_pid = int(getattr(self, "_attached_pid", 0) or 0)
    if attached_pid > 0:
      payload["preferred_pid"] = attached_pid
    res = self._rpc("POST", "/rpc", payload, 120.0)
    if isinstance(res, dict) and isinstance(res.get("views"), dict):
      rendered: dict[str, Any] = {}
      ts_ms = int(time.time() * 1000)
      pack_part_path = str(
          res.get("rendered_part_path")
          or getattr(self, "_active_part_path", "")
          or ""
      ).strip()
      pack_part_leaf = str(
          res.get("rendered_part_leaf")
          or (
              pathlib.PureWindowsPath(pack_part_path.replace("/", "\\")).name
              if pack_part_path
              else ""
          )
      ).strip()
      for vname, vres in res["views"].items():
        if not isinstance(vres, dict):
          continue
        inner = (
            vres.get("result") if isinstance(vres.get("result"), dict) else {}
        )
        if not pack_part_path:
          pack_part_path = str(
              vres.get("rendered_part_path")
              or inner.get("rendered_part_path")
              or ""
          ).strip()
        if not pack_part_leaf and pack_part_path:
          pack_part_leaf = str(
              vres.get("rendered_part_leaf")
              or inner.get("rendered_part_leaf")
              or pathlib.PureWindowsPath(pack_part_path.replace("/", "\\")).name
          ).strip()
        b64 = str(inner.pop("viewport_png_b64", "") or "")
        if b64:
          out_p = os.path.join(
              self.scratch_dir,
              f"nx_view_{str(vname).lower()}_{ts_ms}.png",
          )
          pathlib.Path(out_p).write_bytes(base64.b64decode(b64))
          if auto_crop:
            inner["auto_cropped"] = _auto_crop_png_in_place(out_p)
          inner["viewport_png"] = out_p
          vres["viewport_png"] = out_p
        rendered[vname] = vres
      if res.get("status") == "session_busy":
        busy_out = dict(res)
        busy_out["batched_live_capture"] = bool(
            res.get("batched_live_capture", False)
        )
        busy_out["rendered_part_path"] = pack_part_path
        busy_out["rendered_part_leaf"] = pack_part_leaf
        busy_out["views"] = rendered
        return busy_out
      if res.get("status") == "error" or res.get("ok") is False:
        err_out: dict[str, Any] = {
            "status": "error",
            "ok": False,
            "batched_live_capture": bool(
                res.get("batched_live_capture", False)
            ),
            "rendered_part_path": pack_part_path,
            "rendered_part_leaf": pack_part_leaf,
            "views": rendered,
        }
        for k in (
            "error",
            "error_code",
            "failed_views",
            "remediation",
            "live_reason",
            "live_error",
            "live_ugraf_windows_found",
        ):
          if k in res:
            err_out[k] = res[k]
        return err_out
      return {
          "status": "ok",
          "batched_live_capture": bool(res.get("batched_live_capture", False)),
          "rendered_part_path": pack_part_path,
          "rendered_part_leaf": pack_part_leaf,
          "views": rendered,
      }
    # Backward-compatible fallback for older Windows daemons without render_inspection_pack
    rendered_fb: dict[str, Any] = {}
    failed_fb: list[str] = []
    fb_part_path = str(getattr(self, "_active_part_path", "") or "").strip()
    fb_part_leaf = (
        pathlib.PureWindowsPath(fb_part_path.replace("/", "\\")).name
        if fb_part_path
        else ""
    )
    for vname in view_list:
      vres_fb = self.nx_control_viewport(
          standard_view=vname,
          refit=True,
          capture_live_window=capture_live_window,
          background=background,
      )
      rendered_fb[vname] = vres_fb
      if (
          not isinstance(vres_fb, dict)
          or vres_fb.get("status") != "ok"
          or vres_fb.get("ok") is False
      ):
        failed_fb.append(vname)
      else:
        fb_inner = (
            vres_fb.get("result")
            if isinstance(vres_fb.get("result"), dict)
            else {}
        )
        if auto_crop:
          fb_png = str(
              vres_fb.get("viewport_png") or fb_inner.get("viewport_png") or ""
          )
          if fb_png and os.path.isfile(fb_png):
            fb_inner["auto_cropped"] = _auto_crop_png_in_place(fb_png)
        cand_p = str(
            vres_fb.get("rendered_part_path")
            or fb_inner.get("rendered_part_path")
            or ""
        ).strip()
        cand_l = str(
            vres_fb.get("rendered_part_leaf")
            or fb_inner.get("rendered_part_leaf")
            or ""
        ).strip()
        if cand_p:
          fb_part_path = cand_p
          fb_part_leaf = (
              cand_l or pathlib.PureWindowsPath(cand_p.replace("/", "\\")).name
          )
    if failed_fb and len(failed_fb) == len(view_list):
      for vname in failed_fb:
        v_obj = rendered_fb.get(vname)
        if isinstance(v_obj, dict) and v_obj.get("status") == "session_busy":
          busy_fb = dict(v_obj)
          busy_fb["failed_views"] = failed_fb
          busy_fb["rendered_part_path"] = fb_part_path
          busy_fb["rendered_part_leaf"] = fb_part_leaf
          busy_fb["views"] = rendered_fb
          return busy_fb
      first_err = ""
      for vname in failed_fb:
        v_obj = rendered_fb.get(vname)
        if isinstance(v_obj, dict) and v_obj.get("error"):
          first_err = str(v_obj["error"])
          break
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_viewport_capture_failed",
          "failed_views": failed_fb,
          "rendered_part_path": fb_part_path,
          "rendered_part_leaf": fb_part_leaf,
          "views": rendered_fb,
          "error": (
              first_err
              or f"All fallback viewport captures failed for views {failed_fb}."
          ),
      }
    fb_out: dict[str, Any] = {
        "status": "ok",
        "rendered_part_path": fb_part_path,
        "rendered_part_leaf": fb_part_leaf,
        "views": rendered_fb,
    }
    if failed_fb:
      fb_out["failed_views"] = failed_fb
    return fb_out

  def nx_drawing_and_bom(self, export_pdf: bool = True) -> dict[str, Any]:
    """Extracts structured engineering BOM metadata, expressions, and 2D drafting sheet summary from the active NX model.

    Args:
      export_pdf: Whether to flag 2D drafting PDF sheet generation in the
        drawing summary.
    """
    brep = self.nx_inspect_brep_and_dfm()
    if isinstance(brep, dict) and brep.get("status") in (
        "session_busy",
        "in_progress",
    ):
      return brep
    b_res = brep.get("result") if isinstance(brep.get("result"), dict) else {}
    expr_res = self.nx_optimize_expressions("{}")
    if isinstance(expr_res, dict) and expr_res.get("status") in (
        "session_busy",
        "in_progress",
    ):
      return expr_res
    e_inner = (
        expr_res.get("result")
        if isinstance(expr_res.get("result"), dict)
        else {}
    )
    eff_part_ref = (
        getattr(self, "_active_part_path", "")
        or getattr(self, "_headless_sandbox_last_part", "")
        or "nx_model.prt"
    )
    model_file = nx_part_display_name(eff_part_ref)
    part_number = (
        model_file.upper()
        if is_nx_teamcenter_part_id(model_file)
        else os.path.splitext(model_file)[0].upper()
    )
    return {
        "status": "ok",
        "result": {
            "model_file_name": model_file,
            "export_pdf_requested": bool(export_pdf),
            "material": self._material_name,
            "bom_rows": [{
                "item_no": 1,
                "part_number": part_number,
                "material": self._material_name,
                "quantity": 1,
                "mass_kg": b_res.get("mass_kg", 0.0),
                "volume_mm3": b_res.get("volume_mm3", 0.0),
            }],
            "expressions": e_inner.get("expressions", {}),
        },
    }

  def nx_save_and_extract_dossier(
      self,
      export_step: bool = True,
      export_stl: bool = True,
      headless: bool = False,
  ) -> dict[str, Any]:
    """Saves the active Siemens NX `.prt`, exports ISO-10303 `.STEP` (`AP214`) and `.STL`, and extracts a metrology dossier.

    Args:
      export_step: Whether to export an ISO-10303 `.stp` B-Rep file.
      export_stl: Whether to export a binary `.stl` triangle mesh.
      headless: Set `True` to route export and B-Rep metrology straight to the
        warm headless NX worker without touching the live `ugraf.exe` GUI.
    """
    active_p = str(getattr(self, "_active_part_path", "") or "")
    hl_p = str(getattr(self, "_headless_sandbox_last_part", "") or "")
    eff_part = active_p or hl_p
    eff_headless = bool(headless or (not active_p and bool(hl_p)))
    exp_res = self.nx_export_step_and_stl(
        windows_part_path=eff_part,
        local_export_dir=os.path.join(self.scratch_dir, "nx_dossier"),
        headless=eff_headless,
    )
    if isinstance(exp_res, dict) and exp_res.get("status") in (
        "session_busy",
        "in_progress",
    ):
      return exp_res
    exp_inner = (
        exp_res.get("result") if isinstance(exp_res.get("result"), dict) else {}
    )
    brep_res = self.nx_inspect_brep_and_dfm(
        windows_part_path=eff_part,
        headless=eff_headless,
    )
    if isinstance(brep_res, dict) and brep_res.get("status") in (
        "session_busy",
        "in_progress",
    ):
      return brep_res
    brep_inner = (
        brep_res.get("result")
        if isinstance(brep_res.get("result"), dict)
        else {}
    )
    dossier_result: dict[str, Any] = {
        "file_name": nx_part_display_name(eff_part or "nx_model.prt"),
        "part_path": eff_part,
        "export_step": bool(export_step),
        "export_stl": bool(export_stl),
        "local_step_path": exp_inner.get("local_step_path", ""),
        "remote_step_path": exp_inner.get("remote_step_path", ""),
        "native_step_exported": bool(exp_inner.get("native_step_exported")),
        "local_stl_path": exp_inner.get("local_stl_path", ""),
        "local_manifest_path": exp_inner.get("local_manifest_path", ""),
        "mass_kg": brep_inner.get("mass_kg", 0.0),
        "volume_mm3": brep_inner.get("volume_mm3", 0.0),
        "surface_area_mm2": brep_inner.get("surface_area_mm2", 0.0),
        "bounding_box_mm": brep_inner.get("bounding_box_mm", []),
    }
    step_err = str(
        exp_inner.get("step_export_error")
        or (exp_res.get("error") if exp_res.get("status") == "error" else "")
        or ""
    ).strip()
    if step_err:
      dossier_result["step_export_error"] = step_err
    step_succeeded = bool(
        exp_inner.get("native_step_exported")
        or dossier_result["local_step_path"]
        or dossier_result["remote_step_path"]
    )
    if export_step and (exp_res.get("status") == "error" or not step_succeeded):
      err_detail = (
          step_err
          or "Siemens NX STEP AP214 translator did not produce a valid STEP file."
      )
      return {
          "status": "error",
          "ok": False,
          "error_code": str(
              exp_res.get("error_code") or "nx_step_export_failed"
          ),
          "error": str(
              exp_res.get("error")
              or f"Siemens NX native STEP export failed: {err_detail}"
          ),
          "remediation": str(
              exp_res.get("remediation")
              or (
                  "Verify the work part contains valid solid or sheet bodies,"
                  " that NX's STEP214 translator (`STEP214UG`) is installed and"
                  " licensed, and that the export directory is writable. No"
                  " placeholder STEP file was written."
              )
          ),
          "result": dossier_result,
      }
    return {
        "status": "ok",
        "result": dossier_result,
    }

  def nx_run_nastran_fea(
      self,
      study_type: str = "static",
      total_force_n: float = 1500.0,
      mesh_size_mm: float = 6.0,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes Simcenter Nastran (`nastran.exe`) or Gmsh+CalculiX 3D FEA on the active Siemens NX STEP B-Rep in strict real-solver mode.

    Args:
      study_type: `'static'`, `'modal'`, `'buckling'`, or `'thermal'`.
      total_force_n: Applied structural load in Newtons (`N`).
      mesh_size_mm: Target 3D tetrahedral element size in `mm`.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        solver execution unbounded).

    Returns:
      Structured FEA solver status, peak stress/displacement metrics, and
      result artifact paths.
    """
    try:
      caps = self._rpc("GET", "/capabilities?probe_flexnet=0", timeout=15.0)
    except Exception:  # pylint: disable=broad-exception-caught
      caps = {}

    local_stp_path = ""
    handoff_err = ""
    eff_headless = bool(
        not getattr(self, "_active_part_path", "")
        and bool(getattr(self, "_headless_sandbox_last_part", ""))
    )
    try:
      dossier = self.nx_save_and_extract_dossier(
          export_step=True, export_stl=True, headless=eff_headless
      )
      if isinstance(dossier, dict) and dossier.get("status") in (
          "session_busy",
          "in_progress",
      ):
        return dossier
      inner_dos = dossier.get("result") if isinstance(dossier, dict) else None
      local_stp = str((inner_dos or {}).get("local_step_path") or "")
      local_stp_path = local_stp
      if local_stp and os.path.isfile(local_stp):
        here = pathlib.Path(__file__).resolve().parent
        os_tools_path = here / "opensource_cad_tools.py"
        if os_tools_path.is_file():
          import importlib.util as _ilu  # pylint: disable=g-import-not-at-top

          spec = _ilu.spec_from_file_location(
              "_gemcad_os_cad_nx_fea", os_tools_path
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
                  "mesh_size_mm": float(mesh_size_mm),
                  "total_force_n": float(total_force_n),
              }
              for attr_k, param_k in (
                  ("_density_kg_m3", "density_kg_m3"),
                  ("_youngs_modulus_mpa", "youngs_modulus_mpa"),
                  ("_poissons_ratio", "poissons_ratio"),
              ):
                val = getattr(self, attr_k, None)
                if val is not None and param_k in sig_params:
                  fea_kwargs[param_k] = float(val)
              norm_fea_timeout = _normalize_optional_timeout(timeout_s)
              if norm_fea_timeout is not None and "timeout_s" in sig_params:
                fea_kwargs["timeout_s"] = norm_fea_timeout
              if "sync_wait_s" in sig_params:
                fea_kwargs["sync_wait_s"] = 0.0
              fea_res = os_sess.calculix_gmsh_run_fea(**fea_kwargs)
            finally:
              close_fn = getattr(os_sess, "close", None)
              if callable(close_fn):
                close_fn()
            if isinstance(fea_res, dict) and fea_res.get("status") == "ok":
              nx_fea_out: dict[str, Any] = {
                  "status": "ok",
                  "solver": "calculix_ccx_gmsh_nx_step_handoff",
                  "real_solve": True,
                  "study_type": study_type,
                  "step_file_path": local_stp,
                  "mesh_summary": fea_res.get("mesh_summary", {}),
                  "results": fea_res.get("results", {}),
                  "cae_contour_png": fea_res.get("cae_contour_png", ""),
                  "viewport_png": fea_res.get("viewport_png", ""),
              }
              if isinstance(fea_res.get("fea_trust"), dict):
                nx_fea_out["fea_trust"] = fea_res["fea_trust"]
              return nx_fea_out
            if isinstance(fea_res, dict) and fea_res.get("error"):
              handoff_err = str(fea_res["error"])
      else:
        dos_step_err = str(
            (inner_dos or {}).get("step_export_error") or ""
        ).strip()
        if dos_step_err:
          handoff_err = (
              f"STEP export from active NX part failed: {dos_step_err}"
          )
        else:
          handoff_err = (
              "STEP export from active NX part did not produce a local .stp"
              " file."
          )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      handoff_err = str(exc)

    nastran_exe_path = str((caps or {}).get("nastran_exe") or "").strip()
    raw_bins = (caps or {}).get("binaries")
    binaries_map = raw_bins if isinstance(raw_bins, Mapping) else {}
    nastran_default_rel = r"NXNASTRAN\bin\nastran.exe"
    nastran_installed = bool(
        nastran_exe_path or binaries_map.get(nastran_default_rel)
    )
    if nastran_installed:
      nastran_display_path = nastran_exe_path or nastran_default_rel
      err_msg = (
          f"Simcenter Nastran binary detected at {nastran_display_path}, but"
          " automatic STEP/CalculiX 3D FEA handoff did not complete. Fallback:"
          " export .STEP via nx_export_release_package() and run"
          " calculix_gmsh_run_fea(step_file_path=...,"
          f" study_type={study_type!r}) for real 3D Gmsh+CalculiX FEA."
          + (f" (Auto-handoff skipped: {handoff_err})" if handoff_err else "")
      )
    else:
      err_msg = (
          "Simcenter Nastran solver (nastran.exe) is not installed on this"
          " client yet. Fallback: export .STEP via"
          " nx_export_release_package() and run"
          " calculix_gmsh_run_fea(step_file_path=..., study_type="
          f"{study_type!r}) for real 3D Gmsh+CalculiX FEA."
          + (f" (Auto-handoff skipped: {handoff_err})" if handoff_err else "")
      )
    return {
        "status": "capability_unavailable",
        "study_type": study_type,
        "fallback_tool": "calculix_gmsh_run_fea",
        "step_file_path": local_stp_path,
        "calculix_handoff_error": handoff_err,
        "hint": (
            "Export the NX model to .STEP via nx_export_release_package() or"
            " nx_save_and_extract_dossier(export_step=True), then run"
            " calculix_gmsh_run_fea(step_file_path=..., study_type=...) on"
            " Linux (Gmsh + CalculiX ccx) as a zero-license real 3D FEA"
            " fallback."
        ),
        "error": err_msg,
        "capabilities": caps,
    }

  def _poll_nx_job_status(
      self,
      job_id: str,
      *,
      sync_wait_s: float | None = None,
      default_poll_wait_s: float = 0.0,
  ) -> dict[str, Any]:
    """Polls `/job_status` for an in-flight async NX worker job."""
    poll_wait_s = _resolve_nx_poll_wait_s(
        sync_wait_s, default_wait_s=default_poll_wait_s
    )
    poll_path = f"/job_status?job_id={urllib.parse.quote(job_id, safe='')}"
    if poll_wait_s > 0.0:
      poll_path += f"&wait_s={poll_wait_s:.2f}"
    res: dict[str, Any] = self._rpc(
        "GET", poll_path, timeout=max(10.0, poll_wait_s + 10.0)
    )
    if (
        isinstance(res, dict)
        and "status" not in res
        and "unknown path" in str(res.get("error") or "").lower()
    ):
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_job_status_unsupported",
          "job_id": job_id,
          "error": (
              "The connected Siemens NX worker daemon does not expose"
              " `/job_status` yet."
          ),
          "remediation": (
              "Run `gemcad_setup(adapter='nx', force_deploy_pool=True)` or"
              " wait for the active worker to auto-upgrade."
          ),
      }
    return res

  def _finalize_nx_export_step_and_stl_result(
      self,
      res: dict[str, Any],
      *,
      local_export_dir: str = "",
  ) -> dict[str, Any]:
    """Validates an NX export journal result and writes local `.prt`/`.stp`/`.stl` files."""
    if not isinstance(res, dict):
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_step_export_failed",
          "error": "Siemens NX export returned an invalid non-dict payload.",
          "result": {},
      }
    if res.get("status") in ("error", "session_busy", "in_progress") or (
        isinstance(res.get("ok"), bool) and not res.get("ok")
    ):
      return res
    inner = res.get("result") if isinstance(res.get("result"), dict) else {}
    if inner.get("status") == "error" and inner.get("error"):
      return {
          **res,
          "status": "error",
          "ok": False,
          "error_code": str(inner.get("error_code") or "no_active_work_part"),
          "error": str(inner["error"]),
      }
    out_dir = (local_export_dir or "").strip() or os.path.join(
        self.scratch_dir, "nx_release_export"
    )
    os.makedirs(out_dir, exist_ok=True)
    raw_part_path = str(inner.get("part_path") or "nx_model.prt").strip()
    export_stem = str(inner.get("export_stem") or "").strip()
    if export_stem:
      stem = (
          re.sub(r"[^A-Za-z0-9_.-]+", "_", export_stem).strip("_") or "nx_model"
      )
    elif raw_part_path.startswith(("@DB", "%UGMGR")) or (
        "/" in raw_part_path
        and "\\" not in raw_part_path
        and ":" not in raw_part_path
        and not raw_part_path.startswith("/")
        and not raw_part_path.lower().endswith(".prt")
    ):
      stem = (
          re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_part_path.strip("/")).strip("_")
          or "nx_model"
      )
    else:
      stem = (
          pathlib.PureWindowsPath(raw_part_path.replace("/", "\\")).stem
          or "nx_model"
      )

    prt_b64 = str(inner.pop("prt_bytes_b64", "") or "")
    if prt_b64:
      local_prt = os.path.join(out_dir, f"{stem}.prt")
      raw_prt = base64.b64decode(prt_b64)
      pathlib.Path(local_prt).write_bytes(raw_prt)
      prt_ok, prt_detail = verify_native_nx_prt_bytes(raw_prt)
      inner["local_prt_path"] = local_prt
      inner["nx_prt_verified"] = prt_ok
      inner["nx_prt_detail"] = prt_detail

    stp_b64 = str(inner.pop("step_bytes_b64", "") or "")
    stl_b64 = str(inner.pop("stl_bytes_b64", "") or "")
    if stl_b64:
      local_stl = os.path.join(out_dir, f"{stem}.stl")
      pathlib.Path(local_stl).write_bytes(base64.b64decode(stl_b64))
      inner["local_stl_path"] = local_stl

    native_step_exported = bool(inner.get("native_step_exported"))
    remote_step_path = str(inner.get("remote_step_path") or "").strip()
    if not native_step_exported or (not stp_b64 and not remote_step_path):
      step_err = (
          str(inner.get("step_export_error") or "").strip()
          or "Siemens NX STEP AP214 translator did not produce a valid STEP file."
      )
      return {
          "status": "error",
          "ok": False,
          "error_code": "nx_step_export_failed",
          "error": f"Siemens NX native STEP export failed: {step_err}",
          "remediation": (
              "Verify the work part contains valid solid or sheet bodies, that"
              " NX's STEP214 translator (`STEP214UG`) is installed and"
              " licensed, and that the export directory is writable. No"
              " placeholder STEP file was written."
          ),
          "result": inner,
      }

    if stp_b64:
      local_stp = os.path.join(out_dir, f"{stem}.stp")
      pathlib.Path(local_stp).write_bytes(base64.b64decode(stp_b64))
      inner["local_step_path"] = local_stp

    manifest_payload = {
        "status": "ok",
        "tool": "siemens_nx_2412",
        "plm_targets": {
            "teamcenter": "docs.local",
            "agile_plm": "docs.local",
        },
        **inner,
    }
    manifest_path = os.path.join(out_dir, "release_manifest.json")
    pathlib.Path(manifest_path).write_text(
        json.dumps(manifest_payload, indent=2),
        encoding="utf-8",
    )
    inner["local_manifest_path"] = manifest_path
    return res

  def nx_export_step_and_stl(
      self,
      windows_part_path: str = "",
      local_export_dir: str = "",
      chordal_tol_mm: float = 0.05,
      headless: bool = False,
      job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Exports ISO-10303 `.STEP` (`AP214`), `.STL` mesh, and native `.prt` from an NX model via `NXOpen.StepCreator` & `STLCreator`.

    Args:
      windows_part_path: Optional Windows `.prt` path; defaults to active
        session `.prt`.
      local_export_dir: Optional Linux directory to receive exported `.prt`,
        `.stp`, `.stl`, and `release_manifest.json`.
      chordal_tol_mm: STL chordal tessellation tolerance in `mm` (default
        `0.05`).
      headless: Set `True` to run `.STEP`/`.STL` export inside the warm headless
        NX worker without touching the live `ugraf.exe` GUI.
      job_id: Optional async job identifier returned by a prior `in_progress`
        export handoff. Performs a lock-free `/job_status` poll and writes the
        exported local files once NX finishes.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running export off to non-error `in_progress` + `job_id` polling
        (launch values capped at `60s`, daemon default `45s`; poll values capped
        at `15s`, default `10s`).
    """
    active_export_jobs = getattr(self, "_active_nx_export_jobs", None)
    if not isinstance(active_export_jobs, dict):
      active_export_jobs = {}
      self._active_nx_export_jobs = active_export_jobs
    clean_job_id = str(job_id or "").strip()
    if clean_job_id:
      job_ctx = active_export_jobs.get(clean_job_id) or {}
      res = self._poll_nx_job_status(
          clean_job_id,
          sync_wait_s=sync_wait_s,
          default_poll_wait_s=DEFAULT_NX_EXPORT_POLL_WAIT_S,
      )
      if isinstance(res, dict) and res.get("status") in (
          "in_progress",
          "session_busy",
      ):
        busy_jid = str(
            res.get("active_job_id") or res.get("job_id") or ""
        ).strip()
        if (
            res.get("status") == "in_progress"
            or (bool(busy_jid) and busy_jid in active_export_jobs)
            or not busy_jid
            or busy_jid == clean_job_id
        ):
          return _rewrite_nx_in_progress_remediation(
              res,
              tool_name="nx_export_release_package",
              job_id=clean_job_id,
          )
        return res
      if isinstance(res, dict) and int(res.get("ugraf_pid") or 0) > 0:
        self._attached_pid = int(res["ugraf_pid"])
      is_transient = isinstance(res, dict) and (
          bool(res.get("retryable"))
          or bool(res.get("timed_out"))
          or str(res.get("error_code") or "")
          in _TRANSIENT_NX_JOB_POLL_ERROR_CODES
      )
      if not is_transient:
        active_export_jobs.pop(clean_job_id, None)
      eff_export_dir = (local_export_dir or "").strip() or str(
          job_ctx.get("local_export_dir") or ""
      )
      finalized = self._finalize_nx_export_step_and_stl_result(
          res, local_export_dir=eff_export_dir
      )
      if isinstance(finalized, dict) and finalized.get("status") == "error":
        return _rewrite_nx_in_progress_remediation(
            finalized,
            tool_name="nx_export_release_package",
            job_id=clean_job_id,
        )
      return finalized
    active_p = str(getattr(self, "_active_part_path", "") or "")
    hl_p = str(getattr(self, "_headless_sandbox_last_part", "") or "")
    ui_first = bool(getattr(self, "_ui_first_bias", True))
    eff_headless = bool(
        headless or (not active_p and bool(hl_p) and not ui_first)
    )
    target_part = windows_part_path or (
        (hl_p or active_p)
        if eff_headless
        else (active_p if ui_first else (active_p or hl_p))
    )
    norm_req_p = str(windows_part_path or "").strip().replace("/", "\\").lower()
    norm_act_p = active_p.strip().replace("/", "\\").lower()
    prefer_live_for_export = bool(
        not eff_headless
        and getattr(self, "_ui_first_bias", True)
        and (not norm_req_p or not norm_act_p or norm_req_p == norm_act_p)
    )
    eff_chordal = float(chordal_tol_mm) if chordal_tol_mm is not None else 0.05
    journal = f"""
import base64, json, os, pathlib, re, subprocess
import NXOpen

p_path = {target_part!r} or active_part_path

def _inline_is_readonly_or_tc(_ps):
  _s = str(_ps or "").strip()
  if not _s:
    return False
  _bs = chr(92)
  _low = _s.replace("/", _bs).lower()
  if _s.upper().startswith(("@DB", "%UGMGR")) or (_bs + "fcccache" + _bs) in _low or (_bs + "tc_cache" + _bs) in _low:
    return True
  if "/" in _s and _bs not in _s and ":" not in _s and not _s.startswith("/") and not _s.lower().endswith(".prt") and not os.path.exists(_s):
    return True
  if os.path.exists(_s) and not os.access(_s, os.W_OK):
    return True
  return False

_ro_check_fn = globals().get("_gemcad_is_readonly_or_tc")
_is_ro_target = bool(_ro_check_fn(p_path) if callable(_ro_check_fn) else _inline_is_readonly_or_tc(p_path))

if p_path and '_gemcad_open_or_activate_part' in globals():
  base_part = _gemcad_open_or_activate_part(
      session,
      p_path,
      create_if_missing=False,
      make_displayed=True,
      protect_user_session=globals().get('protect_user_session', True),
  )
elif p_path and (session.Parts.Work is None or getattr(session.Parts, 'Display', None) is None or os.path.normcase(getattr(session.Parts.Work, 'FullPath', '')) != os.path.normcase(p_path)):
  if os.path.isfile(p_path) and os.path.getsize(p_path) > 10000:
    if not _is_ro_target:
      try:
        os.chmod(p_path, 0o666)
      except OSError:
        pass
    base_part, _ = session.Parts.OpenBaseDisplay(p_path)
work_part = session.Parts.Work or getattr(session.Parts, "Display", None)
if work_part is None:
  result = {{
      "status": "error",
      "ok": False,
      "part_path": p_path,
      "error_code": "no_active_work_part",
      "error": (
          "No active or displayed Siemens NX part found for export. "
          "Pass windows_part_path=r'C:\\\\NXWork\\\\<part>.prt' or call "
          "nx_new_or_open_document() / nx_attach_or_open_project() first."
      ),
  }}
else:
  p_path = str(getattr(work_part, "FullPath", "") or getattr(work_part, "Leaf", "") or p_path or "")
  is_ro_part = bool(_ro_check_fn(p_path) if callable(_ro_check_fn) else _inline_is_readonly_or_tc(p_path))
  _save_failed = False
  if not is_ro_part:
    try:
      s_bodies = [b for b in work_part.Bodies if b.IsSolidBody]
      if s_bodies and hasattr(work_part, "GetAllReferenceSets"):
        r_sets = [rs for rs in work_part.GetAllReferenceSets() if rs.Name == "MODEL"]
        rs_mod = r_sets[0] if r_sets else work_part.CreateReferenceSet()
        if not r_sets:
          rs_mod.SetName("MODEL")
        rs_mod.AddObjectsToReferenceSet(s_bodies)
    except Exception:
      pass
    try:
      _norm_exp_p = "/" + str(getattr(work_part, "FullPath", "") or p_path or "").replace(chr(92), "/").lower() + "/"
      _is_exp_sandbox = "/gemcad_sandboxes/" in _norm_exp_p
      _exp_save_opts = getattr(getattr(session, "Parts", None), "SaveOptions", None)
      _prev_exp_cgm = None
      _changed_exp_cgm = False
      if _is_exp_sandbox and _exp_save_opts is not None and hasattr(_exp_save_opts, "DrawingCgmData"):
        try:
          _prev_exp_cgm = _exp_save_opts.DrawingCgmData
          _exp_save_opts.DrawingCgmData = False
          _changed_exp_cgm = True
        except Exception:
          _changed_exp_cgm = False
      try:
        _save_status = work_part.Save(NXOpen.BasePart.SaveComponents.TrueValue, NXOpen.BasePart.CloseAfterSave.FalseValue)
        if _save_status is not None:
          _unsaved = getattr(_save_status, "NumberUnsavedParts", 0)
          if isinstance(_unsaved, int) and not isinstance(_unsaved, bool) and _unsaved > 0:
            _save_failed = True
          if hasattr(_save_status, "Dispose"):
            try:
              _save_status.Dispose()
            except Exception:
              pass
      finally:
        if _changed_exp_cgm:
          try:
            _exp_save_opts.DrawingCgmData = _prev_exp_cgm
          except Exception:
            pass
    except Exception:
      _save_failed = True
  _part_is_modified = False
  try:
    _uf_mod = getattr(NXOpen, "UF", None)
    if _uf_mod is None:
      try:
        import NXOpen.UF as _uf_mod  # type: ignore[import-not-found]
      except Exception:
        _uf_mod = None
    _uf_cls = getattr(_uf_mod, "UFSession", None)
    if _uf_cls is not None and hasattr(_uf_cls, "GetUFSession"):
      _uf_part = getattr(_uf_cls.GetUFSession(), "Part", None)
      _is_mod_fn = getattr(_uf_part, "IsModified", None)
      _part_tag = getattr(work_part, "Tag", None)
      if callable(_is_mod_fn) and _part_tag is not None:
        _part_is_modified = bool(_is_mod_fn(_part_tag))
  except Exception:
    _part_is_modified = False
  _has_unsaved_edits = bool(_save_failed or (is_ro_part and _part_is_modified))
  if is_ro_part and not p_path.lower().endswith(".prt"):
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", p_path.strip("/")).strip("_") or "nx_export"
  else:
    stem = pathlib.Path(p_path).stem if p_path else "nx_export"
  export_dir = os.path.join(work_dir, "nx_exports")
  os.makedirs(export_dir, exist_ok=True)
  stp_out = os.path.join(export_dir, f"{{stem}}.stp")
  stl_out = os.path.join(export_dir, f"{{stem}}.stl")

  native_step_ok = False
  step_export_error = ""
  step_export_mode = ""
  stl_export_error = ""
  ugii_dir = os.environ.get("UGII_BASE_DIR", r"C:\\Program Files\\Siemens\\NX2412")
  step_def_p = os.path.join(ugii_dir, "STEP214UG", "ugstep214.def")

  def _validate_step_output(_mode_name=""):
    if not os.path.isfile(stp_out):
      return False, ""
    raw_stp = pathlib.Path(stp_out).read_bytes()
    has_iso = b"ISO-10303-21" in raw_stp[:512]
    has_geom = any(
        tok in raw_stp
        for tok in (
            b"MANIFOLD_SOLID_BREP",
            b"CLOSED_SHELL",
            b"OPEN_SHELL",
            b"SHELL_BASED_SURFACE_MODEL",
            b"ADVANCED_FACE",
        )
    )
    if has_iso and has_geom:
      return True, ""
    try:
      os.remove(stp_out)
    except OSError:
      pass
    _mode_suffix = f", mode={{_mode_name}}" if _mode_name else ""
    return (
        False,
        "NX STEP export wrote a STEP file without valid B-Rep/surface geometry "
        f"({{len(raw_stp)}} bytes{{_mode_suffix}}).",
    )

  _has_disk_file = bool(p_path and os.path.isfile(p_path))
  try:
    if hasattr(session, "DexManager") and hasattr(session.DexManager, "CreateStepCreator"):
      _export_from_opts = getattr(NXOpen.StepCreator, "ExportFromOption", None)
      _disp_opt = getattr(_export_from_opts, "DisplayPart", None)
      _exist_opt = getattr(_export_from_opts, "ExistingPart", None)
      def _work_part_is_displayed():
        _dp = getattr(session.Parts, "Display", None)
        if _dp is None:
          return False
        if _dp == work_part:
          return True
        if p_path:
          return (
              os.path.normcase(str(getattr(_dp, "FullPath", "") or ""))
              == os.path.normcase(p_path)
          )
        return False
      _is_displayed = _work_part_is_displayed()
      _prefer_display_part = bool(
          _disp_opt is not None
          and (
              is_ro_part
              or not _has_disk_file
              or _has_unsaved_edits
              or _exist_opt is None
          )
      )
      if _prefer_display_part and not _is_displayed:
        if hasattr(session.Parts, "SetActiveDisplay"):
          try:
            session.Parts.SetActiveDisplay(
                work_part,
                NXOpen.DisplayPartOption.AllowAdditional,
                NXOpen.PartDisplayPartWorkPartOption.SameAsDisplay,
            )
          except Exception:
            pass
          _is_displayed = _work_part_is_displayed()
        if not _is_displayed and hasattr(session.Parts, "SetDisplay"):
          try:
            session.Parts.SetDisplay(work_part, False, False)
          except Exception:
            pass
          _is_displayed = _work_part_is_displayed()
      _can_commit_step = True
      if _prefer_display_part and _is_displayed:
        step_export_mode = "display_part"
      elif (
          _exist_opt is not None
          and not _has_unsaved_edits
          and (_has_disk_file or not _prefer_display_part)
      ):
        step_export_mode = "existing_part"
      else:
        _can_commit_step = False
        step_export_mode = "display_part_unavailable"
        if _save_failed:
          step_export_error = (
              "work_part.Save() failed and target NX work part could not be"
              " activated as the displayed part for STEP export."
          )
        elif _has_unsaved_edits:
          step_export_error = (
              "Target read-only NX work part has unsaved in-memory edits and"
              " could not be activated as the displayed part for STEP export."
          )
        else:
          step_export_error = (
              "Could not activate target NX work part as the displayed part for"
              " STEP export."
          )
      if _can_commit_step:
        def _commit_step_once(_mode_name, _as_display):
          if os.path.isfile(stp_out):
            try:
              os.remove(stp_out)
            except OSError:
              pass
          _sc = session.DexManager.CreateStepCreator()
          try:
            if os.path.isfile(step_def_p):
              _sc.SettingsFile = step_def_p
            _sc.ExportAs = NXOpen.StepCreator.ExportAsOption.Ap214
            if _as_display:
              _sc.ExportFrom = _disp_opt
            else:
              _sc.ExportFrom = _exist_opt
              _sc.InputFile = p_path
            _sc.OutputFile = stp_out
            _sc.ObjectTypes.Solids = True
            if hasattr(_sc.ObjectTypes, "Surfaces"):
              _sc.ObjectTypes.Surfaces = True
            if hasattr(_sc, "LayerMask"):
              _sc.LayerMask = "1-256"
            _sc.FileSaveFlag = False
            _sc.ProcessHoldFlag = True
            _sc.Commit()
          except Exception as _commit_exc:
            if os.path.isfile(stp_out):
              try:
                os.remove(stp_out)
              except OSError:
                pass
            return (
                False,
                f"{{type(_commit_exc).__name__}}: {{_commit_exc}} (mode={{_mode_name}})",
            )
          finally:
            try:
              _sc.Destroy()
            except Exception:
              pass
          _valid, _val_err = _validate_step_output(_mode_name)
          if _valid:
            return True, ""
          if _val_err:
            return False, _val_err
          return (
              False,
              "NX StepCreator.Commit() did not produce an output STEP file"
              f" (mode={{_mode_name}}).",
          )

        _primary_mode = step_export_mode
        native_step_ok, step_export_error = _commit_step_once(
            _primary_mode, _primary_mode == "display_part"
        )
        if not native_step_ok:
          _fallback_mode = ""
          _fallback_as_display = False
          if (
              _primary_mode == "display_part"
              and _exist_opt is not None
              and _has_disk_file
              and not _has_unsaved_edits
          ):
            _fallback_mode = "existing_part_fallback"
            _fallback_as_display = False
          elif (
              _primary_mode == "existing_part"
              and _disp_opt is not None
              and _is_displayed
          ):
            _fallback_mode = "display_part_fallback"
            _fallback_as_display = True
          elif _primary_mode == "display_part" and _has_disk_file and _has_unsaved_edits:
            if _save_failed:
              step_export_error = (
                  f"{{step_export_error}} Skipped on-disk ExistingPart fallback"
                  " because work_part.Save() failed."
              )
            else:
              step_export_error = (
                  f"{{step_export_error}} Skipped on-disk ExistingPart fallback"
                  " because the read-only part has unsaved in-memory edits."
              )
          if _fallback_mode:
            step_export_mode = _fallback_mode
            _primary_err = step_export_error
            native_step_ok, _fb_err = _commit_step_once(
                _fallback_mode, _fallback_as_display
            )
            if native_step_ok:
              step_export_error = ""
            else:
              step_export_error = f"{{_fb_err}} (primary: {{_primary_err}})"
    else:
      step_export_error = "NXOpen session.DexManager.CreateStepCreator is unavailable."
  except Exception as _step_exc:
    native_step_ok = False
    step_export_error = f"{{type(_step_exc).__name__}}: {{_step_exc}}"
    if os.path.isfile(stp_out):
      try:
        os.remove(stp_out)
      except OSError:
        pass
  if not native_step_ok and _has_disk_file and not is_ro_part:
    step214_exe = os.path.join(ugii_dir, "STEP214UG", "step214ug.exe")
    if os.path.isfile(step214_exe):
      if _save_failed:
        _skip_msg = (
            "Skipped on-disk step214ug.exe fallback because work_part.Save()"
            " failed."
        )
        if _skip_msg not in step_export_error:
          step_export_error = f"{{step_export_error}} {{_skip_msg}}".strip()
      else:
        _cli_err_detail = ""
        try:
          if os.path.isfile(stp_out):
            os.remove(stp_out)
          _step214_cmd = [step214_exe, p_path, f"O={{stp_out}}"]
          if os.path.isfile(step_def_p):
            _step214_cmd.append(f"D={{step_def_p}}")
          _step214_env = os.environ.copy()
          _nx_dll_dirs = [
              _d
              for _d in (
                  os.path.dirname(step214_exe),
                  os.path.join(ugii_dir, "NXBIN"),
              )
              if _d and os.path.isdir(_d)
          ]
          _cur_path = _step214_env.get("PATH", "")
          _cur_parts = [p for p in _cur_path.split(os.pathsep) if p] if _cur_path else []
          _step214_env["PATH"] = os.pathsep.join(
              _nx_dll_dirs + [p for p in _cur_parts if p not in _nx_dll_dirs]
          )
          _step214_proc = subprocess.run(
              _step214_cmd,
              stdin=subprocess.DEVNULL,
              capture_output=True,
              text=True,
              encoding="utf-8",
              errors="replace",
              cwd=export_dir,
              env=_step214_env,
              timeout=120,
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          )
          _rc = getattr(_step214_proc, "returncode", None)
          _cli_tail = (_step214_proc.stderr or _step214_proc.stdout or "").strip()[:200]
          if _rc == 0:
            _cli_ok, _cli_err = _validate_step_output("step214ug_cli_fallback")
            if _cli_ok:
              native_step_ok = True
              step_export_mode = "step214ug_cli_fallback"
              step_export_error = ""
            else:
              _cli_err_detail = _cli_err or (
                  "step214ug.exe exited rc=0 without producing a STEP file"
                  " (mode=step214ug_cli_fallback)."
              )
              if _cli_tail:
                _cli_err_detail = f"{{_cli_err_detail}} stderr={{_cli_tail}}"
          else:
            if os.path.isfile(stp_out):
              try:
                os.remove(stp_out)
              except OSError:
                pass
            _cli_err_detail = (
                f"step214ug.exe exited rc={{_rc}} without completing STEP"
                " export (mode=step214ug_cli_fallback)."
            )
            if _cli_tail:
              _cli_err_detail = f"{{_cli_err_detail}} stderr={{_cli_tail}}"
        except Exception as _cli_exc:
          _cli_err_detail = (
              f"step214ug_cli_fallback {{type(_cli_exc).__name__}}: {{_cli_exc}}"
          )
        if not native_step_ok and _cli_err_detail:
          step_export_error = (
              f"{{_cli_err_detail}} (prior: {{step_export_error}})"
              if step_export_error
              else _cli_err_detail
          )

  try:
    stl_creator = session.DexManager.CreateStlCreator()
    stl_creator.AutoNormalGen = True
    stl_creator.ChordalTol = float({eff_chordal})
    stl_creator.OutputType = NXOpen.STLCreator.OutputTypeEnum.Binary
    stl_creator.OutputFile = stl_out
    for b in work_part.Bodies:
      if b.IsSolidBody:
        stl_creator.ExportSelectionBlock.Add(b)
    stl_creator.Commit()
    stl_creator.Destroy()
  except Exception as _stl_exc:
    stl_export_error = f"{{type(_stl_exc).__name__}}: {{_stl_exc}}"

  prt_b64 = ""
  if os.path.isfile(p_path) and os.path.getsize(p_path) < 20_000_000:
    prt_b64 = base64.b64encode(pathlib.Path(p_path).read_bytes()).decode("ascii")
  save_warning = ""
  if prt_b64 and _has_unsaved_edits:
    if _save_failed:
      save_warning = (
          "work_part.Save() failed or left unsaved parts; prt_bytes_b64 may "
          "reflect the stale on-disk .prt rather than unsaved in-memory edits."
      )
    else:
      save_warning = (
          "Read-only part has unsaved in-memory edits (work_part.Save() "
          "skipped); prt_bytes_b64 may reflect the on-disk .prt rather than "
          "unsaved in-memory edits."
      )
  stp_b64 = ""
  if native_step_ok and os.path.isfile(stp_out) and os.path.getsize(stp_out) < 20_000_000:
    stp_b64 = base64.b64encode(pathlib.Path(stp_out).read_bytes()).decode("ascii")
  stl_b64 = ""
  if os.path.isfile(stl_out) and os.path.getsize(stl_out) < 20_000_000:
    stl_b64 = base64.b64encode(pathlib.Path(stl_out).read_bytes()).decode("ascii")

  assembly_components = []
  try:
    comp_asm = getattr(work_part, "ComponentAssembly", None)
    root_comp = getattr(comp_asm, "RootComponent", None) if comp_asm is not None else None
    if root_comp is not None:
      _stack = list(root_comp.GetChildren() or [])
      _seen_c = set()
      while _stack:
        _c = _stack.pop(0)
        if _c is None:
          continue
        _c_names = []
        for _attr in ("DisplayName", "Name"):
          _v = str(getattr(_c, _attr, "") or "").strip()
          if _v:
            _c_names.append(_v)
        try:
          _proto = getattr(_c, "Prototype", None)
          _own = getattr(_proto, "OwningPart", None) if _proto is not None else None
          if _own is not None:
            for _attr in ("Leaf", "FullPath"):
              _v = str(getattr(_own, _attr, "") or "").strip()
              if _v:
                _c_names.append(_v)
        except Exception:
          pass
        for _cn in _c_names:
          if _cn.lower() not in _seen_c:
            _seen_c.add(_cn.lower())
            assembly_components.append(_cn)
        try:
          _stack.extend(list(_c.GetChildren() or []))
        except Exception:
          pass
  except Exception:
    pass

  result = {{
      "part_path": p_path,
      "export_stem": stem,
      "native_step_exported": native_step_ok,
      "step_export_mode": step_export_mode,
      "step_export_error": step_export_error,
      "stl_export_error": stl_export_error,
      "save_warning": save_warning,
      "remote_step_path": stp_out if (native_step_ok and os.path.isfile(stp_out)) else "",
      "remote_stl_path": stl_out if os.path.isfile(stl_out) else "",
      "assembly_components": assembly_components,
      "prt_bytes_b64": prt_b64,
      "step_bytes_b64": stp_b64,
      "stl_bytes_b64": stl_b64,
  }}
"""
    capped_sync_wait_s = _cap_nx_sync_wait_s(sync_wait_s)
    res = self._rpc(
        "POST",
        "/rpc",
        {
            "action": "run_journal",
            "journal_code": journal,
            "windows_part_path": target_part,
            "headless": eff_headless,
            "open_in_gui": False,
            "prefer_live_ugraf": prefer_live_for_export,
            "use_warm_headless": True,
            "restore_ui_state": True,
            **(
                {"sync_wait_s": capped_sync_wait_s}
                if capped_sync_wait_s is not None
                else {}
            ),
        },
    )
    if isinstance(res, dict) and res.get("status") in (
        "in_progress",
        "session_busy",
    ):
      started_job_id = str(res.get("job_id") or "").strip()
      if res.get("status") == "in_progress":
        if started_job_id:
          while len(active_export_jobs) >= _MAX_TRACKED_NX_EXPORT_JOBS:
            active_export_jobs.pop(next(iter(active_export_jobs)))
          active_export_jobs[started_job_id] = {
              "local_export_dir": (local_export_dir or "").strip(),
              "windows_part_path": target_part,
          }
        return _rewrite_nx_in_progress_remediation(
            res,
            tool_name="nx_export_release_package",
            job_id=started_job_id,
        )
      busy_jid = str(res.get("active_job_id") or started_job_id or "").strip()
      if busy_jid and busy_jid in active_export_jobs:
        return _rewrite_nx_in_progress_remediation(
            res,
            tool_name="nx_export_release_package",
            job_id=busy_jid,
        )
      return res
    return self._finalize_nx_export_step_and_stl_result(
        res, local_export_dir=local_export_dir
    )


def build_nx_customization_spec(
    session: NxStatefulSession,
) -> Any:
  """Wraps `NxStatefulSession` methods into a Antigravity `CustomizationSpec`."""
  tools: list[Callable[..., Any]] = [
      session.nx_session_info,
      session.nx_entitlement_audit,
      session.nx_new_or_open_document,
      session.nx_execute_nxopen_python,
      session.nx_set_and_verify_material,
      session.nx_inspect_brep_and_dfm,
      session.nx_optimize_expressions,
      session.nx_run_nastran_fea,
      session.nx_control_viewport,
      session.nx_render_inspection_pack,
      session.nx_drawing_and_bom,
      session.nx_save_and_extract_dossier,
      session.nx_export_step_and_stl,
  ]
  logging.info("Registered %d stateful Siemens NX 2412 tools.", len(tools))
  spec_cls = (
      types.CustomizationSpec
      if types is not None
      else _FallbackCustomizationSpec
  )
  return spec_cls(
      provider_name="nx",
      tools=tools,
      strict_argument_validation=False,
      function_call_timeout_seconds=_resolve_function_call_timeout_seconds(),
  )
