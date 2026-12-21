"""PTC Creo Parametric 10.0 + Creo Simulate engineering adapter for GemCAD.

Dynamically wraps `tool_harness/creo_stateful_tools.py` so interactive Antigravity
sessions (for Mechanical / Product Design Engineers and SWEs) and headless XBox
evaluations share the exact same 12 stateful PTC Creo VB API COM (`pfcls`) &
Creo Simulate (`msengine.exe`) tools plus 4 project, Windchill `.wf` cache
safety, numeric `.prt.<N>`/`.asm.<N>` version resolution, and Agile `docs.local`
release tools (`creo_list_windows_sessions_and_projects`,
`creo_attach_or_open_project`, `creo_windchill_and_storage_status`,
`creo_export_release_package`) = 16 `creo_*` MCP tools.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
import contextlib
import json
import ntpath
import os
import pathlib
import re
import socket
import stat
import subprocess
import tempfile
from typing import Any
import urllib.request

import adapter_transport
import gemcad_uplink
import registry
import script_loader
import windows_bootstrap
from cad_checks import script_preflight

CLOUDTOP_PORTS: tuple[int, ...] = (18796, 18797, 18798, 18799)
REMOTE_BASE_PORT = 8796
CLOUDTOP_LOCK_DIR = adapter_transport.pool_lock_dir("creo", "cloudtop")
XBOX_PORTS: tuple[int, ...] = (28796, 28797, 28798, 28799)
XBOX_LOCK_DIR = adapter_transport.pool_lock_dir("creo", "xbox")
DEFAULT_IDLE_RELEASE_S = 600.0
_HEALTH_TCP_CONNECT_TIMEOUT_S = 0.35
_HEALTH_PROBE_TIMEOUT_S = 1.0
_resolve_function_call_timeout_seconds = (
    adapter_transport.resolve_function_call_timeout_seconds
)


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_CREO_MODEL_RE = re.compile(
    r"^(?P<stem>.+\.(?:prt|asm|drw))(?:\.(?P<ver>\d+))?$", re.IGNORECASE
)


def _probe_slot_lock_held(lock_dir: str, slot_idx: int, port: int) -> bool:
  """Returns True if another process holds the exclusive Creo slot lock."""
  return adapter_transport.probe_slot_lock_held(lock_dir, slot_idx, port)


def _is_loopback_port_open(port: int, timeout_s: float = 0.15) -> bool:
  """Returns True if 127.0.0.1:`port` accepts TCP connections within timeout."""
  return adapter_transport.is_loopback_port_open(
      port, timeout_s=max(0.05, float(timeout_s))
  )


def _http_get_health(
    port: int, timeout_s: float = _HEALTH_PROBE_TIMEOUT_S
) -> dict[str, Any]:
  """Queries loopback Creo worker `/health` directly with TCP fast-fail."""
  return adapter_transport.http_get_health(
      port,
      timeout_s=timeout_s,
      opener=_LOOPBACK_OPENER,
      tcp_connect_timeout_s=_HEALTH_TCP_CONNECT_TIMEOUT_S,
      create_connection_fn=socket.create_connection,
      auth_env_keys=(
          "GEMCAD_CREO_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
  )


def _probe_ports_health_parallel(
    ports: Sequence[int], timeout_s: float = _HEALTH_PROBE_TIMEOUT_S
) -> list[dict[str, Any]]:
  """Queries loopback worker `/health` across all `ports` concurrently."""
  eff_timeout = min(_HEALTH_PROBE_TIMEOUT_S, max(0.05, float(timeout_s)))
  return adapter_transport.probe_ports_health_parallel(
      ports,
      timeout_s=eff_timeout,
      health_fn=lambda p, t: _http_get_health(p, timeout_s=t),
  )


_SIBLING_CAD_SUITES: tuple[tuple[str, str, str], ...] = (
    ("solidworks", "SOLIDWORKS", "sw_new_or_open_document"),
    ("nx", "Siemens NX", "nx_new_or_open_document"),
    (
        "autodesk",
        "Autodesk Inventor / Fusion / AutoCAD",
        "autodesk_new_or_open_document",
    ),
)

_CREO_VB_API_EXTRA_REMEDIATION: tuple[str, ...] = (
    (
        "SoftwarePortal / enterprise Creo 10.0.x archives can strip `pfcvb` /"
        ' `pfclscom.exe` while leaving `vbapi` marked `installed="Y"` in'
        " `pma.xml` (false positive), and Windows Settings -> Apps only shows"
        " Repair/Uninstall (no Modify button) for SoftwarePortal-managed Creo — verify"
        " `Common Files\\x86e_win64\\obj\\pfclscom.exe` exists on disk and"
        " install/request the Creo VB API package via Software Portal or"
        " docs.local (also verify `PRO_COMM_MSG_EXE` points to"
        " `Common Files\\x86e_win64\\obj\\pro_comm_msg.exe`)."
    ),
    (
        "When registering COM manually, set `PRO_DIRECTORY` and run"
        " `vb_api_register.bat` as Administrator (note: Creo 10"
        " `pfclscom.exe` and `vb_api_register.bat` expect `./regserver` with a"
        " leading dot). If invoking `pfclscom.exe` directly, use PowerShell"
        ' syntax with the required `&` call operator: `& "C:\\Program'
        " Files\\PTC\\Creo 10.0.*\\Common Files\\x86e_win64\\obj\\"
        'pfclscom.exe" ./regserver` (or in CMD: `"C:\\Program Files\\PTC\\'
        'Creo 10.0.*\\Common Files\\x86e_win64\\obj\\pfclscom.exe"'
        " ./regserver`)."
    ),
)


def _discover_ready_sibling_adapters(
    cfg: windows_bootstrap.GemCadConfig,
    *,
    timeout_s: float = 0.4,
) -> list[dict[str, Any]]:
  """Probes sibling Pro CAD worker daemons on the same host (fast, bounded)."""
  port_forwards = getattr(
      windows_bootstrap, "CANONICAL_SUITE_PORT_FORWARDS", {}
  )
  candidates: list[tuple[str, str, str, int]] = []
  for adapter_key, display_name, entry_tool in _SIBLING_CAD_SUITES:
    pairs = port_forwards.get(adapter_key) or ()
    if not pairs:
      continue
    local_p, remote_p = pairs[0]
    probe_port = int(remote_p if cfg.is_local_windows else local_p)
    if probe_port > 0:
      candidates.append((adapter_key, display_name, entry_tool, probe_port))
  if not candidates:
    return []
  health_list = _probe_ports_health_parallel(
      [c[3] for c in candidates], timeout_s=timeout_s
  )
  ready: list[dict[str, Any]] = []
  host_label = cfg.windows_host or ("localhost" if cfg.is_local_windows else "")
  for (adapter_key, display_name, entry_tool, port), health in zip(
      candidates, health_list
  ):
    if (
        isinstance(health, Mapping)
        and health.get("status") == "ok"
        and health.get("installed", True) is not False
    ):
      ready.append({
          "adapter": adapter_key,
          "display_name": display_name,
          "local_port": port,
          "status": "ready",
          "entry_tool": entry_tool,
          "windows_host": host_label,
      })
  return ready


def _append_unique_steps(target: list[str], additions: Sequence[str]) -> None:
  """Appends remediation steps without duplicating existing entries."""
  existing = set(target)
  for step in additions:
    if step not in existing:
      target.append(step)
      existing.add(step)


def _enrich_creo_vb_api_remediation(
    result: dict[str, Any],
    *,
    cfg: windows_bootstrap.GemCadConfig,
) -> dict[str, Any]:
  """Adds SoftwarePortal pma.xml / ./regserver notes and ready sibling Pro CAD options."""
  top_is_vb_missing = result.get("error_code") == "creo_vb_api_not_installed"
  blocking_issues = result.get("blocking_issues")
  matching_issues: list[dict[str, Any]] = []
  if isinstance(blocking_issues, list):
    for issue in blocking_issues:
      if (
          isinstance(issue, dict)
          and issue.get("error_code") == "creo_vb_api_not_installed"
      ):
        matching_issues.append(issue)
  if not top_is_vb_missing and not matching_issues:
    return result

  ready_siblings = _discover_ready_sibling_adapters(cfg)
  extra_steps = list(_CREO_VB_API_EXTRA_REMEDIATION)
  if ready_siblings:
    sibling_summary = ", ".join(
        f"{s['display_name']} (`{s['entry_tool']}`)" for s in ready_siblings
    )
    extra_steps.append(
        f"Ready sibling Pro CAD adapter(s) on this host: {sibling_summary}."
        " Proactively offer to continue in a ready sibling Pro CAD tool while"
        " Creo VB API is being repaired."
    )

  if top_is_vb_missing:
    rem = result.get("remediation")
    if not isinstance(rem, list):
      rem = [str(rem)] if rem else []
      result["remediation"] = rem
    _append_unique_steps(rem, extra_steps)

  for issue in matching_issues:
    rem = issue.get("remediation")
    if not isinstance(rem, list):
      rem = [str(rem)] if rem else []
      issue["remediation"] = rem
    _append_unique_steps(rem, extra_steps)
    issue["ready_sibling_adapters"] = list(ready_siblings)

  caps = result.get("capabilities")
  sibling_vb_roots = (
      list(caps.get("sibling_creo_roots_with_vb_api") or [])
      if isinstance(caps, Mapping)
      else []
  )
  if sibling_vb_roots:
    if top_is_vb_missing and not result.get("sibling_creo_roots_with_vb_api"):
      result["sibling_creo_roots_with_vb_api"] = list(sibling_vb_roots)
    for issue in matching_issues:
      if not issue.get("sibling_creo_roots_with_vb_api"):
        issue["sibling_creo_roots_with_vb_api"] = list(sibling_vb_roots)

  result["ready_sibling_adapters"] = ready_siblings
  return result


def _ensure_ssh_port_forwards(
    cfg: windows_bootstrap.GemCadConfig,
    local_ports: Sequence[int],
    remote_base_port: int = REMOTE_BASE_PORT,
) -> dict[str, Any]:
  """Forwards Creo worker ports over an active GemCAD SSH ControlMaster."""
  return adapter_transport.ensure_ssh_port_forwards(
      cfg,
      local_ports,
      remote_base_port,
      timeout_s=4.0,
      skip_if_open_fn=lambda p: _is_loopback_port_open(p, timeout_s=0.1),
      fail_fast_on_socket_err=True,
      run_fn=subprocess.run,
  )


def discover_creo_stateful_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates `creo_stateful_tools.py` across workspace, depot, and runtime."""
  return adapter_transport.discover_stateful_tools_path(
      "creo_stateful_tools.py",
      env_var="GEMCAD_CREO_TOOLS_PATH",
      explicit_path=explicit_path,
      caller_file=__file__,
  )


def load_creo_stateful_tools_module(
    explicit_path: str = "",
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads `creo_stateful_tools` via Google3 runfiles or standalone file."""
  return adapter_transport.load_stateful_tools_module(
      "creo_stateful_tools",
      discover_fn=discover_creo_stateful_tools_path,
      logger_name="gemcad.creo",
      explicit_path=explicit_path,
      force_reload=force_reload,
  )


def _default_scratch_dir(conversation_id: str, backend: str) -> str:
  """Returns owner-only (`0700`) per-conversation Creo scratch dir outside CitC."""
  return adapter_transport.default_scratch_dir(conversation_id, "creo", backend)


def _default_bg_scratch_dir(
    conversation_id: str,
    backend: str,
    scratch_root_override: str = "",
) -> str:
  """Returns an isolated `gemcad_creo_bg_*` directory for background Creo runs."""
  safe_conv = _SAFE_ID_RE.sub("_", conversation_id.strip())[:24] or "default"
  bg_leaf = f"gemcad_creo_bg_{safe_conv}_{backend}"
  if scratch_root_override:
    bg_dir = os.path.join(scratch_root_override, bg_leaf)
    os.makedirs(bg_dir, exist_ok=True)
    return bg_dir
  uid_raw = (
      str(os.getuid())
      if hasattr(os, "getuid")
      else (os.environ.get("USERNAME") or os.environ.get("USER") or "user")
  )
  uid_tag = _SAFE_ID_RE.sub("_", uid_raw).strip("_") or "user"
  user_root = os.path.join(
      tempfile.gettempdir(), f"gemcad_workspaces_{uid_tag}"
  )
  return registry.ensure_owner_only_scratch_tree(
      user_root,
      (bg_leaf,),
      fallback_prefix="gemcad_creo_bg_",
  )


def _group_creo_version_history(
    filenames: Sequence[str],
    resolve_fn: Callable[[Sequence[str]], dict[str, str]],
) -> dict[str, Any]:
  """Groups Creo `.prt.<N>`/`.asm.<N>`/`.drw.<N>` files and resolves latest."""
  latest_map = resolve_fn(filenames)
  history: dict[str, list[dict[str, Any]]] = {}
  for raw in filenames:
    base = os.path.basename(raw)
    m = _CREO_MODEL_RE.match(base)
    if not m:
      continue
    canon = m.group("stem").lower()
    ver = int(m.group("ver") or 0)
    history.setdefault(canon, []).append({"path": raw, "version": ver})
  for canon_list in history.values():
    canon_list.sort(key=lambda item: int(item["version"]))
  return {
      "latest_models": latest_map,
      "version_history": history,
  }


def _inspect_local_creo_storage(
    target_path: str,
    resolve_fn: Callable[[Sequence[str]], dict[str, str]],
    verify_ugc_fn: Callable[[bytes], tuple[bool, str]],
) -> dict[str, Any]:
  """Inspects local/Linux Creo versioned files, read-only flags, and `.wf` cache."""
  expanded = (
      os.path.expanduser(target_path.strip()) if target_path.strip() else ""
  )
  norm_low = expanded.replace("\\", "/").lower()
  in_wf_cache = "/.wf/" in f"{norm_low}/" or "ptc_wf_root" in norm_low

  report: dict[str, Any] = {
      "probed_path": expanded,
      "exists": bool(expanded and os.path.exists(expanded)),
      "read_only": False,
      "in_windchill_wf_cache": in_wf_cache,
      "latest_models": {},
      "version_history": {},
      "ugc_header_check": None,
  }
  if not expanded or not os.path.exists(expanded):
    return report

  try:
    st_mode = os.stat(expanded).st_mode
    report["read_only"] = not bool(st_mode & stat.S_IWUSR)
  except OSError:
    pass

  scan_dir = expanded if os.path.isdir(expanded) else os.path.dirname(expanded)
  if os.path.isfile(expanded):
    try:
      with open(expanded, "rb") as bf:
        head_bytes = bf.read(2048)
      ok_ugc, msg_ugc = verify_ugc_fn(
          head_bytes
          if len(head_bytes) >= 512
          else pathlib.Path(expanded).read_bytes()
      )
      report["ugc_header_check"] = {"valid": ok_ugc, "detail": msg_ugc}
    except OSError as exc:
      report["ugc_header_check"] = {"valid": False, "detail": str(exc)}

  if scan_dir and os.path.isdir(scan_dir):
    entries: list[str] = []
    try:
      for entry in sorted(os.listdir(scan_dir)):
        if entry == ".wf":
          report["in_windchill_wf_cache"] = True
        full = os.path.join(scan_dir, entry)
        if os.path.isfile(full) and _CREO_MODEL_RE.match(entry):
          entries.append(full)
    except OSError:
      pass
    grouped = _group_creo_version_history(entries, resolve_fn)
    report.update(grouped)
  return report


def _is_attachable_desktop_creo_process(proc: Any) -> bool:
  """Returns True iff `proc` represents a visible desktop Creo GUI process."""
  if not isinstance(proc, Mapping):
    return False
  pname = (
      str(proc.get("ProcessName") or "").strip()
      or str(proc.get("name") or "").strip()
  ).lower()
  if pname.endswith(".exe"):
    pname = pname[:-4]
  if pname not in ("xtop", "parametric"):
    return False
  if bool(proc.get("is_headless")):
    return False
  if "has_visible_window" in proc and not bool(proc.get("has_visible_window")):
    return False
  return True


class _GemCadCreoSessionMixin:
  """Adds Windchill safety, numeric version resolution, and PLM export tools."""

  _project_mode: str = "working_copy"
  _protect_user_session: bool = False
  _session_mode_explicit: bool = False
  _source_project_path: str = ""
  _creo_mod_ref: Any = None

  def close(self) -> Any:
    """Resets explicit mode binding before closing the underlying lease."""
    self._session_mode_explicit = False
    parent_close = getattr(super(), "close", None)
    if callable(parent_close):
      return parent_close()
    return False

  def creo_list_windows_sessions_and_projects(
      self,
      scan_directory: str = "",
      probe_flexnet: bool = False,
  ) -> dict[str, Any]:
    """Lists live Windows Creo (`xtop.exe`/`parametric.exe`/`msengine.exe`) processes and resolves `.prt.<N>`/`.asm.<N>` numeric versions.

    Args:
      scan_directory: Optional Windows (`C:\\CreoWork`) or Linux directory to
        scan and deduplicate `.prt.<N>`/`.asm.<N>`/`.drw.<N>` versions.
      probe_flexnet: Whether to query `lmstat` against configured FlexNet
        license server endpoints.
    """
    resolve_fn = self._creo_mod_ref.resolve_latest_creo_versioned_files
    verify_fn = self._creo_mod_ref.verify_native_creo_bytes
    local_scan = _inspect_local_creo_storage(
        scan_directory, resolve_fn, verify_fn
    )

    daemon_info: dict[str, Any] = {}
    try:
      daemon_info = self._rpc(  # type: ignore[attr-defined]
          "POST",
          "/rpc",
          {"action": "list_sessions", "probe_flexnet": bool(probe_flexnet)},
          timeout=30.0 if probe_flexnet else 12.0,
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      daemon_info = {
          "status": "worker_unreachable",
          "note": str(exc),
          "processes": [],
          "capabilities": {},
      }

    remote_scan: dict[str, Any] = {}
    eff_win_dir = (
        scan_directory
        if (":" in scan_directory or "\\" in scan_directory)
        else r"C:\CreoWork"
    )
    if daemon_info.get("status") == "ok":
      scan_py = script_loader.render_python_script(
          "creo_scan_dir.py",
          config={"target_dir": eff_win_dir},
          subdir="remote_scripts",
          anchor_file=__file__,
          pass_globals=True,
      )
      try:
        r_res = self._rpc(  # type: ignore[attr-defined]
            "POST",
            "/rpc",
            {
                "action": "exec_python",
                "code": scan_py,
                "require_session": False,
                "sync_wait_s": 0,
            },
            timeout=20.0,
        )
        inner = r_res.get("result") if isinstance(r_res, dict) else None
        if isinstance(inner, dict):
          grouped = _group_creo_version_history(
              inner.get("files") or [], resolve_fn
          )
          remote_scan = {
              "directory": inner.get("directory"),
              "exists": inner.get("exists"),
              "has_windchill_wf_dir": inner.get("has_wf_dir"),
              **grouped,
          }
      except Exception:  # pylint: disable=broad-exception-caught
        pass

    if daemon_info.get("status") == "worker_unreachable":
      win_host = str(getattr(self, "windows_host", "") or "").strip()
      is_local_win = bool(getattr(self, "is_local_windows", os.name == "nt"))
      out = {
          "status": "worker_unreachable",
          "ok": False,
          "worker_error": daemon_info.get("note", ""),
          "windows_reconnect_command": "gemcad-connect",
          "remediation": windows_bootstrap.build_bridge_unreachable_remediation(
              "creo", windows_host=win_host
          ),
          "project_mode": self._project_mode,
          "protect_user_session": self._protect_user_session,
          "windows_processes": [],
          "capabilities": daemon_info.get("capabilities", {}),
          "local_project_scan": local_scan,
          "windows_project_scan": remote_scan,
      }
      return adapter_transport.annotate_unreachable_session_payload(
          out,
          adapter_name="creo",
          windows_host=win_host,
          is_local_windows=is_local_win,
          include_reconnect_when_paired=True,
      )

    out_list: dict[str, Any] = {
        "status": "ok",
        "project_mode": self._project_mode,
        "protect_user_session": self._protect_user_session,
        "windows_processes": daemon_info.get("processes", []),
        "blocking_dialogs": daemon_info.get("blocking_dialogs", []),
        "ipc_daemons": daemon_info.get("ipc_daemons", []),
        "stale_ipc_daemons_suspected": bool(
            daemon_info.get("stale_ipc_daemons_suspected", False)
        ),
        "sta_busy": bool(daemon_info.get("sta_busy", False)),
        "sta_busy_seconds": float(daemon_info.get("sta_busy_seconds") or 0.0),
        "live_creo_busy": bool(daemon_info.get("live_creo_busy", False)),
        "live_creo_ready_for_attach": bool(
            daemon_info.get("live_creo_ready_for_attach", False)
        ),
        "xtop_actively_working": bool(
            daemon_info.get("xtop_actively_working", False)
        ),
    }
    if daemon_info.get("open_dashboard"):
      out_list["open_dashboard"] = daemon_info["open_dashboard"]
    if daemon_info.get("trail_tail"):
      out_list["trail_tail"] = daemon_info["trail_tail"]
    out_list["capabilities"] = daemon_info.get("capabilities", {})
    out_list["local_project_scan"] = local_scan
    out_list["windows_project_scan"] = remote_scan
    return out_list

  def creo_attach_or_open_project(
      self,
      mode: str = "working_copy",
      windows_file_path: str = "",
      linux_file_path: str = "",
      background: bool = False,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    r"""Attaches live to desktop Creo or opens a model in `working_copy`/`in_place`/`headless` mode with Windchill read-only protection.

    Args:
      mode: `'attach_live'`, `'working_copy'` (default `IpfcModel.Backup`
        sandbox clone), `'in_place'`, `'headless'` (non-blocking background Creo
        worker in an isolated `gemcad_creo_bg_*` directory that never touches
        desktop Creo GUI), or `'detach'`.
      windows_file_path: Optional `.prt`/`.asm`/`.prt.<N>` path on Windows
        (`C:\CreoWork\...`).
      linux_file_path: Optional `.prt`/`.asm` path on Linux/macOS to upload to
        the Creo sandbox.
      background: When True, alias for non-blocking headless background
        execution (`mode='headless'`); with `mode='detach'`, detaches only the
        background headless worker without touching desktop Creo GUI.
      timeout_s: Optional bounded COM timeout in seconds (defaults to 120s when
        spawning headless Creo to open/import a file, or 60s otherwise).

    Returns:
      Status dictionary with active mode, opened model metadata, and headless
      background execution fields (`execution_mode`, `live_gui_untouched`,
      `headless_idle_timeout_s`) when running in headless background mode.
    """
    raw_mode = mode.strip().lower()
    if background and raw_mode == "attach_live":
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_invalid_background_live_combination",
          "live_gui_untouched": True,
          "error": (
              "Cannot combine mode='attach_live' with background=True. Use"
              " mode='headless' (or background=True with default mode) for"
              " isolated background execution."
          ),
      }
    if background and (not raw_mode or raw_mode == "working_copy"):
      eff_mode = "headless"
    else:
      eff_mode = raw_mode or "working_copy"

    if eff_mode not in (
        "attach_live",
        "working_copy",
        "in_place",
        "headless",
        "detach",
    ):
      return {
          "status": "error",
          "error": (
              f"Unsupported mode {mode!r}. Expected 'attach_live', "
              "'working_copy', 'in_place', 'headless', or 'detach'."
          ),
      }

    resolve_idle_fn = getattr(
        self._creo_mod_ref, "_resolve_creo_headless_idle_s", None
    )
    default_idle_s = (
        float(resolve_idle_fn()) if callable(resolve_idle_fn) else 120.0
    )

    if eff_mode == "detach":
      daemon_detached, detach_resp = (
          adapter_transport.best_effort_daemon_detach(
              self._rpc,  # type: ignore[attr-defined]
              suite_label="Creo",
              timeout_s=15.0,
          )
      )
      was_headless = self._project_mode == "headless" or bool(
          getattr(self, "_background_mode", False)
      )
      self._project_mode = "working_copy"
      self._protect_user_session = False
      self._session_mode_explicit = False
      out_detach: dict[str, Any] = {
          "status": "ok",
          "mode": "detach",
          "protect_user_session": False,
          "daemon_detached": daemon_detached,
      }
      if background or was_headless or "execution_mode" in detach_resp:
        out_detach["execution_mode"] = str(
            detach_resp.get("execution_mode") or "idle"
        )
        out_detach["live_gui_untouched"] = bool(
            detach_resp.get("live_gui_untouched", True)
        )
        out_detach["headless_idle_timeout_s"] = float(
            detach_resp.get("headless_idle_timeout_s", default_idle_s)
        )
        if "terminated_owned_pid" in detach_resp:
          out_detach["terminated_owned_pid"] = detach_resp[
              "terminated_owned_pid"
          ]
      return out_detach

    win_low = windows_file_path.replace("\\", "/").lower()
    if eff_mode == "in_place" and (
        "/.wf/" in f"{win_low}/" or "ptc_wf_root" in win_low
    ):
      return {
          "status": "blocked_windchill_readonly_cache",
          "error": (
              "Refusing mode='in_place' inside a PTC Windchill (.wf) workspace "
              "cache path. Check out the object in Windchill first or use "
              "mode='working_copy' to clone via IpfcModel.Backup."
          ),
      }

    if eff_mode == "attach_live":
      attach_payload: dict[str, Any] = {
          "action": "attach_or_start",
          "mode": "attach_live",
      }
      if timeout_s is not None:
        attach_payload["timeout_s"] = float(timeout_s)
      att_res = self._rpc(  # type: ignore[attr-defined]
          "POST", "/rpc", attach_payload
      )
      if att_res.get("status") == "ok":
        self._project_mode = "attach_live"
        self._protect_user_session = True
        self._session_mode_explicit = True
      return att_res

    archive_check_fn = getattr(
        self._creo_mod_ref, "_check_unsupported_creo_archive_path", None
    )
    if callable(archive_check_fn):
      archive_err = archive_check_fn(windows_file_path) or archive_check_fn(
          linux_file_path
      )
      if archive_err is not None:
        return archive_err

    if eff_mode == "headless" and not windows_file_path and not linux_file_path:
      bg_payload: dict[str, Any] = {
          "action": "attach_or_start",
          "mode": "headless",
          "background": True,
          "allow_headless_spawn": True,
      }
      if timeout_s is not None:
        bg_payload["timeout_s"] = float(timeout_s)
      att_bg = self._rpc("POST", "/rpc", bg_payload)  # type: ignore[attr-defined]
      if isinstance(att_bg, dict):
        if att_bg.get("status") == "ok":
          self._project_mode = "headless"
          self._protect_user_session = False
          self._session_mode_explicit = True
          setattr(self, "_background_mode", True)
        att_bg.setdefault("execution_mode", "headless_background")
        att_bg.setdefault("live_gui_untouched", True)
        att_bg.setdefault("headless_idle_timeout_s", default_idle_s)
      return att_bg

    staged_b64 = ""
    staged_name = ""
    if linux_file_path:
      exp_lin = os.path.expanduser(linux_file_path.strip())
      if not os.path.isfile(exp_lin):
        return {
            "status": "error",
            "error": f"Linux Creo file not found: {exp_lin!r}",
        }
      raw = pathlib.Path(exp_lin).read_bytes()
      staged_b64 = base64.b64encode(raw).decode("ascii")
      m = _CREO_MODEL_RE.match(os.path.basename(exp_lin))
      staged_name = m.group("stem") if m else os.path.basename(exp_lin)

    open_or_import_fn = getattr(
        self._creo_mod_ref, "build_creo_open_or_import_snippet", None
    )
    if callable(open_or_import_fn):
      open_or_import_snippet = open_or_import_fn(
          target_var="target_path",
          model_var="mdl",
          session_var="creo_session",
          disp_fn_var="_disp_pfc",
      )
    else:
      open_or_import_snippet = ""
    open_py = script_loader.render_python_script(
        "creo_attach_or_open.py",
        config={
            "mode": eff_mode,
            "windows_file_path": windows_file_path,
            "linux_file_path": linux_file_path,
            "staged_b64": staged_b64,
            "staged_name": staged_name,
            "open_or_import_snippet": open_or_import_snippet,
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )

    def _attach_or_open_via_otk() -> dict[str, Any]:
      conn_req: dict[str, Any] = {
          "action": "attach_or_start",
          "mode": eff_mode,
          "allow_headless_spawn": True,
          "background": eff_mode == "headless",
      }
      if timeout_s is not None:
        conn_req["timeout_s"] = float(timeout_s)
      conn_res = self._rpc("POST", "/rpc", conn_req)  # type: ignore[attr-defined]
      if not isinstance(conn_res, dict) or conn_res.get("status") != "ok":
        return conn_res
      self._protect_user_session = False
      stage_mode = "working_copy" if eff_mode == "in_place" else eff_mode
      stage_py = script_loader.render_python_script(
          "creo_attach_or_open.py",
          config={
              "mode": stage_mode,
              "windows_file_path": windows_file_path,
              "linux_file_path": linux_file_path,
              "staged_b64": staged_b64,
              "staged_name": staged_name,
              "open_or_import_snippet": "",
              "stage_only": True,
          },
          subdir="remote_scripts",
          anchor_file=__file__,
          pass_globals=True,
      )
      stage_res = self._rpc(  # type: ignore[attr-defined]
          "POST",
          "/rpc",
          {
              "action": "exec_python",
              "code": stage_py,
              "require_session": False,
              "sync_wait_s": 0,
          },
      )
      stage_inner = (
          stage_res.get("result") if isinstance(stage_res, dict) else None
      )
      if not isinstance(stage_res, dict) or stage_res.get("status") != "ok":
        return stage_res
      if isinstance(stage_inner, dict) and stage_inner.get("status") != "ok":
        return stage_inner
      staged_path = str((stage_inner or {}).get("staged_path") or "").strip()
      if windows_file_path.strip() and not staged_path:
        return {
            "status": "error",
            "ok": False,
            "error_code": "creo_file_not_found",
            "error": f"Creo file not found on Windows: {windows_file_path!r}",
        }
      sandbox_dir = str((stage_inner or {}).get("sandbox_dir") or "")
      otk_open = self.creo_new_or_open_document(  # type: ignore[attr-defined]
          windows_file_path=staged_path,
          model_name=(staged_name or "gemcad_part.prt")
          if not staged_path
          else "",
          timeout_s=timeout_s,
      )
      if isinstance(otk_open, dict) and otk_open.get("status") == "ok":
        self._project_mode = stage_mode
        self._protect_user_session = False
        self._session_mode_explicit = True
        self._source_project_path = windows_file_path or linux_file_path
        if eff_mode == "in_place":
          otk_open["otk_sandbox_redirect"] = True
          otk_open["note"] = (
              "Staged in_place source into isolated sandbox working copy for"
              " OTK Java confinement."
          )
        if sandbox_dir:
          otk_open["working_copy_dir"] = sandbox_dir
        if eff_mode == "headless":
          setattr(self, "_background_mode", True)
          otk_open["execution_mode"] = str(
              conn_res.get("execution_mode") or "headless_background"
          )
          otk_open["live_gui_untouched"] = bool(
              conn_res.get("live_gui_untouched", True)
          )
          otk_open["headless_idle_timeout_s"] = float(
              conn_res.get("headless_idle_timeout_s", default_idle_s)
          )
          if conn_res.get("headless_work_dir"):
            otk_open["headless_work_dir"] = conn_res["headless_work_dir"]
      return otk_open

    is_otk_fn = getattr(self, "_is_otk_bridge", None)
    if (callable(is_otk_fn) and is_otk_fn()) or getattr(
        self, "_active_bridge", ""
    ) == "otk_java_pfcasync":
      return _attach_or_open_via_otk()

    rpc_payload: dict[str, Any] = {
        "action": "exec_python",
        "code": open_py,
        "sync_wait_s": 0,
    }
    if eff_mode == "headless":
      rpc_payload["mode"] = "headless"
      rpc_payload["background"] = True
      rpc_payload["allow_headless_spawn"] = True
      rpc_payload["attach_live"] = False
      if timeout_s is not None:
        rpc_payload["timeout_s"] = float(timeout_s)
      elif windows_file_path or linux_file_path:
        # Cold headless spawn + assembly retrieve commonly exceeds 60s.
        rpc_payload["timeout_s"] = 120.0
    elif timeout_s is not None:
      rpc_payload["timeout_s"] = float(timeout_s)
    rpc_res = self._rpc(  # type: ignore[attr-defined]
        "POST", "/rpc", rpc_payload
    )
    if (
        isinstance(rpc_res, dict)
        and rpc_res.get("error_code") == "creo_otk_exec_python_unsupported"
    ):
      setattr(self, "_active_bridge", "otk_java_pfcasync")
      return _attach_or_open_via_otk()
    inner = rpc_res.get("result") if isinstance(rpc_res, dict) else None
    if isinstance(inner, dict) and inner.get("status"):
      if inner.get("status") == "ok":
        self._project_mode = eff_mode
        self._protect_user_session = False
        self._session_mode_explicit = True
        self._source_project_path = windows_file_path or linux_file_path
        if eff_mode == "headless":
          setattr(self, "_background_mode", True)
          inner["execution_mode"] = str(
              rpc_res.get("execution_mode") or "headless_background"
          )
          inner["live_gui_untouched"] = bool(
              rpc_res.get("live_gui_untouched", True)
          )
          inner["headless_idle_timeout_s"] = float(
              rpc_res.get("headless_idle_timeout_s", default_idle_s)
          )
          if rpc_res.get("headless_work_dir"):
            inner["headless_work_dir"] = rpc_res["headless_work_dir"]
          if "owned_headless_pid" in rpc_res:
            inner["owned_headless_pid"] = rpc_res["owned_headless_pid"]
      return inner
    if isinstance(rpc_res, dict) and rpc_res.get("status") != "ok":
      attach_fn = getattr(
          self._creo_mod_ref, "attach_creo_com_error_remediation", None
      )
      if callable(attach_fn) and (
          "remediation" not in rpc_res
          or isinstance(rpc_res.get("error_remediation"), dict)
      ):
        attach_fn(rpc_res, copy_cause_to_top_level=True)
    if eff_mode == "headless" and isinstance(rpc_res, dict):
      rpc_res.setdefault("execution_mode", "headless_background")
      rpc_res.setdefault("live_gui_untouched", True)
      rpc_res.setdefault("headless_idle_timeout_s", default_idle_s)
    return rpc_res

  def creo_windchill_and_storage_status(
      self,
      windows_path: str = "",
  ) -> dict[str, Any]:
    """Inspects Windows `FILE_ATTRIBUTE_READONLY`, `C:\\CreoWork`, Windchill `.wf` cache, and `.prt.<N>`/`.asm.<N>` version history.

    Args:
      windows_path: Optional file or folder path on Windows
        (`C:\\CreoWork\\...`) or Linux to audit.
    """
    resolve_fn = self._creo_mod_ref.resolve_latest_creo_versioned_files
    verify_fn = self._creo_mod_ref.verify_native_creo_bytes
    local_info = _inspect_local_creo_storage(
        windows_path, resolve_fn, verify_fn
    )

    eff_target = windows_path.strip() or r"C:\CreoWork"
    remote_info: dict[str, Any] = {}
    if ":" in eff_target or "\\" in eff_target:
      audit_py = script_loader.render_python_script(
          "creo_windchill_audit.py",
          config={"target_path": eff_target},
          subdir="remote_scripts",
          anchor_file=__file__,
          pass_globals=True,
      )
      try:
        rem = self._rpc(  # type: ignore[attr-defined]
            "POST",
            "/rpc",
            {
                "action": "exec_python",
                "code": audit_py,
                "require_session": False,
                "sync_wait_s": 0,
            },
            timeout=20.0,
        )
        inner = rem.get("result") if isinstance(rem, dict) else None
        if isinstance(inner, dict):
          files_raw = inner.pop("directory_files", [])
          grouped = _group_creo_version_history(files_raw, resolve_fn)
          remote_info = {**inner, **grouped}
      except Exception as exc:  # pylint: disable=broad-exception-caught
        remote_info = {"probed": False, "note": str(exc)}

    ro_detected = bool(
        local_info.get("read_only")
        or remote_info.get("file_attribute_readonly")
        or local_info.get("in_windchill_wf_cache")
        or remote_info.get("windchill_wf_detected")
    )
    return {
        "status": "ok",
        "read_only_or_windchill_locked": ro_detected,
        "recommended_mode": (
            "working_copy" if ro_detected else "working_copy_or_in_place"
        ),
        "windchill_portal": "docs.local",
        "local_storage": local_info,
        "windows_storage": remote_info,
    }

  def creo_export_release_package(
      self,
      local_export_dir: str = "",
  ) -> dict[str, Any]:
    """Exports verified native `.prt`/`.asm` + ISO-10303 `.STEP` + `release_manifest.json` for Windchill and Agile PLM handoff.

    Args:
      local_export_dir: Optional local directory where native Creo, `.stp`, and
        `release_manifest.json` artifacts are saved.

    Returns:
      Dictionary of exported artifact paths, verification status, and PLM
      handoff metadata.
    """

    def _export_via_otk() -> dict[str, Any]:
      dossier = self.creo_save_and_extract_dossier(export_step=True)  # type: ignore[attr-defined]
      if not isinstance(dossier, dict) or dossier.get("status") != "ok":
        return dossier
      d_inner = dict(dossier.get("result") or {})
      out_d = local_export_dir.strip() or os.path.join(
          getattr(self, "scratch_dir", tempfile.gettempdir()),
          "creo_release_pkg",
      )
      os.makedirs(out_d, exist_ok=True)
      raw_otk_fname = str(d_inner.get("model_file_name") or "gemcad_part.prt")
      otk_fname = ntpath.basename(raw_otk_fname.replace("/", "\\")).strip()
      if (
          not otk_fname
          or otk_fname in (".", "..")
          or "/" in otk_fname
          or "\\" in otk_fname
          or ":" in otk_fname
      ):
        return {
            "status": "error",
            "ok": False,
            "error_code": "creo_invalid_model_filename",
            "error": (
                "Invalid model_file_name returned by Creo OTK:"
                f" {raw_otk_fname!r}"
            ),
        }
      otk_local_native = ""
      otk_ugc_verified = False
      otk_ugc_detail = "Native bytes not transferred."
      remote_nat = str(d_inner.get("remote_native_path") or "").strip()
      fetch_fn = getattr(self, "_fetch_and_verify_temp_export", None)
      if remote_nat and callable(fetch_fn):
        nat_dst = os.path.join(out_d, otk_fname)
        ok_nat, nat_err = fetch_fn(remote_nat, nat_dst)
        if not ok_nat or not os.path.isfile(nat_dst):
          return {
              "status": "error",
              "ok": False,
              "error_code": "creo_native_export_fetch_failed",
              "error": (
                  f"Failed to fetch native Creo export {remote_nat!r}:"
                  f" {nat_err or 'file not written'}"
              ),
              "model_file_name": otk_fname,
          }
        otk_local_native = nat_dst
        otk_ugc_verified, otk_ugc_detail = (
            self._creo_mod_ref.verify_native_creo_bytes(
                pathlib.Path(nat_dst).read_bytes()
            )
        )
      step_src = str(d_inner.get("local_step_path") or "")
      dest_step = ""
      if step_src and os.path.isfile(step_src):
        dest_step = os.path.join(out_d, os.path.basename(step_src))
        if os.path.abspath(step_src) != os.path.abspath(dest_step):
          pathlib.Path(dest_step).write_bytes(
              pathlib.Path(step_src).read_bytes()
          )
      if not dest_step:
        return {
            "status": "error",
            "ok": False,
            "error_code": "creo_step_export_failed",
            "error": (
                "PTC Creo release package export did not produce a valid STEP"
                " file."
            ),
            "remediation": (
                "Verify the active Creo model exports a valid ISO-10303 STEP"
                " file. No placeholder STEP file was written."
            ),
            "model_file_name": otk_fname,
            "local_native_path": otk_local_native,
        }
      otk_manifest = {
          "status": "ok",
          "tool": "ptc_creo_parametric_10",
          "bridge": "otk_java_pfcasync",
          "plm_targets": {
              "windchill": "docs.local",
              "agile_plm": "docs.local",
          },
          "model_file_name": otk_fname,
          "local_native_path": otk_local_native,
          "ugc_container_verified": otk_ugc_verified,
          "ugc_container_detail": otk_ugc_detail,
          "local_step_path": dest_step,
          "metrology": {
              "mass": d_inner.get("mass"),
              "volume": d_inner.get("volume"),
              "surface_area": d_inner.get("surface_area"),
          },
          "remote_native_path": remote_nat,
          "remote_step_path": str(d_inner.get("remote_step_path") or ""),
      }
      manifest_p = os.path.join(out_d, "release_manifest.json")
      pathlib.Path(manifest_p).write_text(
          json.dumps(otk_manifest, indent=2), encoding="utf-8"
      )
      otk_manifest["local_manifest_path"] = manifest_p
      return otk_manifest

    is_otk_fn = getattr(self, "_is_otk_bridge", None)
    if (callable(is_otk_fn) and is_otk_fn()) or getattr(
        self, "_active_bridge", ""
    ) == "otk_java_pfcasync":
      return _export_via_otk()

    export_py = script_loader.render_python_script(
        "creo_export_release.py",
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )
    rpc_res = self._rpc(  # type: ignore[attr-defined]
        "POST",
        "/rpc",
        {"action": "exec_python", "code": export_py, "sync_wait_s": 0},
    )
    if (
        isinstance(rpc_res, dict)
        and rpc_res.get("error_code") == "creo_otk_exec_python_unsupported"
    ):
      setattr(self, "_active_bridge", "otk_java_pfcasync")
      return _export_via_otk()
    if rpc_res.get("status") != "ok":
      return rpc_res

    inner = dict(rpc_res.get("result") or {})
    out_dir = local_export_dir.strip() or os.path.join(
        getattr(self, "scratch_dir", tempfile.gettempdir()), "creo_release_pkg"
    )
    os.makedirs(out_dir, exist_ok=True)

    fname = str(inner.get("model_file_name") or "gemcad_part.prt")
    stem = os.path.splitext(fname)[0]
    native_b64 = str(inner.pop("native_bytes_b64", "") or "")
    step_b64 = str(inner.pop("step_bytes_b64", "") or "")

    local_native_path = ""
    ugc_verified = False
    ugc_detail = "Native bytes not transferred."
    if native_b64:
      raw_native = base64.b64decode(native_b64)
      ugc_verified, ugc_detail = self._creo_mod_ref.verify_native_creo_bytes(
          raw_native
      )
      local_native_path = os.path.join(out_dir, fname)
      pathlib.Path(local_native_path).write_bytes(raw_native)

    local_step_path = ""
    if step_b64:
      raw_step = base64.b64decode(step_b64)
      local_step_path = os.path.join(out_dir, f"{stem}.stp")
      pathlib.Path(local_step_path).write_bytes(raw_step)
    elif not str(inner.get("remote_step_path") or "").strip():
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_step_export_failed",
          "error": (
              "PTC Creo release package export did not produce a valid STEP"
              " file."
          ),
          "remediation": (
              "Verify the active Creo model exports a valid ISO-10303 STEP"
              " file. No placeholder STEP file was written."
          ),
          "model_file_name": fname,
          "local_native_path": local_native_path,
      }

    manifest = {
        "status": "ok",
        "tool": "ptc_creo_parametric_10",
        "plm_targets": {
            "windchill": "docs.local",
            "agile_plm": "docs.local",
        },
        "model_file_name": fname,
        "local_native_path": local_native_path,
        "ugc_container_verified": ugc_verified,
        "ugc_container_detail": ugc_detail,
        "local_step_path": local_step_path,
        "metrology": {
            "mass": inner.get("mass"),
            "volume": inner.get("volume"),
            "surface_area": inner.get("surface_area"),
        },
        "remote_native_path": inner.get("remote_native_path", ""),
        "remote_step_path": inner.get("remote_step_path", ""),
    }
    if inner.get("save_warning"):
      manifest["save_warning"] = str(inner["save_warning"])
    if "native_saved" in inner:
      manifest["native_saved"] = bool(inner["native_saved"])
    manifest_path = os.path.join(out_dir, "release_manifest.json")
    pathlib.Path(manifest_path).write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    manifest["local_manifest_path"] = manifest_path
    return manifest

  def as_gemcad_tool_list(self) -> list[Callable[..., Any]]:
    """Returns all 16 bound `creo_*` tool callables for MCP introspection."""
    return [
        self.creo_session_info,  # type: ignore[attr-defined]
        self.creo_entitlement_audit,  # type: ignore[attr-defined]
        self.creo_new_or_open_document,  # type: ignore[attr-defined]
        self.creo_execute_cad_python,  # type: ignore[attr-defined]
        self.creo_set_and_verify_material,  # type: ignore[attr-defined]
        self.creo_inspect_brep_and_dfm,  # type: ignore[attr-defined]
        self.creo_optimize_parameters,  # type: ignore[attr-defined]
        self.creo_run_simulate_fea,  # type: ignore[attr-defined]
        self.creo_control_viewport,  # type: ignore[attr-defined]
        self.creo_render_inspection_pack,  # type: ignore[attr-defined]
        self.creo_drawing_and_bom,  # type: ignore[attr-defined]
        self.creo_save_and_extract_dossier,  # type: ignore[attr-defined]
        self.creo_list_windows_sessions_and_projects,
        self.creo_attach_or_open_project,
        self.creo_windchill_and_storage_status,
        self.creo_export_release_package,
    ]


_ManagedCreoSession = adapter_transport.ManagedPoolSession


class CreoAdapter(adapter_transport.WindowsPoolAdapterBase):
  """GemCAD `EngineeringAdapter` for PTC Creo Parametric 10.0 + Creo Simulate."""

  _SUITE_NAME = "creo"
  _DISPLAY_NAME = "PTC Creo Parametric 10.0 + Creo Simulate"
  _BACKEND_ENV_VAR = "GEMCAD_CREO_BACKEND"
  _CLOUDTOP_PORTS = CLOUDTOP_PORTS
  _REMOTE_BASE_PORT = REMOTE_BASE_PORT
  _XBOX_PORTS = XBOX_PORTS
  _HEALTH_PROBE_TIMEOUT_S = _HEALTH_PROBE_TIMEOUT_S
  _PREFLIGHT_PROBE_TIMEOUT_S = _HEALTH_PROBE_TIMEOUT_S
  _PREFLIGHT_LOCAL_PROBE_TIMEOUT_S = 0.7
  _PREFLIGHT_POST_DEPLOY_TIMEOUT_S = 0.8
  _PREFLIGHT_FORWARD_BEFORE_FIRST_PROBE = False
  _SESSION_CLASS_ATTR = "CreoStatefulSession"
  _SESSION_MIXIN = _GemCadCreoSessionMixin
  _DAEMON_PY_ATTR = "CREO_WINDOWS_WORKER_DAEMON_PY"
  _DAEMON_VERSION_ATTR = "CREO_DAEMON_VERSION"
  _POOL_PROBE_USES_BUSY = False
  _SLOT_INCLUDE_BUSY_EXECUTING = False
  _SETUP_DEPLOY_ALLOWS_LOCAL_WINDOWS = False

  def __init__(
      self,
      *,
      creo_tools_path: str = "",
      config_path: str = "",
      cloudtop_ports: Sequence[int] | None = None,
      xbox_ports: Sequence[int] = XBOX_PORTS,
      default_backend: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    """Initializes the PTC Creo Parametric adapter."""
    self._bg_sessions: dict[str, Any] = {}
    super().__init__(
        tools_path=creo_tools_path,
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
        "Stateful PTC Creo Parametric 10.0 VB API COM (`pfcls`), Creo Simulate "
        "FEA (`msengine.exe`), Windchill `.wf` read-only safety, `.prt.<N>` "
        f"version resolution, and STEP/PLM export on {host_label} or XBox."
    )

  def _resolve_cloudtop_uplink_ports(self) -> tuple[int, ...]:
    return gemcad_uplink.resolve_linux_service_ports("creo", CLOUDTOP_PORTS)

  def _load_tools_module(
      self, explicit_path: str = "", force_reload: bool = False
  ) -> tuple[Any, str]:
    return load_creo_stateful_tools_module(
        explicit_path, force_reload=force_reload
    )

  def _lock_dir_for_backend(self, backend: str) -> str:
    return XBOX_LOCK_DIR if backend == "xbox" else CLOUDTOP_LOCK_DIR

  def _probe_single_port_health(
      self, port: int, timeout_s: float = _HEALTH_PROBE_TIMEOUT_S
  ) -> dict[str, Any]:
    return _http_get_health(port, timeout_s=timeout_s)

  def _probe_ports_health(
      self, ports: Sequence[int], timeout_s: float = _HEALTH_PROBE_TIMEOUT_S
  ) -> list[dict[str, Any]]:
    return _probe_ports_health_parallel(ports, timeout_s=timeout_s)

  def _ensure_port_forwards(
      self,
      cfg: windows_bootstrap.GemCadConfig,
      local_ports: Sequence[int],
  ) -> dict[str, Any]:
    return _ensure_ssh_port_forwards(cfg, local_ports, REMOTE_BASE_PORT)

  def _session_subclass_attrs(self, backend: str) -> dict[str, Any]:
    del backend
    return {"_creo_mod_ref": self._mod}

  def _should_skip_lease_port_forwards(self, session: Any) -> bool:
    return any(
        _is_loopback_port_open(p, timeout_s=0.1) for p in session.worker_ports
    )

  def _iter_managed_sessions(self) -> list[Any]:
    return list(self._sessions.values()) + list(self._bg_sessions.values())

  def _close_conversation_sessions(self, conversation_id: str) -> None:
    super()._close_conversation_sessions(conversation_id)
    bg_managed = self._bg_sessions.pop(conversation_id, None)
    if bg_managed is not None:
      bg_managed.session.close()

  def _get_or_create_background_session(
      self,
      conversation_id: str,
      *,
      backend: str | None = None,
  ) -> _ManagedCreoSession:
    """Returns a dedicated isolated headless background Creo session."""
    existing = self._bg_sessions.get(conversation_id)
    if existing is not None and (
        backend is None or existing.backend == backend
    ):
      if existing.backend == "cloudtop" and self._config.windows_host:
        setattr(existing.session, "windows_host", self._config.windows_host)
      return existing
    if existing is not None:
      existing.session.close()
    eff_backend = backend or self._default_backend
    if adapter_transport.is_external_mode() and eff_backend == "xbox":
      raise ValueError(
          "Backend 'xbox' is unavailable in external mode; use 'local' or"
          " 'windows'."
      )
    bg_dir = _default_bg_scratch_dir(
        conversation_id,
        eff_backend,
        scratch_root_override=self._scratch_root_override,
    )
    ports = (
        self._xbox_ports
        if eff_backend == "xbox"
        else self.active_cloudtop_ports
    )
    lock_dir = self._lock_dir_for_backend(eff_backend)
    sess_cls = self._make_session_subclass(eff_backend)
    sess = sess_cls(
        worker_ports=ports,
        lock_dir=lock_dir,
        scratch_dir=bg_dir,
        preferred_slot=-1,
        exclude_live_slots=True,
    )
    sess._project_mode = "headless"  # pylint: disable=protected-access
    sess._protect_user_session = False  # pylint: disable=protected-access
    sess._background_mode = True  # pylint: disable=protected-access
    if eff_backend == "cloudtop" and self._config.windows_host:
      setattr(sess, "windows_host", self._config.windows_host)
    managed = _ManagedCreoSession(
        conversation_id=f"{conversation_id}::headless_bg",
        backend=eff_backend,
        session=sess,
        preferred_slot=-1,
    )
    self._bg_sessions[conversation_id] = managed
    return managed

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes a `creo_*` tool for `conversation_id`."""
    ownership_err = self._check_tool_ownership(tool_name)
    if ownership_err is not None:
      return ownership_err

    if (
        tool_name == "creo_execute_cad_python"
        and isinstance(arguments, Mapping)
        and "mode" in arguments
    ):
      coerced_args = dict(arguments)
      if not registry.coerce_exec_mode_alias(
          coerced_args, ("python_code", "background")
      ):
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_tool_arguments",
            "gemcad_adapter": self.name,
            "gemcad_backend": self._default_backend,
            "error": (
                "Invalid `mode` / `background` combination on"
                " creo_execute_cad_python. Pass background=True/False or"
                " mode='headless'/'attach_live' (without conflicting flags)."
            ),
        }
      arguments = coerced_args

    poll_job_id = (
        str(arguments.get("job_id") or "").strip()
        if tool_name == "creo_execute_cad_python"
        else ""
    )
    if tool_name == "creo_execute_cad_python" and poll_job_id:
      arguments = dict(arguments)
      arguments.setdefault("python_code", "")
    elif tool_name == "creo_execute_cad_python":
      code_src = registry.extract_code_argument(arguments)
      eff_backend = self._effective_backend(conversation_id)
      shared_issues: list[dict[str, Any]] = []
      if not bool(arguments.get("skip_preflight_lint", False)):
        preflight_fn = getattr(self._mod, "preflight_creo_python", None)
        if callable(preflight_fn):
          pre_err = preflight_fn(code_src)
          if pre_err is not None:
            return self._tag_result_metadata(pre_err, eff_backend)
        shared_issues = script_preflight.check_python_script_preflight(
            code_src,
            filename="<creo_exec>",
            check_unimported_stdlib=True,
            preimported_stdlib=(),
            check_unbound_local=True,
            check_py311_fstring_backslash=True,
        )
      preflight_res = self._finish_script_preflight(
          conversation_id=conversation_id,
          tool_name=tool_name,
          target_label="PTC Creo",
          arguments=arguments,
          issues=shared_issues,
      )
      if preflight_res is not None:
        return preflight_res

    req_mode = str(arguments.get("mode") or "").strip().lower()
    req_bg = bool(arguments.get("background", False))
    if (
        tool_name == "creo_attach_or_open_project"
        and req_bg
        and req_mode == "attach_live"
    ):
      return {
          "status": "error",
          "ok": False,
          "error_code": "creo_invalid_background_live_combination",
          "live_gui_untouched": True,
          "gemcad_adapter": self.name,
          "gemcad_backend": self._default_backend,
          "error": (
              "Cannot combine mode='attach_live' with background=True. Use"
              " mode='headless' (or background=True with default mode) for"
              " isolated background execution."
          ),
      }
    is_bg_explicit = (
        (
            tool_name == "creo_attach_or_open_project"
            and (
                req_mode == "headless"
                or (req_bg and req_mode not in ("detach", "attach_live"))
            )
        )
        or (tool_name == "creo_execute_cad_python" and req_bg)
        or (
            tool_name == "creo_attach_or_open_project"
            and req_mode == "detach"
            and req_bg
        )
    )
    raw_bg = arguments.get("background")
    explicit_fg = (
        tool_name == "creo_execute_cad_python"
        and isinstance(raw_bg, bool)
        and not raw_bg
    )
    use_existing_bg = (
        not is_bg_explicit
        and not explicit_fg
        and conversation_id not in self._sessions
        and conversation_id in self._bg_sessions
        and not (
            tool_name == "creo_attach_or_open_project"
            and req_mode in ("attach_live", "working_copy", "in_place")
        )
    )
    use_bg_session = is_bg_explicit or use_existing_bg
    if (
        use_bg_session
        and tool_name == "creo_attach_or_open_project"
        and req_mode == "detach"
        and conversation_id not in self._bg_sessions
    ):
      resolve_idle_fn = getattr(
          self._mod, "_resolve_creo_headless_idle_s", None
      )
      idle_s = float(resolve_idle_fn()) if callable(resolve_idle_fn) else 120.0
      return {
          "status": "ok",
          "mode": "detach",
          "execution_mode": "idle",
          "live_gui_untouched": True,
          "headless_idle_timeout_s": idle_s,
          "protect_user_session": False,
          "daemon_detached": False,
          "gemcad_adapter": self.name,
          "gemcad_backend": self._default_backend,
      }

    managed = (
        self._get_or_create_background_session(conversation_id)
        if use_bg_session
        else self._get_or_create_session(conversation_id)
    )
    if (
        managed.backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
        and tool_name != "creo_windchill_and_storage_status"
    ):
      force_deploy = bool(
          arguments.get("force_deploy", False)
          or arguments.get("force_deploy_pool", False)
      )
      preflight_err = self._ensure_cloudtop_worker_ready(
          managed,
          force_deploy=force_deploy,
          allow_leased_fast_path=bool(poll_job_id),
      )
      if preflight_err is not None:
        return preflight_err

    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    managed.idle_auto_released = False

    # Auto-bind to an already-open desktop Creo session before launching on demand
    session_mode_explicit = getattr(
        managed.session, "_session_mode_explicit", False
    )
    if (
        not use_bg_session
        and not poll_job_id
        and managed.backend == "cloudtop"
        and not getattr(managed.session, "_protect_user_session", False)
        and not (
            isinstance(session_mode_explicit, bool) and session_mode_explicit
        )
        and getattr(managed.session, "_project_mode", "working_copy")
        == "working_copy"
        and tool_name not in (
            "creo_list_windows_sessions_and_projects",
            "creo_attach_or_open_project",
            "creo_windchill_and_storage_status",
            "creo_entitlement_audit",
            "creo_session_info",
        )
    ):
      att_err: dict[str, Any] | None = None
      try:
        probe = managed.session.creo_list_windows_sessions_and_projects(
            probe_flexnet=False
        )
        procs = [
            p
            for p in probe.get("windows_processes") or []
            if _is_attachable_desktop_creo_process(p)
        ]
        if procs:
          att_res = managed.session.creo_attach_or_open_project(
              mode="attach_live"
          )
          if isinstance(att_res, dict) and att_res.get("status") != "ok":
            att_err = att_res
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      if att_err is not None:
        self._tag_result_metadata(
            att_err, managed.backend, include_windows_host=True
        )
        _enrich_creo_vb_api_remediation(att_err, cfg=self._config)
        return att_err

    method, kwargs = self._prepare_tool_invocation(
        managed, tool_name, arguments
    )
    try:
      result = method(**kwargs)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      exc_msg = str(exc)
      exc_low = exc_msg.lower()
      if (
          managed.backend == "cloudtop"
          and self._explicit_cloudtop_ports is None
          and self._config.windows_host
          and (
              "uplink_client_disconnected" in exc_low
              or "no reachable ptc creo worker slots" in exc_low
          )
      ):
        managed.session.close()
        if "uplink_client_disconnected" in exc_low:
          self._record_auto_deploy_failure(
              exc_msg, failure_kind="needs_ssh_reconnect"
          )
          return self._build_needs_ssh_reconnect_payload(
              managed.backend, last_error=exc_msg
          )
        self._record_auto_deploy_failure(
            exc_msg, failure_kind="worker_unreachable"
        )
        return self._build_worker_unreachable_payload(
            managed.backend, error_msg=exc_msg
        )
      if (
          managed.backend == "cloudtop"
          and self._explicit_cloudtop_ports is None
          and not self._config.is_local_windows
          and not self._config.windows_host
          and (
              "uplink_client_disconnected" in exc_low
              or "no reachable ptc creo worker slots" in exc_low
          )
      ):
        return adapter_transport.annotate_unreachable_session_payload(
            {
                "status": "worker_unreachable",
                "ok": False,
                "gemcad_adapter": self.name,
                "gemcad_backend": managed.backend,
                "error": exc_msg,
            },
            adapter_name=self.name,
            windows_host="",
            is_local_windows=False,
        )
      return self._error_result(managed.backend, exc_msg)
    if (
        use_bg_session
        and tool_name == "creo_attach_or_open_project"
        and req_mode == "detach"
    ):
      with contextlib.suppress(Exception):
        managed.session.close()
      self._bg_sessions.pop(conversation_id, None)
    bg_detach_info: dict[str, Any] | None = None
    if (
        not use_bg_session
        and tool_name == "creo_attach_or_open_project"
        and req_mode == "detach"
        and conversation_id in self._bg_sessions
    ):
      bg_managed = self._bg_sessions.pop(conversation_id, None)
      if bg_managed is not None:
        try:
          bg_detach_info = bg_managed.session.creo_attach_or_open_project(
              mode="detach", background=True
          )
        except Exception:  # pylint: disable=broad-exception-caught
          bg_detach_info = None
        with contextlib.suppress(Exception):
          bg_managed.session.close()
    if isinstance(result, dict):
      if isinstance(bg_detach_info, dict):
        result["background_daemon_detached"] = bool(
            bg_detach_info.get("daemon_detached", False)
        )
        if "terminated_owned_pid" in bg_detach_info:
          result["terminated_background_owned_pid"] = bg_detach_info[
              "terminated_owned_pid"
          ]
      if (
          tool_name in (
              "creo_list_windows_sessions_and_projects",
              "creo_session_info",
          )
          and result.get("status") == "ok"
      ):
        self._attach_sibling_slot_sta_status(conversation_id, managed, result)
      _enrich_creo_vb_api_remediation(result, cfg=self._config)
    return self._finalize_tool_result(managed, result)

  def _attach_sibling_slot_sta_status(
      self,
      conversation_id: str,
      primary_managed: Any,
      result: dict[str, Any],
  ) -> None:
    """Propagates STA busy state from a conversation's sibling foreground/background slot."""
    fg_managed = self._sessions.get(conversation_id)
    bg_managed = self._bg_sessions.get(conversation_id)
    for is_bg_sib, sib in ((True, bg_managed), (False, fg_managed)):
      if sib is None or sib is primary_managed:
        continue
      sib_port = int(getattr(sib.session, "leased_port", 0) or 0)
      if sib_port <= 0:
        continue
      try:
        sib_health = self._probe_single_port_health(
            sib_port,
            timeout_s=min(1.5, float(self._HEALTH_PROBE_TIMEOUT_S)),
        )
      except Exception:  # pylint: disable=broad-exception-caught
        continue
      if not isinstance(sib_health, dict) or sib_health.get("status") != "ok":
        continue
      cur_busy = bool(result.get("sta_busy", False))
      cur_busy_s = float(result.get("sta_busy_seconds") or 0.0)
      sib_busy = bool(sib_health.get("sta_busy", False))
      sib_busy_s = float(sib_health.get("sta_busy_seconds") or 0.0)
      sib_summary = {
          "leased_port": sib_port,
          "mode": str(
              sib_health.get("mode") or ("headless" if is_bg_sib else "idle")
          ),
          "execution_mode": str(
              sib_health.get("execution_mode")
              or ("headless_background" if is_bg_sib else "idle")
          ),
          "owned_headless_pid": sib_health.get("owned_headless_pid"),
          "sta_busy": sib_busy,
          "sta_busy_seconds": sib_busy_s,
          "active_job_id": str(sib_health.get("active_job_id") or ""),
          "timed_out_job_id": str(sib_health.get("timed_out_job_id") or ""),
          "busy_action": str(sib_health.get("busy_action") or ""),
          "xtop_actively_working": bool(
              sib_health.get("xtop_actively_working", False)
          ),
          "blocking_dialogs": list(sib_health.get("blocking_dialogs") or ()),
      }
      if is_bg_sib:
        result["foreground_sta_busy"] = cur_busy
        result["foreground_sta_busy_seconds"] = cur_busy_s
        result["background_sta_busy"] = sib_busy
        result["background_sta_busy_seconds"] = sib_busy_s
        result["background_session"] = sib_summary
      else:
        result["background_sta_busy"] = cur_busy
        result["background_sta_busy_seconds"] = cur_busy_s
        result["foreground_sta_busy"] = sib_busy
        result["foreground_sta_busy_seconds"] = sib_busy_s
        result["foreground_session"] = sib_summary
      result["sta_busy"] = cur_busy or sib_busy
      result["sta_busy_seconds"] = max(cur_busy_s, sib_busy_s)
      if sib_busy:
        if sib_summary["xtop_actively_working"] and not result.get(
            "xtop_actively_working"
        ):
          result["xtop_actively_working"] = True
        if sib_summary["timed_out_job_id"] and not result.get(
            "timed_out_job_id"
        ):
          result["timed_out_job_id"] = sib_summary["timed_out_job_id"]
        if sib_summary["busy_action"] and not result.get("busy_action"):
          result["busy_action"] = sib_summary["busy_action"]
      if sib_busy and sib_summary["blocking_dialogs"]:
        existing_dlgs = list(result.get("blocking_dialogs") or ())
        if not existing_dlgs:
          result["blocking_dialogs"] = sib_summary["blocking_dialogs"]

  def _extra_setup_fields(self) -> dict[str, Any]:
    return {
        "windows_provisioner_script": self._PROVISIONER_SCRIPT,
        "license_servers": {
            "ptc_d_license_file": self._mod.CLH_PTC_LIC_SERVERS,
            "license_request_link": "docs.local",
        },
    }

  def _release_session_action(self, conversation_id: str) -> dict[str, Any]:
    managed = self._sessions.get(conversation_id)
    bg_managed = self._bg_sessions.pop(conversation_id, None)
    was_leased = bool(
        (managed and managed.session.leased_port > 0)
        or (bg_managed and bg_managed.session.leased_port > 0)
    )
    was_live = bool(
        managed
        and (
            getattr(managed.session, "_project_mode", "") == "attach_live"
            or getattr(managed.session, "_protect_user_session", False)
        )
    )
    detached = False
    if managed is not None:
      close_res = managed.session.close()
      if isinstance(close_res, bool):
        detached = close_res
      else:
        detached = bool(was_leased and was_live)
    if bg_managed is not None:
      bg_close_res = bg_managed.session.close()
      if isinstance(bg_close_res, bool):
        detached = detached or bg_close_res
    return {
        "status": "ok",
        "action": "release",
        "adapter": self.name,
        "conversation_id": conversation_id,
        "was_leased": was_leased,
        "detached": detached,
    }

  def _extra_pool_slot_fields(
      self, health: Mapping[str, Any]
  ) -> dict[str, Any]:
    return {
        "pfclscom_present": bool(health.get("pfclscom_present", False)),
        "vb_api_installed": bool(health.get("vb_api_installed", False)),
        "pfcls_com_registered": bool(health.get("pfcls_com_registered", False)),
        "mode": health.get("mode", "idle"),
        "execution_mode": health.get(
            "execution_mode", health.get("mode", "idle")
        ),
        "live_gui_untouched": bool(
            health.get(
                "live_gui_untouched",
                health.get("mode", "idle") != "attach_live",
            )
        ),
        "headless_idle_timeout_s": health.get("headless_idle_timeout_s"),
        "owned_headless_pid": health.get("owned_headless_pid"),
        "protect_user_session": bool(health.get("protect_user_session", False)),
        "sta_busy": bool(health.get("sta_busy", False)),
        "sta_busy_seconds": float(health.get("sta_busy_seconds") or 0.0),
    }

  def _extra_lease_summary_fields(self, session: Any) -> dict[str, Any]:
    return {
        "project_mode": getattr(session, "_project_mode", "working_copy"),
        "protect_user_session": getattr(
            session, "_protect_user_session", False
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
    """Single-pass PTC Creo `pfcls` COM extractor for GemCAD's SQLite DB."""
    del detail_level, component_filter, max_faces
    managed = self._get_or_create_session(conversation_id)
    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    code = script_loader.render_python_script(
        "creo_model_snapshot.py",
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )
    with adapter_transport.session_in_flight(managed):
      res = managed.session._rpc(  # pylint: disable=protected-access
          "POST",
          "/rpc",
          {"action": "exec_python", "code": code, "sync_wait_s": 0},
      )
    inner = (
        res.get("result")
        if isinstance(res, dict) and isinstance(res.get("result"), dict)
        else None
    )
    if inner is not None:
      if inner.get("no_active_doc"):
        return {
            "status": "error",
            "ok": False,
            "error_code": str(inner.get("error_code") or "no_active_document"),
            "error": str(
                inner.get("error")
                or "No active Creo model for model DB snapshot."
            ),
            "remediation": (
                "Attach or open a part/assembly via"
                " `creo_list_windows_sessions_and_projects` /"
                " `creo_new_or_open_document`, or pass `file_path=<.step>` to"
                " `gemcad_query_model_db`."
            ),
        }
      return inner
    return res

  def reap_idle_sessions(self) -> list[str]:
    """Auto-detaches and releases Creo leases exceeding `idle_release_s`."""
    reaped = super().reap_idle_sessions()
    if self._idle_release_s <= 0:
      return reaped
    for conv_id, managed in list(self._bg_sessions.items()):
      try_reap = getattr(managed, "try_reap_if_idle", None)
      if callable(try_reap):
        if try_reap(
            idle_release_s=self._idle_release_s,
            close_fn=managed.session.close,
            is_active_fn=lambda m=managed: m.session.leased_port > 0,
        ):
          reaped.append(f"{conv_id}::headless_bg")
      else:
        if int(getattr(managed, "in_flight_calls", 0) or 0) > 0:
          continue
        if managed.session.leased_port <= 0:
          continue
        if (
            adapter_transport.unbiased_working_clock_s()
            - managed.last_used_monotonic
        ) >= self._idle_release_s:
          managed.session.close()
          managed.idle_auto_released = True
          reaped.append(f"{conv_id}::headless_bg")
    return reaped

  def close_all(self) -> None:
    """Releases all active Creo worker leases held by this adapter."""
    super().close_all()
    for managed in list(self._bg_sessions.values()):
      with contextlib.suppress(Exception):
        managed.session.close()
    self._bg_sessions.clear()
