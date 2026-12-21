"""Autodesk Suite (Fusion MCP + Inventor COM + AutoCAD + DWG TrueView) 12-tool adapter for GemCAD.

Dynamically wraps `tool_harness/autodesk_stateful_tools.py` so interactive
Antigravity sessions and headless XBox evaluations share the 12-tool stateful
Autodesk suite (`autodesk_session_info`, `autodesk_entitlement_audit`,
`autodesk_list_windows_sessions_and_projects`,
`autodesk_vault_and_storage_status`,
`autodesk_attach_or_open_project`, `autodesk_new_or_open_document`,
`autodesk_execute_cad_python`, `autodesk_inspect_brep_and_dfm`,
`autodesk_optimize_parameters`, `autodesk_run_nastran_or_calculix_fea`,
`autodesk_control_viewport_and_render`, `autodesk_export_release_package`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
import pathlib
import subprocess
import sys
from typing import Any
import urllib.request

import adapter_protocol
import adapter_transport
import corp_overlay
import gemcad_uplink
import registry
import windows_bootstrap
from cad_checks import script_preflight

CLOUDTOP_PORTS: tuple[int, ...] = (18816, 18817, 18818, 18819)
REMOTE_BASE_PORT = 8816
FUSION_MCP_DEFAULT_PORT = 27182
CLOUDTOP_LOCK_DIR = adapter_transport.pool_lock_dir("autodesk", "cloudtop")
XBOX_PORTS: tuple[int, ...] = (28816, 28817, 28818, 28819)
XBOX_LOCK_DIR = adapter_transport.pool_lock_dir("autodesk", "xbox")
DEFAULT_IDLE_RELEASE_S = 600.0
_resolve_function_call_timeout_seconds = (
    adapter_transport.resolve_function_call_timeout_seconds
)

AUTODESK_TOOL_NAMES: tuple[str, ...] = (
    "autodesk_session_info",
    "autodesk_entitlement_audit",
    "autodesk_list_windows_sessions_and_projects",
    "autodesk_attach_or_open_project",
    "autodesk_new_or_open_document",
    "autodesk_execute_fusion_mcp",
    "autodesk_execute_inventor_com",
    "autodesk_execute_autocad_script",
    "autodesk_optimize_parameters",
    "autodesk_inspect_brep_and_dfm",
    "autodesk_control_viewport_and_render",
    "autodesk_export_release_package",
)

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_FUSION_PRODUCT_CODES = frozenset({"fusion", "fusion360", "fusion_360", "fsn"})


def _is_public_help_mcp_call(
    tool_name: str, arguments: Mapping[str, Any]
) -> bool:
  """Returns True when a tool call targets Autodesk's public Help MCP only."""
  if tool_name != "autodesk_execute_fusion_mcp":
    return False
  action = str(arguments.get("action") or "").strip().lower()
  if action in ("query_help_mcp", "list_help_products"):
    return True
  if action == "query_api_docs":
    prod = str(arguments.get("product_code") or "").strip().lower()
    return bool(prod and prod not in _FUSION_PRODUCT_CODES)
  return False


def _uplink_matches_windows_host(
    uplink_state: Mapping[str, Any] | None, windows_host: str
) -> bool:
  """Returns True when an active Uplink session serves `windows_host`."""
  if not isinstance(uplink_state, Mapping):
    return False
  cfg_host = str(windows_host or "").strip()
  if not cfg_host:
    return True
  connected_hosts = [
      str(h).strip()
      for h in uplink_state.get("connected_hosts") or ()
      if str(h).strip()
  ]
  if connected_hosts:
    candidates = connected_hosts
  else:
    cinfo = uplink_state.get("client_info")
    cinfo_host = (
        str(cinfo.get("windows_host") or "").strip()
        if isinstance(cinfo, Mapping)
        else ""
    )
    selected = str(uplink_state.get("selected_windows_host") or "").strip()
    candidates = [h for h in (cinfo_host, selected) if h]
  if not candidates:
    return False
  match_fn = getattr(gemcad_uplink, "windows_hosts_match", None)
  if callable(match_fn):
    return any(bool(match_fn(cfg_host, cand)) for cand in candidates)
  cfg_short = cfg_host.lower().split(".", 1)[0]
  return any(cand.lower().split(".", 1)[0] == cfg_short for cand in candidates)


def _http_get_health(port: int, timeout_s: float = 1.5) -> dict[str, Any]:
  """Queries loopback Autodesk worker `/health` directly."""
  return adapter_transport.http_get_health(
      port,
      timeout_s=timeout_s,
      opener=_LOOPBACK_OPENER,
      auth_env_keys=(
          "GEMCAD_AUTODESK_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
  )


def _ensure_ssh_port_forwards(
    cfg: windows_bootstrap.GemCadConfig,
    local_ports: Sequence[int],
    remote_base_port: int = REMOTE_BASE_PORT,
) -> dict[str, Any]:
  """Forwards Autodesk worker ports + Fusion `:27182` over GemCAD SSH ControlMaster."""
  return adapter_transport.ensure_ssh_port_forwards(
      cfg,
      local_ports,
      remote_base_port,
      extra_port_pairs=((FUSION_MCP_DEFAULT_PORT, FUSION_MCP_DEFAULT_PORT),),
      timeout_s=4.0,
      fail_fast_on_socket_err=True,
      run_fn=subprocess.run,
  )


def discover_autodesk_stateful_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates `autodesk_stateful_tools.py` across workspace, depot, and runtime."""
  return adapter_transport.discover_stateful_tools_path(
      "autodesk_stateful_tools.py",
      env_var="GEMCAD_AUTODESK_TOOLS_PATH",
      explicit_path=explicit_path,
      caller_file=__file__,
  )


def load_autodesk_stateful_tools_module(
    explicit_path: str = "",
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads `autodesk_stateful_tools` via Google3 runfiles or standalone file."""
  return adapter_transport.load_stateful_tools_module(
      "autodesk_stateful_tools",
      discover_fn=discover_autodesk_stateful_tools_path,
      logger_name="gemcad.autodesk",
      explicit_path=explicit_path,
      force_reload=force_reload,
  )


def _default_scratch_dir(conversation_id: str, backend: str) -> str:
  """Returns owner-only (`0700`) per-conversation Autodesk scratch dir outside CitC."""
  return adapter_transport.default_scratch_dir(
      conversation_id, "autodesk", backend
  )


class AutodeskAdapter(adapter_transport.WindowsPoolAdapterBase):
  """GemCAD `EngineeringAdapter` for Autodesk Suite (Fusion MCP + Inventor + AutoCAD)."""

  _SUITE_CONFIG = adapter_protocol.SuiteConfig(
      suite_name="autodesk",
      display_name=(
          "Autodesk Suite (Fusion Win/macOS MCP + Inventor COM + AutoCAD +"
          " Revit/Help MCP)"
      ),
      backend_env_var="GEMCAD_AUTODESK_BACKEND",
      cloudtop_ports=CLOUDTOP_PORTS,
      remote_base_port=REMOTE_BASE_PORT,
      xbox_ports=XBOX_PORTS,
      health_probe_timeout_s=1.0,
      session_class_attr="AutodeskStatefulSession",
      daemon_py_attr="AUTODESK_WINDOWS_WORKER_DAEMON_PY",
      daemon_version_attr="AUTODESK_DAEMON_VERSION",
      sync_windows_host_on_session=False,
      rebind_sessions_on_reload=False,
      slot_include_installed=False,
      use_static_composition=True,
  )

  def __init__(
      self,
      *,
      autodesk_tools_path: str = "",
      config_path: str = "",
      cloudtop_ports: Sequence[int] | None = None,
      xbox_ports: Sequence[int] = XBOX_PORTS,
      fusion_mcp_url: str = "",
      help_mcp_url: str = "",
      default_backend: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    """Initializes the Autodesk Suite adapter."""
    explicit_url = (
        fusion_mcp_url.strip()
        or os.environ.get("GEMCAD_FUSION_MCP_URL", "").strip()
    )
    self._explicit_fusion_mcp_url = bool(explicit_url)
    self._fusion_mcp_url = explicit_url
    self._help_mcp_url = help_mcp_url.strip()
    super().__init__(
        tools_path=autodesk_tools_path,
        config_path=config_path,
        cloudtop_ports=cloudtop_ports,
        xbox_ports=xbox_ports,
        default_backend=default_backend,
        idle_release_s=idle_release_s,
        scratch_root_override=scratch_root_override,
    )

  @property
  def description(self) -> str:
    if corp_overlay.is_external_mode():
      return (
          "Stateful 12-tool Autodesk CAD/BIM adapter bridging Autodesk Fusion"
          " local MCP on Windows and macOS (`127.0.0.1:27182/mcp`), Autodesk"
          " Inventor Professional STA COM (`Inventor.Application`), AutoCAD &"
          " Verticals (`accoreconsole.exe` / live COM), Revit/BIM discovery,"
          " and Autodesk's public Product Help MCP."
      )
    host_label = self._config.windows_host or "your Windows Cloudtop"
    return (
        "Stateful 12-tool Autodesk CAD/BIM adapter bridging Autodesk Fusion"
        " built-in MCP (`127.0.0.1:27182/mcp`, Win & macOS), Autodesk Inventor"
        " Professional STA COM (`Inventor.Application`), AutoCAD &"
        " Verticals (`accoreconsole.exe` / live COM), Revit/DWG TrueView, and"
        f" Autodesk Product Help MCP on {host_label}."
    )

  def _load_tools_module(
      self, explicit_path: str = "", force_reload: bool = False
  ) -> tuple[Any, str]:
    return load_autodesk_stateful_tools_module(
        explicit_path, force_reload=force_reload
    )

  def _lock_dir_for_backend(self, backend: str) -> str:
    return XBOX_LOCK_DIR if backend == "xbox" else CLOUDTOP_LOCK_DIR

  def _probe_single_port_health(
      self, port: int, timeout_s: float = 1.5
  ) -> dict[str, Any]:
    return _http_get_health(port, timeout_s=timeout_s)

  def _ensure_port_forwards(
      self,
      cfg: windows_bootstrap.GemCadConfig,
      local_ports: Sequence[int],
  ) -> dict[str, Any]:
    return _ensure_ssh_port_forwards(cfg, local_ports, REMOTE_BASE_PORT)

  def _effective_fusion_mcp_url(self) -> str:
    """Returns explicit or locally discovered Fusion MCP endpoint URL."""
    if self._fusion_mcp_url:
      return self._fusion_mcp_url
    discover_fn = getattr(self._mod, "discover_local_fusion_mcp_port", None)
    if callable(discover_fn):
      try:
        port = int(discover_fn())
        if port > 0:
          return f"http://127.0.0.1:{port}/mcp"
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    return f"http://127.0.0.1:{FUSION_MCP_DEFAULT_PORT}/mcp"

  def _extra_session_init_kwargs(self) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if self._fusion_mcp_url:
      kwargs["fusion_mcp_url"] = self._fusion_mcp_url
    if self._help_mcp_url:
      kwargs["help_mcp_url"] = self._help_mcp_url
    return kwargs

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes an `autodesk_*` tool for `conversation_id`."""
    ownership_err = self._check_tool_ownership(tool_name)
    if ownership_err is not None:
      return ownership_err

    if tool_name == "autodesk_execute_autocad_script":
      scr_issues: list[dict[str, Any]] = []
      if not bool(arguments.get("skip_preflight_lint", False)):
        scr_src = str(arguments.get("script_commands") or "")
        scr_issues = script_preflight.check_autocad_script_preflight(scr_src)
      preflight_res = self._finish_script_preflight(
          conversation_id=conversation_id,
          tool_name=tool_name,
          target_label="AutoCAD script",
          arguments=arguments,
          issues=scr_issues,
      )
      if preflight_res is not None:
        return preflight_res

    if tool_name in (
        "autodesk_execute_fusion_mcp",
        "autodesk_execute_inventor_com",
    ):
      action_low = str(arguments.get("action") or "").strip().lower()
      if tool_name == "autodesk_execute_inventor_com" or action_low in (
          "",
          "execute_python",
      ):
        code_src = registry.extract_code_argument(arguments)
        target_kind = (
            "inventor"
            if tool_name == "autodesk_execute_inventor_com"
            else "fusion_mcp"
        )
        existing_sess = self._sessions.get(conversation_id)
        eff_backend = self._effective_backend(conversation_id)
        shared_issues: list[dict[str, Any]] = []
        if not bool(arguments.get("skip_preflight_lint", False)):
          preflight_fn = getattr(self._mod, "preflight_autodesk_python", None)
          if callable(preflight_fn):
            protect_live = True
            if existing_sess is not None:
              protect_live = bool(
                  getattr(existing_sess.session, "protect_user_session", True)
              )
            pre_err = preflight_fn(
                code_src,
                target=target_kind,
                protect_user_session=(
                    target_kind == "inventor" and protect_live
                ),
            )
            if pre_err is not None:
              return self._tag_result_metadata(pre_err, eff_backend)
          shared_issues = script_preflight.check_python_script_preflight(
              code_src,
              filename=f"<{target_kind}>",
              check_unimported_stdlib=False,
              check_unbound_local=True,
              check_py311_fstring_backslash=True,
          )
        preflight_res = self._finish_script_preflight(
            conversation_id=conversation_id,
            tool_name=tool_name,
            target_label=f"Autodesk {target_kind}",
            arguments=arguments,
            issues=shared_issues,
        )
        if preflight_res is not None:
          return preflight_res

    managed = self._get_or_create_session(conversation_id)
    if managed.backend == "cloudtop" and self._explicit_cloudtop_ports is None:
      managed.session.worker_ports = self.active_cloudtop_ports
      if not self._explicit_fusion_mcp_url:
        fusion_ports = gemcad_uplink.resolve_linux_service_ports(
            "fusion_mcp", ()
        )
        if fusion_ports:
          managed.session.fusion_mcp_url = f"http://127.0.0.1:{fusion_ports[0]}"
    ssh_fwd_res: dict[str, Any] | None = None
    is_public_help_call = _is_public_help_mcp_call(tool_name, arguments)
    if (
        managed.backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
        and not self._config.is_local_windows
        and self._config.windows_host
        and not is_public_help_call
    ):
      ssh_fwd_res = _ensure_ssh_port_forwards(
          self._config, self.active_cloudtop_ports, REMOTE_BASE_PORT
      )
      if tool_name not in (
          "autodesk_list_windows_sessions_and_projects",
          "autodesk_session_info",
          "autodesk_entitlement_audit",
          "autodesk_execute_fusion_mcp",
      ) and not bool(arguments.get("wait_if_busy", False)):
        adsk_healths: list[dict[str, Any]] = []
        for p in self.active_cloudtop_ports:
          h = _http_get_health(int(p), timeout_s=0.6)
          if h.get("status") == "ok":
            adsk_healths.append(h)
        if adsk_healths and all(
            bool(h.get("busy", False)) or bool(h.get("warming_up", False))
            for h in adsk_healths
        ):
          all_warming = all(
              bool(h.get("warming_up", False)) for h in adsk_healths
          )
          return {
              "status": "session_busy",
              "ok": True,
              "busy": True,
              "busy_reason": (
                  "autodesk_worker_warming_up"
                  if all_warming
                  else "autodesk_worker_busy"
              ),
              "wait_for_user": False,
              "recommended_poll_after_s": 5 if all_warming else 8,
              "tool": tool_name,
              "gemcad_adapter": self.name,
              "gemcad_backend": managed.backend,
              "windows_host": self._config.windows_host,
              "message": (
                  "All reachable Autodesk worker(s) on"
                  f" {self._config.windows_host or 'Windows'} are currently"
                  + (
                      " warming up."
                      if all_warming
                      else " busy executing another CAD operation."
                  )
                  + " Retry in a few seconds (or pass `wait_if_busy=True` to"
                  " wait)."
              ),
          }

    method, kwargs = self._prepare_tool_invocation(
        managed, tool_name, arguments
    )
    try:
      result = self._dispatch_tool_call(managed, tool_name, method, kwargs)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return self._error_result(managed.backend, str(exc))
    if isinstance(result, dict):
      local_bins = result.get("local_windows_binaries")
      has_local_bins = (
          any(bool(v) for v in local_bins.values())
          if isinstance(local_bins, Mapping)
          else bool(local_bins)
      )
      if (
          tool_name == "autodesk_list_windows_sessions_and_projects"
          and managed.backend == "cloudtop"
          and not self._config.is_local_windows
          and sys.platform != "darwin"
          and self._config.windows_host
          and not result.get("fusion_mcp_online")
          and not result.get("windows_worker")
          and not has_local_bins
      ):
        uplink_state = gemcad_uplink.get_active_uplink_state(
            require_connected_client=True, verify_http=True
        )
        uplink_active = _uplink_matches_windows_host(
            uplink_state, self._config.windows_host
        )
        ssh_forwarded = bool(
            isinstance(ssh_fwd_res, Mapping) and ssh_fwd_res.get("forwarded")
        )
        tun_payload: dict[str, Any] = (
            dict(ssh_fwd_res) if isinstance(ssh_fwd_res, Mapping) else {}
        )
        if (
            not uplink_active
            and not ssh_forwarded
            and self._explicit_cloudtop_ports is None
            and not tun_payload.get("errors")
            and not tun_payload.get("needs_linux_cert")
            and not tun_payload.get("needs_ssh_auth")
        ):
          if corp_overlay.is_external_mode():
            tun_diag = self.transport_backend.ensure_tunnel(
                self._config, adapter=self.name
            )
          else:
            tun_diag = windows_bootstrap.ensure_ssh_tunnel(
                self._config, try_open_master=False, adapter=self.name
            )
          if isinstance(tun_diag, Mapping):
            if tun_diag.get("ssh_ready") and bool(
                tun_diag.get("forwarded_ports")
            ):
              ssh_forwarded = True
            else:
              tun_payload.update(tun_diag)
              if tun_diag.get("ssh_ready") and not tun_payload.get("errors"):
                tun_payload["errors"] = [
                    "SSH host is reachable, but local port forwarding for"
                    " Autodesk worker/Fusion MCP ports failed."
                ]
        if uplink_active or ssh_forwarded:
          if uplink_active:
            result["uplink_connected"] = True
          if ssh_forwarded:
            result["ssh_forwarded"] = True
          result["autodesk_worker_online"] = False
          result["message"] = (
              f"Connected to {self._config.windows_host}, but no Autodesk "
              "worker daemon or Fusion MCP session is currently reachable."
          )
        else:
          tun_errors = [
              str(err)
              for err in tun_payload.get("errors") or ()
              if str(err or "").strip()
          ]
          last_error = (
              "; ".join(tun_errors)
              or str(tun_payload.get("error") or "")
              or (
                  "SSH port-forward timed out"
                  if tun_payload.get("timed_out")
                  else str(tun_payload.get("reason") or "")
              )
          )
          reconnect_payload = self._build_needs_ssh_reconnect_payload(
              managed.backend,
              tun=tun_payload or None,
              last_error=last_error,
          )
          result.update(reconnect_payload)
          result["ok"] = False
    return self._finalize_tool_result(managed, result)

  def _extra_setup_fields(self) -> dict[str, Any]:
    eff_url = self._effective_fusion_mcp_url()
    if corp_overlay.is_external_mode():
      return {
          "fusion_mcp_url": eff_url,
          "host_platform": sys.platform,
      }
    return {
        "windows_provisioner_script": self.suite_config.provisioner_script,
        "license_servers": {
            "adskflex_license_file": getattr(
                self._mod, "UNIFIED_ADSKFLEX_LICENSE_FILE", ""
            ),
            "fusion_mcp_url": eff_url,
        },
    }

  def _extra_pool_slot_fields(
      self, health: Mapping[str, Any]
  ) -> dict[str, Any]:
    return {
        "inventor_installed": bool(health.get("inventor_installed", False)),
        "autocad_installed": bool(health.get("autocad_installed", False)),
        "autocad_lt_installed": bool(health.get("autocad_lt_installed", False)),
        "civil3d_installed": bool(health.get("civil3d_installed", False)),
        "fusion_installed": bool(health.get("fusion_installed", False)),
        "revit_installed": bool(health.get("revit_installed", False)),
        "navisworks_installed": bool(health.get("navisworks_installed", False)),
        "dwg_trueview_installed": bool(
            health.get("dwg_trueview_installed", False)
        ),
        "vault_installed": bool(health.get("vault_installed", False)),
        "fusion_mcp_listening_27182": bool(
            health.get("fusion_mcp_listening_27182", False)
        ),
    }

  def _extra_lease_summary_fields(self, session: Any) -> dict[str, Any]:
    return {
        "active_model_path": getattr(session, "_active_model_path", ""),
    }

  def _extra_status_fields(self) -> dict[str, Any]:
    return {"fusion_mcp_url": self._effective_fusion_mcp_url()}

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
  ) -> dict[str, Any]:
    """Extracts active Autodesk parameters and B-Rep metrics for model DB."""
    del detail_level, component_filter, max_faces
    managed = self._get_or_create_session(conversation_id)
    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    with adapter_transport.session_in_flight(managed):
      kernel_client = getattr(managed, "kernel_client", None)
      if kernel_client is not None:
        kernel_client.prepare_lease()
      return managed.session.autodesk_inspect_brep_and_dfm()
