"""Siemens NX 2412 (`NXOpen`) 16-tool engineering adapter for GemCAD.

Dynamically wraps `tool_harness/nx_stateful_tools.py` so interactive Antigravity
sessions and headless XBox evaluations share the full 16-tool stateful `NXOpen`
suite (`nx_session_info`, `nx_entitlement_audit`,
`nx_list_windows_sessions_and_projects`, `nx_teamcenter_and_storage_status`,
`nx_attach_or_open_project`, `nx_new_or_open_document`,
`nx_execute_nxopen_python`, `nx_set_and_verify_material`,
`nx_inspect_brep_and_dfm`, `nx_optimize_expressions`, `nx_run_nastran_fea`,
`nx_control_viewport`, `nx_render_inspection_pack`, `nx_drawing_and_bom`,
`nx_save_and_extract_dossier`, `nx_export_release_package`) while preserving
backward-compatible aliases (`nx_execute_nxopen_journal`,
`nx_inspect_brep_and_mass`, `nx_export_step_and_stl`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import errno
import http.client
import inspect
import os
import pathlib
import re
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.request

import adapter_transport
import registry
import windows_bootstrap
from cad_checks import script_preflight

CLOUDTOP_PORTS: tuple[int, ...] = (18776, 18777, 18778, 18779)
REMOTE_BASE_PORT = 8776
CLOUDTOP_LOCK_DIR = adapter_transport.pool_lock_dir("nx", "cloudtop")
XBOX_PORTS: tuple[int, ...] = (28776, 28777, 28778, 28779)
XBOX_LOCK_DIR = adapter_transport.pool_lock_dir("nx", "xbox")
DEFAULT_IDLE_RELEASE_S = 600.0


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  """Resolves Antigravity function_call_timeout_seconds from env or default."""
  return adapter_transport.resolve_function_call_timeout_seconds(default)


def _nx_part_ref_identity(ref_str: str) -> tuple[str, set[str], str, bool]:
  """Returns `(canonical_key, exact_tokens, tc_item_id, has_tc_rev)`."""
  clean_ref = str(ref_str or "").strip()
  if not clean_ref:
    return "", set(), "", False
  low_ref = clean_ref.lower()
  is_win_p = bool(
      re.match(r"^[a-z]:[\\/]", low_ref)
      or low_ref.startswith("\\\\")
      or "\\" in low_ref
  )
  is_unix_p = bool(low_ref.startswith(("/", "./", "../", "~/")))
  is_tc = bool(
      low_ref.startswith(("@db", "%ugmgr"))
      or (
          "/" in low_ref
          and not is_win_p
          and not is_unix_p
          and not low_ref.endswith(".prt")
      )
  )
  if is_tc:
    sanitized = re.sub(r"[^a-z0-9_.-]+", "_", low_ref.strip("/")).strip("_")
    tc_parts = [seg for seg in low_ref.strip("/").split("/") if seg]
    if tc_parts and tc_parts[0] in ("@db", "%ugmgr"):
      tc_parts = tc_parts[1:]
    item_id = tc_parts[0] if tc_parts else sanitized
    has_rev = len(tc_parts) >= 2
    rev_pair = f"{tc_parts[0]}/{tc_parts[1]}" if has_rev else ""
    rev_sanitized = f"{tc_parts[0]}_{tc_parts[1]}" if has_rev else ""
    exact_tokens = {
        tok for tok in (low_ref, sanitized, rev_pair, rev_sanitized) if tok
    }
    if not has_rev and item_id:
      exact_tokens.add(item_id)
    canonical_key = rev_sanitized or sanitized or low_ref
    return canonical_key, exact_tokens, item_id, has_rev
  leaf_low = (
      pathlib.PureWindowsPath(clean_ref.replace("/", "\\")).name.strip().lower()
  )
  if not leaf_low:
    return "", set(), "", False
  stem_low = os.path.splitext(leaf_low)[0]
  tokens = {tok for tok in (leaf_low, stem_low) if tok}
  return stem_low or leaf_low, tokens, "", False


NX_TOOL_NAMES: tuple[str, ...] = (
    "nx_session_info",
    "nx_entitlement_audit",
    "nx_list_windows_sessions_and_projects",
    "nx_teamcenter_and_storage_status",
    "nx_attach_or_open_project",
    "nx_new_or_open_document",
    "nx_execute_nxopen_python",
    "nx_set_and_verify_material",
    "nx_inspect_brep_and_dfm",
    "nx_optimize_expressions",
    "nx_run_nastran_fea",
    "nx_control_viewport",
    "nx_render_inspection_pack",
    "nx_drawing_and_bom",
    "nx_save_and_extract_dossier",
    "nx_export_release_package",
)
LEGACY_NX_TOOL_ALIASES: frozenset[str] = frozenset({
    "nx_execute_nxopen_journal",
    "nx_inspect_brep_and_mass",
    "nx_export_step_and_stl",
})
_MAX_TRACKED_NX_RELEASE_EXPORT_JOBS = 64
_TRANSIENT_NX_JOB_POLL_ERROR_CODES: frozenset[str] = frozenset({
    "worker_unreachable",
    "uplink_client_disconnected",
    "nx_job_status_unsupported",
    "nx_rpc_timeout",
})


def _rewrite_nx_release_remediation(
    payload: Mapping[str, Any], *, job_id: str = ""
) -> dict[str, Any]:
  """Rewrites NX poll remediation to target `nx_export_release_package`."""
  out = dict(payload)
  raw_rem = out.get("remediation")
  if isinstance(raw_rem, list):
    out["remediation"] = [
        item.replace("nx_execute_nxopen_python", "nx_export_release_package")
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
          "nx_execute_nxopen_python", "nx_export_release_package"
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
        "Siemens NX export is still running. Poll"
        f" `nx_export_release_package(job_id={eff_jid!r},"
        " sync_wait_s=15)` without re-submitting."
    )
  return out


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_health(port: int, timeout_s: float = 1.5) -> dict[str, Any]:
  """Queries loopback NX worker `/health` directly."""
  return adapter_transport.http_get_health(
      port,
      timeout_s=timeout_s,
      opener=_LOOPBACK_OPENER,
      auth_env_keys=(
          "GEMCAD_NX_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
  )


def _probe_ports_health_parallel(
    ports: Sequence[int], timeout_s: float = 1.2
) -> list[dict[str, Any]]:
  """Queries loopback worker `/health` across all `ports` concurrently."""
  return adapter_transport.probe_ports_health_parallel(
      ports,
      timeout_s=timeout_s,
      health_fn=lambda p, t: _http_get_health(p, timeout_s=t),
  )


def _ensure_ssh_port_forwards(
    cfg: windows_bootstrap.GemCadConfig,
    local_ports: Sequence[int],
    remote_base_port: int = REMOTE_BASE_PORT,
) -> dict[str, Any]:
  """Forwards NX worker ports over an active GemCAD SSH ControlMaster."""
  return adapter_transport.ensure_ssh_port_forwards(
      cfg,
      local_ports,
      remote_base_port,
      timeout_s=4.0,
      fail_fast_on_socket_err=True,
      run_fn=subprocess.run,
  )


def discover_nx_stateful_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates `nx_stateful_tools.py` across workspace, depot, and runtime."""
  return adapter_transport.discover_stateful_tools_path(
      "nx_stateful_tools.py",
      env_var="GEMCAD_NX_TOOLS_PATH",
      explicit_path=explicit_path,
      caller_file=__file__,
      source_json_key="nx_stateful_tools",
  )


def load_nx_stateful_tools_module(
    explicit_path: str = "",
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads `nx_stateful_tools` via live workspace/runtime file or Google3 runfiles."""
  return adapter_transport.load_stateful_tools_module(
      "nx_stateful_tools",
      discover_fn=discover_nx_stateful_tools_path,
      logger_name="gemcad.nx",
      explicit_path=explicit_path,
      force_reload=force_reload,
      check_workspace_first=True,
      validate_runfiles_mod=lambda mod: hasattr(
          getattr(mod, "NxStatefulSession", None), "nx_execute_nxopen_python"
      ),
  )


def _default_scratch_dir(conversation_id: str, backend: str) -> str:
  """Returns owner-only (`0700`) per-conversation NX scratch dir outside CitC."""
  return adapter_transport.default_scratch_dir(conversation_id, "nx", backend)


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
_ADAPTER_TRANSPORT_ERRNOS = frozenset({
    errno.ENOTCONN,
    errno.ECONNRESET,
    errno.EPIPE,
    errno.ECONNREFUSED,
    errno.ETIMEDOUT,
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    107,
})


_CACHED_SHARED_NX_TITLE_PARSER: Callable[..., dict[str, str]] | None = None


def _get_shared_nx_window_parser() -> Callable[..., dict[str, str]]:
  """Resolves the canonical `nx_stateful_tools.parse_nx_window_part_info`."""
  global _CACHED_SHARED_NX_TITLE_PARSER
  if _CACHED_SHARED_NX_TITLE_PARSER is not None:
    return _CACHED_SHARED_NX_TITLE_PARSER
  for mod_key in (
      (
          "google3.learning.gemini.infotasks.physical_engineering."
          "tool_harness.nx_stateful_tools"
      ),
      "_gemcad_dynamic_nx_stateful_tools",
      "nx_stateful_tools",
  ):
    mod = sys.modules.get(mod_key)
    fn = (
        getattr(mod, "parse_nx_window_part_info", None)
        if mod is not None
        else None
    )
    if callable(fn):
      _CACHED_SHARED_NX_TITLE_PARSER = fn
      return fn
  mod, _ = load_nx_stateful_tools_module()
  fn = getattr(mod, "parse_nx_window_part_info")
  _CACHED_SHARED_NX_TITLE_PARSER = fn
  return fn


def check_nxopen_2412_script(python_code: str) -> list[dict[str, Any]]:
  """Runs `<1ms` NX 2412 AST pre-flight checks via `nx_stateful_tools`."""
  mod, _ = load_nx_stateful_tools_module()
  fn = getattr(mod, "check_nxopen_2412_script", None)
  if callable(fn):
    return list(fn(python_code))
  return []


def _parse_window_titles_for_nx_part(
    window_titles: Sequence[str],
    discovered_files: Sequence[str] = (),
    recent_history_parts: Sequence[str] = (),
) -> dict[str, str]:
  """Extracts open part name and path from live `ugraf.exe` window titles.

  Delegates directly to `nx_stateful_tools.parse_nx_window_part_info` so the
  adapter, stateful session, and Windows daemon share one canonical algorithm.
  """
  parser = _get_shared_nx_window_parser()
  return parser(
      window_titles,
      discovered_files=discovered_files,
      recent_history_parts=recent_history_parts,
  )


def _build_adapter_dspa_vpn_tunnel_remediation(
    capabilities: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds paste-safe single-line PowerShell remediation for `license_vpn`."""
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
  dspa_key = f"{DSPA_NX_PRIMARY_HOST}:{DSPA_NX_PRIMARY_PORT}"
  if dspa_key in tcp_probes:
    dspa_reachable = bool(tcp_probes[dspa_key])
  elif "tcp_reachable" in dspa_entry:
    dspa_reachable = bool(dspa_entry["tcp_reachable"])
  else:
    dspa_reachable = bool(dspa_entry.get("reachable", False))

  raw_concise = str(vpn_tunnel_info.get("raw_concise_output") or "")
  ds_listed = bool(
      vpn_tunnel_info.get("ds_sys_lic_listed")
      or ("license_vpn" in raw_concise.lower())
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
      "needs_dspa_vpn_tunnel_reconnect": bool(
          stale_tunnel or (not any_lic_up and not dspa_reachable)
      ),
      "powershell_remediation_command": DSPA_VPN_TUNNEL_REMEDIATION_PS,
      "powershell_paste_warning": DSPA_VPN_TUNNEL_PASTE_WARNING,
      "note": rem_note,
  }


def _classify_adapter_transport_exception(
    exc: BaseException,
    windows_host: str = "",
    *,
    is_local_windows: bool = False,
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
          err_no in _ADAPTER_TRANSPORT_ERRNOS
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
  err_no = getattr(exc, "errno", None)
  if not is_local_windows and not str(windows_host or "").strip():
    return adapter_transport.annotate_unreachable_session_payload(
        {
            "status": "worker_unreachable",
            "uplink_disconnected": is_uplink_disc,
            "transport_error": msg,
            "errno": int(err_no) if isinstance(err_no, int) else None,
            "windows_host": "",
            "dspa_vpn_tunnel_remediation": _build_adapter_dspa_vpn_tunnel_remediation(
                {}
            ),
            "error": msg,
        },
        adapter_name="nx",
        windows_host="",
        is_local_windows=False,
    )
  host_desc = windows_host or "your Windows Cloudtop"
  return {
      "status": "needs_ssh_reconnect",
      "needs_ssh_reconnect": True,
      "uplink_disconnected": True,
      "transport_error": msg,
      "errno": int(err_no) if isinstance(err_no, int) else None,
      "windows_host": windows_host,
      "windows_reconnect_command": "gemcad-connect",
      "dspa_vpn_tunnel_remediation": _build_adapter_dspa_vpn_tunnel_remediation({}),
      "error": (
          f"Uplink/SSH transport to {host_desc} is disconnected ({msg}). Run"
          " `gemcad-connect` in Windows PowerShell or Command Prompt."
      ),
  }


class _GemCadNxSessionMixin:
  """Adds Windows session, Teamcenter storage, project attachment, and release package tools for Siemens NX."""

  def nx_list_windows_sessions_and_projects(
      self,
      scan_directory: str = "",
      probe_flexnet: bool = False,
  ) -> dict[str, Any]:
    """Lists live Windows Siemens NX (`ugraf.exe`, `run_journal.exe`) processes and discovers `.prt`/`.stp` files.

    Args:
      scan_directory: Optional Windows or Linux folder to scan for `.prt` and
        `.stp` CAD files (defaults to `C:\\NXWork`).
      probe_flexnet: Whether to run `lmstat` against configured
        `SPLM_LICENSE_SERVER` endpoints.
    """
    local_files: list[str] = []
    if scan_directory:
      exp = os.path.expanduser(scan_directory.strip())
      if os.path.isdir(exp):
        try:
          for fn in sorted(os.listdir(exp))[:200]:
            if fn.lower().endswith((".prt", ".stp", ".step")):
              local_files.append(os.path.join(exp, fn))
        except OSError:
          pass

    eff_win_dir = (
        scan_directory.strip()
        if (":" in scan_directory or "\\" in scan_directory)
        else r"C:\NXWork"
    )
    daemon_res: dict[str, Any] = {}
    win_host = str(getattr(self, "windows_host", "") or "").strip()
    is_local_win = bool(getattr(self, "is_local_windows", os.name == "nt"))
    try:
      daemon_res = self._rpc(  # type: ignore[attr-defined]
          "POST",
          "/rpc",
          {
              "action": "list_sessions",
              "scan_directory": eff_win_dir,
              "probe_flexnet": bool(probe_flexnet),
          },
          timeout=30.0 if probe_flexnet else 20.0,
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      diag = _classify_adapter_transport_exception(
          exc,
          windows_host=win_host,
          is_local_windows=is_local_win,
      )
      if diag is not None:
        return {
            **diag,
            "ok": False,
            "scan_directory": eff_win_dir,
            "local_discovered_files": local_files,
            "windows_processes": [],
            "windows_discovered_files": [],
            "capabilities": {},
        }
      out = {
          "status": "worker_unreachable",
          "ok": False,
          "error": str(exc),
          "note": str(exc),
          "windows_reconnect_command": "gemcad-connect",
          "remediation": windows_bootstrap.build_bridge_unreachable_remediation(
              "nx", windows_host=win_host
          ),
          "scan_directory": eff_win_dir,
          "local_discovered_files": local_files,
          "windows_processes": [],
          "windows_discovered_files": [],
          "capabilities": {},
      }
      return adapter_transport.annotate_unreachable_session_payload(
          out,
          adapter_name="nx",
          windows_host=win_host,
          is_local_windows=is_local_win,
          include_reconnect_when_paired=False,
      )

    daemon_status = str(daemon_res.get("status") or "ok").strip().lower()
    if daemon_status not in ("ok", ""):
      err_msg = str(
          daemon_res.get("error")
          or daemon_res.get("note")
          or f"NX worker daemon returned status={daemon_status!r}."
      ).strip()
      return {
          **daemon_res,
          "status": daemon_status,
          "ok": False,
          "error": err_msg,
          "scan_directory": eff_win_dir,
          "local_discovered_files": local_files,
          "windows_processes": list(daemon_res.get("processes") or []),
          "windows_discovered_files": list(
              daemon_res.get("discovered_files") or []
          ),
          "capabilities": daemon_res.get("capabilities") or {},
      }

    caps = daemon_res.get("capabilities", {})
    raw_ux = (
        daemon_res.get("ux_preference")
        or (caps.get("ux_preference") if isinstance(caps, dict) else {})
        or {}
    )
    ux_pref = dict(raw_ux) if isinstance(raw_ux, Mapping) else {}
    procs = list(daemon_res.get("processes") or [])
    discovered_files = list(daemon_res.get("discovered_files") or [])
    ugraf_pids: list[int] = [
        int(p) for p in ux_pref.get("live_ugraf_pids") or [] if p
    ]
    ugraf_titles: list[str] = [
        str(t) for t in ux_pref.get("live_ugraf_window_titles") or [] if t
    ]
    for proc_item in procs:
      if isinstance(proc_item, Mapping) and str(
          proc_item.get("ProcessName") or ""
      ).lower() in ("ugraf", "ugraf.exe"):
        pid_val = int(proc_item.get("Id") or 0)
        if pid_val and pid_val not in ugraf_pids:
          ugraf_pids.append(pid_val)
        win_t = str(proc_item.get("MainWindowTitle") or "").strip()
        if win_t and win_t not in ugraf_titles:
          ugraf_titles.append(win_t)

    live_ugraf_running = bool(
        ugraf_pids or ugraf_titles or ux_pref.get("live_ugraf_running")
    )
    raw_bound_pid = int(daemon_res.get("bound_pid") or 0)
    raw_known_part = str(daemon_res.get("last_known_live_part") or "").strip()
    if live_ugraf_running:
      parsed_part = _parse_window_titles_for_nx_part(
          ugraf_titles,
          discovered_files=discovered_files,
          recent_history_parts=list(ux_pref.get("recent_history_parts") or []),
      )
      if parsed_part["live_active_part"]:
        live_active_part = parsed_part["live_active_part"]
      elif not ugraf_titles:
        live_active_part = str(
            ux_pref.get("live_active_part")
            or daemon_res.get("live_active_part")
            or ""
        ).strip()
      else:
        live_active_part = ""
      if raw_bound_pid > 0 and (not ugraf_pids or raw_bound_pid in ugraf_pids):
        eff_bound_pid = raw_bound_pid
      else:
        eff_bound_pid = 0
      if eff_bound_pid > 0 or (raw_known_part and not ugraf_pids):
        eff_last_known_live_part = raw_known_part
      else:
        eff_last_known_live_part = live_active_part or ""
      ux_pref["live_ugraf_running"] = True
      ux_pref["live_ugraf_pids"] = ugraf_pids
      ux_pref["live_ugraf_window_titles"] = ugraf_titles
      ux_pref["open_part_name"] = parsed_part["open_part_name"]
      ux_pref["open_part_title"] = parsed_part["open_part_title"]
      ux_pref["live_active_part"] = live_active_part
      if eff_bound_pid > 0:
        ux_pref["bound_pid"] = eff_bound_pid
      if eff_last_known_live_part:
        ux_pref["last_known_live_part"] = eff_last_known_live_part
    else:
      live_active_part = ""
      eff_bound_pid = 0
      eff_last_known_live_part = ""
      ux_pref["live_ugraf_running"] = False
      ux_pref["live_ugraf_pids"] = []
      ux_pref["live_ugraf_window_titles"] = []
      ux_pref["open_part_name"] = ""
      ux_pref["open_part_title"] = ""
      ux_pref["live_active_part"] = ""

    headless_last = str(
        getattr(self, "_headless_sandbox_last_part", "")
        or daemon_res.get("headless_sandbox_last_part")
        or ""
    )
    return {
        "status": "ok",
        "scan_directory": eff_win_dir,
        "active_part_path": live_active_part,
        "live_active_part": live_active_part,
        "bound_pid": eff_bound_pid,
        "last_known_live_part": eff_last_known_live_part,
        "headless_sandbox_last_part": headless_last,
        "ux_preference": ux_pref,
        "windows_processes": procs,
        "blocking_window_titles": list(
            daemon_res.get("blocking_window_titles") or []
        ),
        "worker_busy": bool(daemon_res.get("worker_busy", False)),
        "live_nx_busy": bool(daemon_res.get("live_nx_busy", False)),
        "live_nx_ready_for_attach": bool(
            daemon_res.get("live_nx_ready_for_attach", False)
        ),
        "windows_discovered_files": discovered_files,
        "local_discovered_files": local_files,
        "capabilities": caps,
    }

  def nx_teamcenter_and_storage_status(
      self,
      windows_path: str = "",
  ) -> dict[str, Any]:
    """Inspects Windows `FILE_ATTRIBUTE_READONLY`, `C:\\NXWork`, Teamcenter (`FCC_HOME` / `UGII_UGMGR_HTTP_URL`) cache, and `.prt` headers.

    Args:
      windows_path: Optional file or folder path on Windows (`C:\\NXWork\\...`)
        or Linux to audit.
    """
    eff_target = windows_path.strip() or r"C:\NXWork"
    local_info: dict[str, Any] = {
        "probed_path": eff_target,
        "exists_locally": False,
        "read_only": False,
        "in_teamcenter_fcc_cache": False,
    }
    if windows_path and not (":" in windows_path or "\\" in windows_path):
      exp = os.path.expanduser(windows_path.strip())
      if os.path.exists(exp):
        local_info["exists_locally"] = True
        local_info["read_only"] = not os.access(exp, os.W_OK)
        local_info["in_teamcenter_fcc_cache"] = (
            "/fcccache/" in exp.lower() or "/tc_cache/" in exp.lower()
        )

    remote_info: dict[str, Any] = {}
    try:
      sess_res = self._rpc(  # type: ignore[attr-defined]
          "POST",
          "/rpc",
          {
              "action": "list_sessions",
              "scan_directory": (
                  eff_target
                  if (":" in eff_target or "\\" in eff_target)
                  else r"C:\NXWork"
              ),
              "probed_path": eff_target,
              "probe_flexnet": False,
              "skip_capabilities": True,
          },
          timeout=8.0,
      )
      tc_st = (
          sess_res.get("teamcenter_status")
          if isinstance(sess_res.get("teamcenter_status"), dict)
          else {}
      )
      remote_info = {
          "probed_windows_path": eff_target,
          "nx_work_dir_exists": True,
          "discovered_files": sess_res.get("discovered_files", []),
          "teamcenter_pim_active": bool(
              tc_st.get("teamcenter_pim_active", False)
          ),
          "teamcenter_fcc_detected": bool(
              tc_st.get("teamcenter_fcc_detected", False)
          ),
          "file_attribute_readonly": bool(
              tc_st.get("file_attribute_readonly", False)
          ),
          "nxtcxml_exists": bool(tc_st.get("nxtcxml_exists", False)),
          "nxtcxml_path": str(tc_st.get("nxtcxml_path") or ""),
          "teamcenter_path_detected": bool(
              tc_st.get("teamcenter_path_detected", False)
          ),
      }
    except Exception as exc:  # pylint: disable=broad-exception-caught
      remote_info = {"probed": False, "note": str(exc)}

    ro_detected = bool(
        local_info.get("read_only")
        or local_info.get("in_teamcenter_fcc_cache")
        or remote_info.get("file_attribute_readonly")
        or remote_info.get("teamcenter_fcc_detected")
        or remote_info.get("teamcenter_pim_active")
        or remote_info.get("teamcenter_path_detected")
    )
    out: dict[str, Any] = {
        "status": "ok",
        "read_only_or_teamcenter_locked": ro_detected,
        "recommended_mode": (
            "working_copy" if ro_detected else "working_copy_or_in_place"
        ),
        "teamcenter_portal": "docs.local",
        "agile_plm_portal": "docs.local",
        "local_storage": local_info,
        "windows_storage": remote_info,
    }
    if remote_info.get("teamcenter_pim_active"):
      out["teamcenter_assembly_note"] = (
          "Teamcenter-managed `ugraf.exe` hides native OS child `.prt`"
          " occurrences (`Prototype part is temporary` / excluded reference"
          " set) when opening a local multi-file `.prt` assembly; stage local"
          " assemblies as an all-in-one single `.prt`/`.stp` or open in native"
          " non-Teamcenter NX."
      )
    return out

  def nx_attach_or_open_project(
      self,
      mode: str = "working_copy",
      windows_file_path: str = "",
      linux_file_path: str = "",
      open_in_gui: bool | None = None,
      headless: bool = False,
  ) -> dict[str, Any]:
    """Attaches live to desktop Siemens NX (`ugraf.exe`) or opens a `.prt`/`.stp` model in `working_copy`/`in_place` mode with Teamcenter read-only protection and live `NX - Modeling` GUI routing via `ugs_router.exe`.

    Args:
      mode: `'attach_live'`, `'working_copy'` (default sandbox clone),
        `'in_place'`, or `'detach'`.
      windows_file_path: Optional `.prt`/`.stp` path on Windows
        (`C:\\NXWork\\...`).
      linux_file_path: Optional `.prt`/`.stp` path on Linux/macOS to upload to
        the NX sandbox.
      open_in_gui: Whether to open/focus the model inside the interactive
        `ugraf.exe` (`NX - Modeling`) window. Defaults to `True` on desktop NX
        hosts unless `headless=True`.
      headless: Set `True` to explicitly run headlessly without opening or
        focusing the interactive `ugraf.exe` GUI.
    """
    eff_mode = mode.strip().lower() or "working_copy"
    if eff_mode not in ("attach_live", "working_copy", "in_place", "detach"):
      return {
          "status": "error",
          "error": (
              f"Unsupported mode {mode!r}. Expected 'attach_live', "
              "'working_copy', 'in_place', or 'detach'."
          ),
      }
    if eff_mode == "detach":
      prev_pid = int(getattr(self, "_attached_pid", 0) or 0)
      detach_payload: dict[str, Any] = (
          {"prev_pid": prev_pid} if prev_pid > 0 else {}
      )
      daemon_detached, _ = adapter_transport.best_effort_daemon_detach(
          self._rpc,  # type: ignore[attr-defined]
          detach_payload,
          suite_label="NX",
      )
      self._attach_live_mode = False
      self._attached_pid = 0
      return {
          "status": "ok",
          "mode": "detach",
          "protect_user_session": False,
          "daemon_detached": daemon_detached,
      }

    win_low = windows_file_path.replace("\\", "/").lower()
    if eff_mode == "in_place" and (
        "/fcccache/" in f"{win_low}/"
        or "/tc_cache/" in f"{win_low}/"
        or windows_file_path.strip().upper().startswith("@DB")
    ):
      return {
          "status": "blocked_teamcenter_readonly_cache",
          "error": (
              "Refusing mode='in_place' on a Teamcenter managed (@DB/ or FCC"
              " cache) path. Use mode='working_copy' to clone a local writable"
              " .prt into C:\\NXWork."
          ),
      }

    target_win = (windows_file_path or "").strip()
    if eff_mode == "attach_live":
      live_probe: dict[str, Any] = {}
      sess_info: dict[str, Any] = {}
      if not target_win and not headless:
        try:
          probe_payload: dict[str, Any] = {"action": "live_ui_probe"}
          cur_att_pid = int(getattr(self, "_attached_pid", 0) or 0)
          if cur_att_pid > 0:
            probe_payload["preferred_pid"] = cur_att_pid
          live_probe = self._rpc("POST", "/rpc", probe_payload, timeout=20.0)  # type: ignore[attr-defined]
          p_ctx = (
              live_probe.get("part_context")
              if isinstance(live_probe.get("part_context"), dict)
              else {}
          )
          live_details_ok = (
              live_probe.get("live_details")
              if isinstance(live_probe.get("live_details"), dict)
              else {}
          )
          probe_pid = int(
              live_probe.get("ugraf_pid")
              or live_details_ok.get("ugraf_pid")
              or 0
          )
          live_fp = str(p_ctx.get("full_path") or "").strip()
          if live_fp:
            self._active_part_path = live_fp
            self._attach_live_mode = True
            if probe_pid > 0:
              self._attached_pid = probe_pid
            return {
                "status": "ok",
                "mode": "attach_live",
                "attached_in_process": bool(live_probe.get("live_in_process")),
                **({"ugraf_pid": probe_pid} if probe_pid > 0 else {}),
                "opened_path": live_fp,
                "part_context": p_ctx,
                "selection_context": live_probe.get("selection_context", {}),
                "work_view": live_probe.get("work_view", {}),
                "features": live_probe.get("features", []),
            }
          live_wins = live_probe.get("nx_windows") or []
          live_details = (
              live_probe.get("live_details")
              if isinstance(live_probe.get("live_details"), dict)
              else {}
          )
          if (
              not bool(live_probe.get("live_in_process"))
              and isinstance(live_wins, list)
              and live_wins
          ):
            live_reason = str(
                live_details.get("reason") or "live_execution_failed"
            ).strip()
            if live_reason == "bridge_on_isolated_desktop":
              return {
                  **live_details,
                  "status": "error",
                  "ok": False,
                  "needs_setup": True,
                  "needs_bridge_restart": True,
                  "live_failure_reason": live_reason,
                  "mode": "attach_live",
                  "attached_in_process": False,
              }
            blk_titles: list[str] = []
            for raw_t in live_details.get("blocking_window_titles") or ():
              clean_t = str(raw_t or "").strip()
              if clean_t and clean_t not in blk_titles:
                blk_titles.append(clean_t)
            single_blk = str(
                live_details.get("blocking_dialog_title") or ""
            ).strip()
            if single_blk and single_blk not in blk_titles:
              blk_titles.append(single_blk)
            blk_dialogs = [
                d
                for d in live_details.get("blocking_dialogs") or ()
                if isinstance(d, Mapping)
            ]
            if blk_titles:
              joined_titles = ", ".join(repr(t) for t in blk_titles)
              titles_desc = f" (blocking dialog(s): {joined_titles})"
            else:
              titles_desc = ""
            raw_err = str(live_details.get("error") or "").strip()
            is_progress_att = (
                bool(live_details.get("transient_progress_dialog"))
                or live_reason == "nx_busy_progress_dialog"
            )
            is_ui_busy_att = live_reason == "nx_ui_thread_busy"
            is_focus_blocked_att = (
                live_reason == "foreground_focus_blocked_or_uipi"
            )
            is_jm_run_disabled_att = (
                live_reason == "journal_manager_run_disabled"
            )
            is_desktop_setup_att = live_reason in (
                "desktop_session_disconnected_or_locked",
                "bridge_on_isolated_desktop",
            )
            is_non_error_busy_att = bool(
                (
                    is_progress_att
                    or is_ui_busy_att
                    or is_focus_blocked_att
                    or is_jm_run_disabled_att
                    or live_reason == "nx_modal_dialog_blocking_alt_f8"
                    or bool(blk_titles)
                )
                and not is_desktop_setup_att
            )
            if live_reason == "desktop_session_disconnected_or_locked":
              attach_rem = [
                  (
                      "Unlock or reconnect the Windows Chrome Remote Desktop"
                      " (CRD) / RDP session hosting Siemens NX (ugraf.exe) so"
                      " there is an active interactive input desktop, then"
                      " retry attach_live."
                  ),
                  (
                      "For a local non-Teamcenter .prt file on disk, pass"
                      " windows_file_path with mode='working_copy' and"
                      " headless=True to run headlessly without an unlocked"
                      " desktop."
                  ),
              ]
            elif live_reason == "bridge_on_isolated_desktop":
              attach_rem = [
                  (
                      "Restart the GemCAD Windows bridge / gemcad-connect from"
                      " the interactive Windows desktop session (not a headless"
                      " SSH or service session) so it shares the desktop with"
                      " ugraf.exe."
                  ),
                  (
                      "For a local non-Teamcenter .prt file on disk, pass"
                      " windows_file_path with mode='working_copy' and"
                      " headless=True."
                  ),
              ]
            elif is_focus_blocked_att:
              attach_rem = [
                  (
                      "Another Windows application briefly held foreground"
                      " focus while attaching to Siemens NX (ugraf.exe); wait"
                      " 2-3 seconds and retry (or click the Siemens NX window)."
                  ),
                  (
                      "For a local non-Teamcenter .prt file on disk, pass"
                      " windows_file_path with mode='working_copy' and"
                      " headless=True."
                  ),
              ]
            elif is_jm_run_disabled_att:
              attach_rem = [
                  (
                      "Siemens NX Journal Manager 'Run' button was disabled"
                      " (typically because an interactive NX command/task"
                      " environment or background Teamcenter update is active);"
                      " wait 3-5 seconds or finish/cancel any active NX command"
                      " and retry attach_live."
                  ),
                  (
                      "If 'Run' remains disabled after retrying, confirm"
                      " Journal Language is set to Python in Siemens NX"
                      " Preferences -> User Interface -> Tools -> Journal."
                  ),
              ]
            else:
              attach_rem = [
                  (
                      "Wait for any active Teamcenter/Teamcenter download or"
                      " progress dialog in ugraf.exe to finish, then retry"
                      " attach_live."
                  ),
                  (
                      "Close or acknowledge any blocking modal dialog in"
                      " Siemens NX (ugraf.exe) and retry."
                  ),
                  (
                      "For a local non-Teamcenter .prt file on disk, pass"
                      " windows_file_path with mode='working_copy' and"
                      " headless=True."
                  ),
              ]
            attach_err_out: dict[str, Any] = {
                "status": "session_busy" if is_non_error_busy_att else "error",
                "ok": True if is_non_error_busy_att else False,
                "mode": "attach_live",
                "attached_in_process": False,
                "live_in_process": False,
                "error_code": "live_ugraf_busy_or_modal_blocked",
                "reason": "live_ugraf_busy_or_modal_blocked",
                "live_failure_reason": live_reason,
                "blocking_window_titles": blk_titles,
                "nx_windows": live_wins,
                "error": (
                    "Live Siemens NX (ugraf.exe) is busy or modal-blocked"
                    f" during attach_live{titles_desc} [{live_reason}]"
                    + (f": {raw_err}" if raw_err else ".")
                    + " Refusing to silently fall back to an empty headless"
                    " worker."
                ),
                "remediation": attach_rem,
            }
            if is_desktop_setup_att:
              attach_err_out["needs_setup"] = True
              if live_reason == "desktop_session_disconnected_or_locked":
                attach_err_out["needs_desktop_unlock"] = True
              else:
                attach_err_out["needs_bridge_restart"] = True
            if is_non_error_busy_att:
              attach_err_out["busy"] = True
              attach_err_out["retryable"] = True
              if is_progress_att:
                attach_err_out["busy_reason"] = "transient_progress_dialog"
                attach_err_out["recommended_poll_after_s"] = 5
              elif is_ui_busy_att:
                attach_err_out["busy_reason"] = "ui_thread_busy"
                attach_err_out["recommended_poll_after_s"] = 10
              elif is_focus_blocked_att:
                attach_err_out["busy_reason"] = "foreground_focus_blocked"
                attach_err_out["recommended_poll_after_s"] = 3
              elif is_jm_run_disabled_att:
                attach_err_out["busy_reason"] = (
                    "nx_journal_manager_run_disabled"
                )
                attach_err_out["recommended_poll_after_s"] = 5
              else:
                attach_err_out["busy_reason"] = "modal_dialog_open"
                attach_err_out["recommended_poll_after_s"] = None
              attach_err_out["wait_for_user"] = not (
                  is_progress_att
                  or is_ui_busy_att
                  or is_focus_blocked_att
                  or is_jm_run_disabled_att
              )
            if blk_dialogs:
              attach_err_out["blocking_dialogs"] = blk_dialogs
            return attach_err_out
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      if not target_win:
        try:
          sess_info = self.nx_list_windows_sessions_and_projects()
          ux_pref = sess_info.get("ux_preference", {})
          live_cand = str(
              sess_info.get("live_active_part")
              or sess_info.get("active_part_path")
              or ux_pref.get("open_part_title")
              or ""
          ).strip()
          if live_cand:
            if (
                ":" in live_cand
                or "\\" in live_cand
                or "/" in live_cand
                or live_cand.upper().startswith(("@DB", "%UGMGR"))
            ):
              target_win = live_cand
            else:
              leaf_prt = (
                  live_cand
                  if live_cand.lower().endswith(".prt")
                  else f"{live_cand}.prt"
              )
              target_win = rf"C:\NXWork\{leaf_prt}"
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      if not target_win and not linux_file_path:
        ux_pref_now = (
            sess_info.get("ux_preference")
            if isinstance(sess_info.get("ux_preference"), Mapping)
            else {}
        )
        if bool(ux_pref_now.get("live_ugraf_running")):
          self._attach_live_mode = True
          live_pids_now = [
              int(p) for p in ux_pref_now.get("live_ugraf_pids") or [] if p
          ]
          if live_pids_now and not int(getattr(self, "_attached_pid", 0) or 0):
            self._attached_pid = live_pids_now[0]
          return {
              "status": "ok",
              "mode": "attach_live",
              "opened_path": "",
              "live_active_part": "",
              "note": (
                  "Live Siemens NX (`ugraf.exe`) window is open with No Part"
                  " currently loaded."
              ),
          }
        return {
            "status": "no_live_session",
            "mode": "attach_live",
            "opened_path": "",
            "live_active_part": "",
            "error": (
                "No live Siemens NX (`ugraf.exe`) window is currently running"
                " on desktop."
            ),
        }
    else:
      self._attach_live_mode = False
      self._attached_pid = 0

    if not target_win:
      target_win = str(
          getattr(self, "_active_part_path", "")
          or getattr(self, "_headless_sandbox_last_part", "")
          or r"C:\NXWork\nx_working_model.prt"
      )

    if eff_mode == "working_copy" and target_win.strip().upper().startswith(
        "@DB"
    ):
      safe_stem = re.sub(
          r"[^a-zA-Z0-9._-]+", "_", target_win.replace("@DB/", "")
      )[:40]
      target_win = rf"C:\NXWork\{safe_stem}_working_copy.prt"

    if linux_file_path and os.path.isfile(linux_file_path):
      if headless:
        eff_open_in_gui = False
      elif open_in_gui is not None:
        eff_open_in_gui = bool(open_in_gui)
      else:
        eff_open_in_gui = bool(getattr(self, "_ui_first_bias", True))
      return self.nx_execute_nxopen_python(  # type: ignore[attr-defined]
          python_code=(
              "result = {'status': 'ok', 'mode': "
              f"{eff_mode!r}, 'opened_path': active_part_path}}"
          ),
          linux_part_path=linux_file_path,
          save_part=False,
          open_in_gui=eff_open_in_gui,
          headless=headless,
      )

    open_res = self.nx_new_or_open_document(  # type: ignore[attr-defined]
        model_name=pathlib.PureWindowsPath(target_win.replace("/", "\\")).name,
        windows_file_path=target_win,
        open_in_gui=open_in_gui,
        headless=headless,
    )
    if eff_mode == "attach_live":
      self._attach_live_mode = True
    return {
        "status": "ok",
        "mode": eff_mode,
        "opened_path": target_win,
        "open_result": open_res,
    }

  def nx_export_release_package(
      self,
      local_export_dir: str = "",
      windows_part_path: str = "",
      chordal_tol_mm: float = 0.05,
      expected_parts: list[str] | None = None,
      job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Exports verified native `.prt` + ISO-10303 `.STEP` (`AP214`) + `.STL` + `release_manifest.json` for Teamcenter and Agile PLM handoff.

    Args:
      local_export_dir: Optional local directory where `.prt`, `.stp`, `.stl`,
        and `release_manifest.json` artifacts are saved.
      windows_part_path: Optional Windows `.prt` path; defaults to active
        session `.prt`.
      chordal_tol_mm: STL chordal tolerance in `mm` (default `0.05`).
      expected_parts: Optional list of expected part filenames/stems for
        multi-part assembly completion verification.
      job_id: Optional async job identifier returned by a prior `in_progress`
        export handoff to poll `/job_status` and collect exported files without
        re-running NX.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        long export off to non-error `in_progress` + `job_id` polling (launch
        capped at `60s`, daemon default `45s`; poll capped at `15s`, default
        `10s`).

    Returns:
      Dictionary of exported artifact paths, verification status, and PLM
      handoff metadata, or non-error `status="in_progress"` with `job_id` and
      live liveness when export exceeds `sync_wait_s`.
    """
    active_release_jobs = getattr(self, "_active_nx_release_export_jobs", None)
    if not isinstance(active_release_jobs, dict):
      active_release_jobs = {}
      setattr(self, "_active_nx_release_export_jobs", active_release_jobs)

    clean_job_id = str(job_id or "").strip()
    raw_saved_ctx = (
        active_release_jobs.get(clean_job_id) if clean_job_id else None
    )
    saved_ctx = raw_saved_ctx if isinstance(raw_saved_ctx, dict) else {}
    eff_export_dir = str(local_export_dir or "").strip() or str(
        saved_ctx.get("local_export_dir") or ""
    )
    eff_win_part = str(windows_part_path or "").strip() or str(
        saved_ctx.get("windows_part_path") or ""
    )
    eff_expected_parts = expected_parts
    if eff_expected_parts is None:
      eff_expected_parts = saved_ctx.get("expected_parts")

    exp_fn = self.nx_export_step_and_stl  # type: ignore[attr-defined]
    exp_kwargs: dict[str, Any] = {
        "windows_part_path": eff_win_part,
        "local_export_dir": eff_export_dir,
        "chordal_tol_mm": chordal_tol_mm,
    }
    try:
      sig_params = inspect.signature(exp_fn).parameters
      has_var_kw = any(
          p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
      )
    except (TypeError, ValueError):
      sig_params = {}
      has_var_kw = True
    if clean_job_id and (has_var_kw or "job_id" in sig_params):
      exp_kwargs["job_id"] = clean_job_id
    if sync_wait_s is not None and (has_var_kw or "sync_wait_s" in sig_params):
      exp_kwargs["sync_wait_s"] = sync_wait_s

    exp_res = exp_fn(**exp_kwargs)
    if isinstance(exp_res, dict) and exp_res.get("status") in (
        "session_busy",
        "in_progress",
    ):
      out_pending = {
          **exp_res,
          "tool": "siemens_nx_2412",
      }
      pending_jid = str(exp_res.get("job_id") or clean_job_id or "").strip()
      if exp_res.get("status") == "in_progress":
        if pending_jid and pending_jid not in active_release_jobs:
          while len(active_release_jobs) >= _MAX_TRACKED_NX_RELEASE_EXPORT_JOBS:
            active_release_jobs.pop(next(iter(active_release_jobs)))
          active_release_jobs[pending_jid] = {
              "local_export_dir": eff_export_dir,
              "windows_part_path": eff_win_part,
              "expected_parts": (
                  list(eff_expected_parts)
                  if eff_expected_parts is not None
                  else None
              ),
          }
        return _rewrite_nx_release_remediation(out_pending, job_id=pending_jid)
      busy_jid = str(
          exp_res.get("active_job_id") or exp_res.get("job_id") or ""
      ).strip()
      if (bool(busy_jid) and busy_jid in active_release_jobs) or (
          bool(clean_job_id) and (not busy_jid or busy_jid == clean_job_id)
      ):
        return _rewrite_nx_release_remediation(
            out_pending, job_id=busy_jid or clean_job_id
        )
      return out_pending

    if clean_job_id:
      is_transient = isinstance(exp_res, dict) and (
          bool(exp_res.get("retryable"))
          or bool(exp_res.get("timed_out"))
          or str(exp_res.get("error_code") or "")
          in _TRANSIENT_NX_JOB_POLL_ERROR_CODES
      )
      if not is_transient:
        active_release_jobs.pop(clean_job_id, None)

    inner = (
        exp_res.get("result") if isinstance(exp_res.get("result"), dict) else {}
    )
    built_refs: list[str] = []
    for key in ("local_prt_path", "part_path", "remote_prt_path"):
      v = str(inner.get(key) or "").strip()
      if v:
        built_refs.append(v)
    if eff_win_part:
      built_refs.append(eff_win_part)
    for list_key in (
        "assembly_components",
        "referenced_parts",
        "component_parts",
        "exported_parts",
        "local_referenced_prt_paths",
    ):
      raw_list = inner.get(list_key)
      if isinstance(raw_list, (list, tuple)):
        for item in raw_list:
          item_s = str(item or "").strip()
          if item_s:
            built_refs.append(item_s)

    built_canonical_keys: set[str] = set()
    built_exact_tokens: set[str] = set()
    built_tc_item_ids: set[str] = set()
    for ref in built_refs:
      canonical_key, ref_tokens, tc_item_id, has_tc_rev = _nx_part_ref_identity(
          ref
      )
      if canonical_key:
        built_canonical_keys.add(canonical_key)
      built_exact_tokens.update(ref_tokens)
      if has_tc_rev and tc_item_id:
        built_tc_item_ids.add(tc_item_id)
    # Collapse bare Teamcenter DisplayName aliases (e.g. `D-0001798080`) when a
    # revisioned ref (`D-0001798080/01`) is already counted, while keeping
    # distinct revisions (`D-0001832793/01` vs `D-0001832793/02`) separate.
    built_canonical_keys -= built_tc_item_ids

    cleaned_expected = [
        str(p).strip() for p in eff_expected_parts or [] if str(p or "").strip()
    ]
    missing_parts: list[str] = []
    if cleaned_expected:
      for ep in cleaned_expected:
        _, ep_tokens, _, ep_has_tc_rev = _nx_part_ref_identity(ep)
        if ep_has_tc_rev:
          matched = bool(ep_tokens & built_exact_tokens)
        else:
          matched = bool(ep_tokens & (built_exact_tokens | built_tc_item_ids))
        if not matched:
          missing_parts.append(ep)
      expected_part_count = len(cleaned_expected)
      built_part_count = expected_part_count - len(missing_parts)
      completion_status = "partial" if missing_parts else "complete"
    else:
      expected_part_count = 0
      built_part_count = len(built_canonical_keys)
      completion_status = "complete" if built_part_count > 0 else "empty"

    status_val = (
        str(exp_res.get("status") or "ok")
        if isinstance(exp_res, dict)
        else "ok"
    )
    out: dict[str, Any] = {
        "status": status_val,
        "tool": "siemens_nx_2412",
        "plm_targets": {
            "teamcenter": "docs.local",
            "agile_plm": "docs.local",
        },
        "local_prt_path": inner.get("local_prt_path", ""),
        "local_step_path": inner.get("local_step_path", ""),
        "local_stl_path": inner.get("local_stl_path", ""),
        "local_manifest_path": inner.get("local_manifest_path", ""),
        "nx_prt_verified": inner.get(
            "nx_prt_verified", bool(inner.get("local_prt_path"))
        ),
        "expected_part_count": expected_part_count,
        "built_part_count": built_part_count,
        "missing_parts": missing_parts,
        "completion_status": completion_status,
        "result": inner,
    }
    if isinstance(exp_res, dict):
      if isinstance(exp_res.get("ok"), bool):
        out["ok"] = exp_res["ok"]
      for passthrough_key in (
          "job_id",
          "async_completed",
          "recovered_from_disk",
          "timed_out",
          "retryable",
          "error_code",
          "error",
          "remediation",
      ):
        if exp_res.get(passthrough_key):
          out[passthrough_key] = exp_res[passthrough_key]
    return out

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

    Returns:
      Dictionary containing captured view metadata and local PNG file paths.
    """
    base_fn = super().nx_render_inspection_pack  # type: ignore[misc]
    sig_params = inspect.signature(base_fn).parameters
    kwargs: dict[str, Any] = {
        "views": views,
        "background": background,
        "capture_live_window": capture_live_window,
        "section_plane": section_plane,
        "section_offset_mm": section_offset_mm,
    }
    if "hide_wcs" in sig_params:
      kwargs["hide_wcs"] = bool(hide_wcs)
    if "auto_crop" in sig_params:
      kwargs["auto_crop"] = bool(auto_crop)
    return base_fn(**kwargs)

  def as_gemcad_tool_list(self) -> list[Callable[..., Any]]:
    """Returns all 16 bound `nx_*` tool callables for MCP schema introspection."""
    return [
        self.nx_session_info,  # type: ignore[attr-defined]
        self.nx_entitlement_audit,  # type: ignore[attr-defined]
        self.nx_list_windows_sessions_and_projects,
        self.nx_teamcenter_and_storage_status,
        self.nx_attach_or_open_project,
        self.nx_new_or_open_document,  # type: ignore[attr-defined]
        self.nx_execute_nxopen_python,  # type: ignore[attr-defined]
        self.nx_set_and_verify_material,  # type: ignore[attr-defined]
        self.nx_inspect_brep_and_dfm,  # type: ignore[attr-defined]
        self.nx_optimize_expressions,  # type: ignore[attr-defined]
        self.nx_run_nastran_fea,  # type: ignore[attr-defined]
        self.nx_control_viewport,  # type: ignore[attr-defined]
        self.nx_render_inspection_pack,  # type: ignore[attr-defined]
        self.nx_drawing_and_bom,  # type: ignore[attr-defined]
        self.nx_save_and_extract_dossier,  # type: ignore[attr-defined]
        self.nx_export_release_package,
    ]


class NxAdapter(adapter_transport.WindowsPoolAdapterBase):
  """GemCAD `EngineeringAdapter` for Siemens NX 2412 (`NXOpen`)."""

  _SUITE_NAME = "nx"
  _DISPLAY_NAME = "Siemens NX 2412 (NXOpen)"
  _BACKEND_ENV_VAR = "GEMCAD_NX_BACKEND"
  _CLOUDTOP_PORTS = CLOUDTOP_PORTS
  _REMOTE_BASE_PORT = REMOTE_BASE_PORT
  _XBOX_PORTS = XBOX_PORTS
  _SESSION_CLASS_ATTR = "NxStatefulSession"
  _SESSION_MIXIN = _GemCadNxSessionMixin
  _DAEMON_PY_ATTR = "NX_WINDOWS_WORKER_DAEMON_PY"
  _DAEMON_VERSION_ATTR = "NX_DAEMON_VERSION"
  _LEGACY_TOOL_ALIASES = LEGACY_NX_TOOL_ALIASES
  _DROP_NONE_WITH_NON_NONE_DEFAULT = True

  def __init__(
      self,
      *,
      nx_tools_path: str = "",
      config_path: str = "",
      cloudtop_ports: Sequence[int] | None = None,
      xbox_ports: Sequence[int] = XBOX_PORTS,
      default_backend: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    """Initializes the Siemens NX 2412 adapter."""
    super().__init__(
        tools_path=nx_tools_path,
        config_path=config_path,
        cloudtop_ports=cloudtop_ports,
        xbox_ports=xbox_ports,
        default_backend=default_backend,
        idle_release_s=idle_release_s,
        scratch_root_override=scratch_root_override,
    )

  @property
  def description(self) -> str:
    host_label = self._config.windows_host or "your Windows Cloudtop"
    return (
        "Stateful 16-tool Siemens NX 2412 CAD (`NXOpen` + `run_journal.exe`), "
        "exact Parasolid B-Rep mass/topology metrology, Nastran/CalculiX 3D "
        "FEA, and ISO-10303 STEP AP214 + STL export on "
        f"{host_label} or XBox."
    )

  def _load_tools_module(
      self, explicit_path: str = "", force_reload: bool = False
  ) -> tuple[Any, str]:
    return load_nx_stateful_tools_module(
        explicit_path, force_reload=force_reload
    )

  def _lock_dir_for_backend(self, backend: str) -> str:
    return XBOX_LOCK_DIR if backend == "xbox" else CLOUDTOP_LOCK_DIR

  def _probe_single_port_health(
      self, port: int, timeout_s: float = 1.5
  ) -> dict[str, Any]:
    return _http_get_health(port, timeout_s=timeout_s)

  def _probe_ports_health(
      self, ports: Sequence[int], timeout_s: float = 1.2
  ) -> list[dict[str, Any]]:
    return _probe_ports_health_parallel(ports, timeout_s=timeout_s)

  def _ensure_port_forwards(
      self,
      cfg: windows_bootstrap.GemCadConfig,
      local_ports: Sequence[int],
  ) -> dict[str, Any]:
    return _ensure_ssh_port_forwards(cfg, local_ports, REMOTE_BASE_PORT)

  def _on_session_post_init(self, session: Any, backend: str) -> None:
    session._ui_first_bias = backend == "cloudtop"  # pylint: disable=protected-access

  def _handle_tool_exception(
      self, managed: adapter_transport.ManagedPoolSession, exc: Exception
  ) -> dict[str, Any]:
    """Closes `managed` without detaching and classifies transport errors."""
    try:
      managed.session.close(send_detach=False)
    except TypeError:
      managed.session.close()
    diag = _classify_adapter_transport_exception(
        exc,
        windows_host=self._config.windows_host,
        is_local_windows=self._config.is_local_windows,
    )
    if diag is not None:
      return {
          **diag,
          "gemcad_adapter": self.name,
          "gemcad_backend": managed.backend,
      }
    return self._error_result(managed.backend, str(exc))

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes an `nx_*` tool for `conversation_id`."""
    ownership_err = self._check_tool_ownership(tool_name)
    if ownership_err is not None:
      return ownership_err

    if tool_name in ("nx_execute_nxopen_python", "nx_execute_nxopen_journal"):
      poll_job_id = str(arguments.get("job_id") or "").strip()
      if poll_job_id:
        arguments = dict(arguments)
        arguments.setdefault("python_code", "")
      else:
        eff_backend = self._effective_backend(conversation_id)
        shared_issues: list[dict[str, Any]] = []
        if not bool(arguments.get("undo_last", False)) and not bool(
            arguments.get("skip_preflight_lint", False)
        ):
          raw_code = registry.extract_code_argument(
              arguments, "journal_python_code", "journal_code"
          ).strip()
          if raw_code:
            check_fn = getattr(self._mod, "check_nxopen_2412_script", None)
            fmt_fn = getattr(
                self._mod, "format_nxopen_2412_preflight_error", None
            )
            if callable(check_fn):
              lint_issues = check_fn(raw_code)
              if lint_issues:
                if callable(fmt_fn):
                  payload = dict(fmt_fn(lint_issues))
                else:
                  payload = {
                      "status": "error",
                      "ok": False,
                      "reason": "nxopen_preflight_lint_failed",
                      "preflight_lint_failed": True,
                      "preflight_issues": list(lint_issues),
                      "error": str(lint_issues),
                  }
                return self._tag_result_metadata(payload, eff_backend)
            shared_issues = script_preflight.check_python_script_preflight(
                raw_code,
                filename="<nxopen_exec>",
                check_unimported_stdlib=True,
                preimported_stdlib=script_preflight.NX_LIVE_PREIMPORTED_STDLIB,
                check_unbound_local=True,
                check_py311_fstring_backslash=True,
            )
        preflight_res = self._finish_script_preflight(
            conversation_id=conversation_id,
            tool_name=tool_name,
            target_label="Siemens NX 2412",
            arguments=arguments,
            issues=shared_issues,
        )
        if preflight_res is not None:
          return preflight_res

    managed = self._get_or_create_session(conversation_id)
    try:
      if (
          managed.backend == "cloudtop"
          and self._explicit_cloudtop_ports is None
      ):
        force_deploy = bool(
            arguments.get("force_deploy", False)
            or arguments.get("force_deploy_pool", False)
        )
        preflight_err = self._ensure_cloudtop_worker_ready(
            managed,
            force_deploy=force_deploy,
            skip_reconnect_return=(
                tool_name == "nx_teamcenter_and_storage_status"
            ),
            allow_leased_fast_path=True,
        )
        if preflight_err is not None:
          if (
              tool_name == "nx_entitlement_audit"
              and preflight_err.get("status") == "needs_ssh_reconnect"
          ):
            preflight_err.setdefault(
                "dspa_vpn_tunnel_remediation",
                _build_adapter_dspa_vpn_tunnel_remediation({}),
            )
          return preflight_err
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return self._handle_tool_exception(managed, exc)

    if managed.backend == "cloudtop":
      if self._config.windows_host:
        setattr(managed.session, "windows_host", self._config.windows_host)
      setattr(
          managed.session,
          "is_local_windows",
          bool(self._config.is_local_windows),
      )
    method, kwargs = self._prepare_tool_invocation(
        managed, tool_name, arguments
    )
    try:
      result = method(**kwargs)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return self._handle_tool_exception(managed, exc)
    if (
        isinstance(result, dict)
        and tool_name == "nx_entitlement_audit"
        and isinstance(result.get("capabilities"), Mapping)
    ):
      dspa_rem = _build_adapter_dspa_vpn_tunnel_remediation(result["capabilities"])
      result.setdefault("dspa_vpn_tunnel_remediation", dspa_rem)
      result.setdefault(
          "stale_ds_sys_lic_tunnel", dspa_rem["stale_ds_sys_lic_tunnel"]
      )
    return self._finalize_tool_result(
        managed, result, overwrite_empty_host=True
    )

  def _extra_setup_fields(self) -> dict[str, Any]:
    return {
        "windows_provisioner_script": self._PROVISIONER_SCRIPT,
        "license_servers": {
            "splm_license_server": self._mod.UNIFIED_SPLM_LICENSE_SERVER,
            "ugs_license_bundle": self._mod.DEFAULT_UGS_LICENSE_BUNDLE,
            "dspa_vpn_tunnel_service": DSPA_VPN_TUNNEL_SERVICE,
            "dspa_vpn_tunnel_backend_url": DSPA_VPN_TUNNEL_BACKEND_URL,
            "dspa_vpn_tunnel_remediation_powershell": DSPA_VPN_TUNNEL_REMEDIATION_PS,
            "powershell_paste_warning": DSPA_VPN_TUNNEL_PASTE_WARNING,
        },
    }

  def _extra_pool_slot_fields(
      self, health: Mapping[str, Any]
  ) -> dict[str, Any]:
    return {"ugii_base_dir": health.get("ugii_base_dir", "")}

  def _extra_lease_summary_fields(self, session: Any) -> dict[str, Any]:
    return {
        "active_part_path": getattr(session, "_active_part_path", ""),
        "headless_sandbox_last_part": getattr(
            session, "_headless_sandbox_last_part", ""
        ),
    }

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
  ) -> dict[str, Any]:
    """Extracts a single-pass NXOpen snapshot for GemCAD's SQLite model DB."""
    managed = self._get_or_create_session(conversation_id)
    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    with adapter_transport.session_in_flight(managed):
      return managed.session.nx_extract_model_snapshot(
          detail_level=detail_level,
          component_filter=component_filter,
          max_faces=max_faces,
      )
