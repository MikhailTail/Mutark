"""Dassault CATIA V5 & 3DEXPERIENCE 2026x 6-tool thin adapter for GemCAD.

Dynamically wraps `tool_harness/catia_stateful_tools.py` so interactive
Antigravity sessions and headless evaluations share the 6-tool stateful CATIA
bridge (`catia_session_info`, `catia_entitlement_audit`,
`catia_list_windows_sessions_and_projects`, `catia_attach_or_open_project`,
`catia_execute_automation`, `catia_inspect_and_export`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import pathlib
import subprocess
from typing import Any
import urllib.request

import adapter_protocol
import adapter_transport
import registry
import windows_bootstrap
from cad_checks import script_preflight

CLOUDTOP_PORTS: tuple[int, ...] = (19850, 19851, 19852, 19853)
REMOTE_BASE_PORT = 9850
CLOUDTOP_LOCK_DIR = adapter_transport.pool_lock_dir("catia", "cloudtop")
XBOX_PORTS: tuple[int, ...] = (29850, 29851, 29852, 29853)
XBOX_LOCK_DIR = adapter_transport.pool_lock_dir("catia", "xbox")
DEFAULT_IDLE_RELEASE_S = 600.0

CATIA_TOOL_NAMES: tuple[str, ...] = (
    "catia_session_info",
    "catia_entitlement_audit",
    "catia_list_windows_sessions_and_projects",
    "catia_attach_or_open_project",
    "catia_execute_automation",
    "catia_inspect_and_export",
)

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_health(port: int, timeout_s: float = 1.0) -> dict[str, Any]:
  """Queries loopback CATIA worker `/health` directly with TCP fast-fail."""
  return adapter_transport.http_get_health(
      port,
      timeout_s=timeout_s,
      opener=_LOOPBACK_OPENER,
      tcp_connect_timeout_s=0.35,
      auth_env_keys=(
          "GEMCAD_CATIA_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
  )


def _ensure_ssh_port_forwards(
    cfg: windows_bootstrap.GemCadConfig,
    local_ports: Sequence[int],
    remote_base_port: int = REMOTE_BASE_PORT,
) -> dict[str, Any]:
  """Forwards CATIA worker ports over GemCAD SSH ControlMaster."""
  return adapter_transport.ensure_ssh_port_forwards(
      cfg,
      local_ports,
      remote_base_port,
      timeout_s=4.0,
      fail_fast_on_socket_err=True,
      run_fn=subprocess.run,
  )


def discover_catia_stateful_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates `catia_stateful_tools.py` across workspace, depot, and runtime.

  Args:
    explicit_path: Optional explicit filesystem path override.

  Returns:
    Resolved `pathlib.Path` when found, or `None` if unavailable.
  """
  return adapter_transport.discover_stateful_tools_path(
      "catia_stateful_tools.py",
      env_var="GEMCAD_CATIA_TOOLS_PATH",
      explicit_path=explicit_path,
      caller_file=__file__,
  )


def load_catia_stateful_tools_module(
    explicit_path: str = "",
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads `catia_stateful_tools` via Google3 runfiles or standalone file."""
  return adapter_transport.load_stateful_tools_module(
      "catia_stateful_tools",
      discover_fn=discover_catia_stateful_tools_path,
      logger_name="gemcad.catia",
      explicit_path=explicit_path,
      force_reload=force_reload,
  )


class CatiaAdapter(adapter_transport.WindowsPoolAdapterBase):
  """GemCAD `EngineeringAdapter` for Dassault CATIA V5 / 3DEXPERIENCE 2026x."""

  _SUITE_CONFIG = adapter_protocol.SuiteConfig(
      suite_name="catia",
      display_name="Dassault CATIA V5 / 3DEXPERIENCE",
      backend_env_var="GEMCAD_CATIA_BACKEND",
      cloudtop_ports=CLOUDTOP_PORTS,
      remote_base_port=REMOTE_BASE_PORT,
      xbox_ports=XBOX_PORTS,
      health_probe_timeout_s=3.0,
      session_class_attr="CatiaStatefulSession",
      daemon_py_attr="CATIA_WINDOWS_WORKER_DAEMON_PY",
      daemon_version_attr="CATIA_DAEMON_VERSION",
      sync_windows_host_on_session=False,
      rebind_sessions_on_reload=False,
      slot_include_installed=False,
      slot_include_bridge_only=False,
      setup_early_return_on_needs_windows_host=False,
      use_static_composition=True,
  )

  def __init__(
      self,
      *,
      catia_tools_path: str = "",
      config_path: str = "",
      cloudtop_ports: Sequence[int] | None = None,
      xbox_ports: Sequence[int] = XBOX_PORTS,
      default_backend: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    """Initializes the CATIA V5 / 3DEXPERIENCE adapter."""
    super().__init__(
        tools_path=catia_tools_path,
        config_path=config_path,
        cloudtop_ports=cloudtop_ports,
        xbox_ports=xbox_ports,
        default_backend=default_backend,
        idle_release_s=idle_release_s,
        scratch_root_override=scratch_root_override,
    )

  @property
  def description(self) -> str:
    """One-line summary of the CATIA adapter."""
    host_label = self._config.windows_host or "your Windows Cloudtop"
    return (
        "Thin 6-tool stateful STA COM bridge for Dassault CATIA V5"
        " (`CNEXT.exe`) and 3DEXPERIENCE / CATIA 2026x (`3DEXPERIENCE.exe`,"
        " `CATIA.Application` / `INFITF`) with non-destructive live attach,"
        f" working-copy isolation, and STEP/STL/3DXML export on {host_label}."
    )

  def _load_tools_module(
      self, explicit_path: str = "", force_reload: bool = False
  ) -> tuple[Any, str]:
    return load_catia_stateful_tools_module(
        explicit_path, force_reload=force_reload
    )

  def _lock_dir_for_backend(self, backend: str) -> str:
    return XBOX_LOCK_DIR if backend == "xbox" else CLOUDTOP_LOCK_DIR

  def _probe_single_port_health(
      self, port: int, timeout_s: float = 1.0
  ) -> dict[str, Any]:
    return _http_get_health(port, timeout_s=timeout_s)

  def _ensure_port_forwards(
      self,
      cfg: windows_bootstrap.GemCadConfig,
      local_ports: Sequence[int],
  ) -> dict[str, Any]:
    return _ensure_ssh_port_forwards(cfg, local_ports, REMOTE_BASE_PORT)

  def _extra_session_init_kwargs(self) -> dict[str, Any]:
    return {
        "windows_host": self._config.windows_host,
        "is_local_windows": self._config.is_local_windows,
    }

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes a `catia_*` tool for `conversation_id`."""
    ownership_err = self._check_tool_ownership(tool_name)
    if ownership_err is not None:
      return ownership_err

    if tool_name == "catia_execute_automation":
      code_src = registry.extract_code_argument(arguments)
      lang = str(arguments.get("language") or "python").strip().lower()
      existing_sess = self._sessions.get(conversation_id)
      eff_backend = self._effective_backend(conversation_id)
      analysis_hints: list[str] = []
      analyze_fn = getattr(self._mod, "analyze_catia_automation_hints", None)
      if callable(analyze_fn):
        protect = (
            bool(getattr(existing_sess.session, "protect_user_session", True))
            if existing_sess is not None
            else True
        )
        analysis = analyze_fn(
            code_src,
            language=lang,
            protect_user_session=protect,
        )
        analysis_hints = list(analysis.get("hints") or [])
        if analysis.get("syntax_error"):
          return self._tag_result_metadata(
              {
                  "status": "error",
                  "ok": False,
                  "preflight_lint_failed": True,
                  "error_code": "syntax_error",
                  "error": analysis["syntax_error"],
                  "hints": analysis_hints,
              },
              eff_backend,
          )
        if analysis.get("blocked_reason"):
          return self._tag_result_metadata(
              {
                  "status": "blocked_user_session_guard",
                  "ok": False,
                  "error": analysis["blocked_reason"],
                  "hints": analysis_hints,
              },
              eff_backend,
          )
      shared_issues: list[dict[str, Any]] = []
      if lang == "python" and not bool(
          arguments.get("skip_preflight_lint", False)
      ):
        shared_issues = script_preflight.check_python_script_preflight(
            code_src,
            filename="<catia_exec>",
            known_globals=script_preflight.CATIA_PRELUDE_GLOBALS,
            check_undefined_names=False,
            check_unimported_stdlib=True,
            preimported_stdlib=(),
            check_unbound_local=True,
            check_py311_fstring_backslash=True,
        )
      preflight_res = self._finish_script_preflight(
          conversation_id=conversation_id,
          tool_name=tool_name,
          target_label="CATIA",
          arguments=arguments,
          issues=shared_issues,
          hints=analysis_hints,
      )
      if preflight_res is not None:
        return preflight_res

    managed = self._get_or_create_session(conversation_id)
    if managed.backend == "cloudtop" and self._explicit_cloudtop_ports is None:
      force_deploy = bool(
          arguments.get("force_deploy", False)
          or arguments.get("force_deploy_pool", False)
      )
      preflight_err = self._ensure_cloudtop_worker_ready(
          managed,
          force_deploy=force_deploy,
          allow_leased_fast_path=True,
      )
      if preflight_err is not None:
        return preflight_err
    managed.session.windows_host = self._config.windows_host
    managed.session.is_local_windows = self._config.is_local_windows
    if managed.backend == "cloudtop" and self._explicit_cloudtop_ports is None:
      managed.session.worker_ports = self.active_cloudtop_ports
    if (
        managed.backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
        and not self._config.is_local_windows
        and self._config.windows_host
    ):
      _ensure_ssh_port_forwards(
          self._config, self.active_cloudtop_ports, REMOTE_BASE_PORT
      )

    method, kwargs = self._prepare_tool_invocation(
        managed, tool_name, arguments
    )
    try:
      kernel_client = getattr(managed, "kernel_client", None)
      if kernel_client is not None:
        kernel_client.prepare_lease()
      result = self._dispatch_tool_call(managed, tool_name, method, kwargs)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return self._error_result(managed.backend, str(exc))
    return self._finalize_tool_result(managed, result)

  def _extra_pool_slot_fields(
      self, health: Mapping[str, Any]
  ) -> dict[str, Any]:
    return {
        "daemon_version": str(health.get("daemon_version") or ""),
        "catia_v5_installed": bool(health.get("catia_v5_installed", False)),
        "catia_3dx_installed": bool(health.get("catia_3dx_installed", False)),
        "com_registered": bool(health.get("com_registered", False)),
        "catia_pid": int(health.get("catia_pid", 0) or 0),
        "active_document_name": str(health.get("active_document_name") or ""),
        "protect_user_session": bool(health.get("protect_user_session", False)),
    }

  def _extra_lease_summary_fields(self, session: Any) -> dict[str, Any]:
    return {
        "active_mode": getattr(session, "active_mode", "idle"),
        "active_document_path": getattr(session, "active_document_path", ""),
    }

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
  ) -> dict[str, Any]:
    """Extracts active CATIA part/product tree and metrics for `model_db`."""
    del detail_level, component_filter, max_faces
    managed = self._get_or_create_session(conversation_id)
    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    with adapter_transport.session_in_flight(managed):
      kernel_client = getattr(managed, "kernel_client", None)
      if kernel_client is not None:
        kernel_client.prepare_lease()
      raw = managed.session.catia_inspect_and_export()
    if not isinstance(raw, Mapping) or raw.get("status") != "ok":
      return dict(raw) if isinstance(raw, Mapping) else {"status": "error"}

    doc_path = str(raw.get("doc_path") or raw.get("doc_name") or "").strip()
    doc_type = str(raw.get("doc_type") or "part").strip()
    raw_mass = raw.get("mass_properties")
    mass_props: Mapping[str, Any] = (
        raw_mass if isinstance(raw_mass, Mapping) else {}
    )
    raw_cog = mass_props.get("cog_mm")
    cog_mm = (
        raw_cog
        if isinstance(raw_cog, (list, tuple)) and len(raw_cog) == 3
        else None
    )
    bbox = raw.get("bounding_box_mm")
    raw_bodies = raw.get("bodies") or ()
    bodies_out: list[dict[str, Any]] = []
    for idx, body in enumerate(raw_bodies):
      if not isinstance(body, Mapping):
        continue
      entry = dict(body)
      entry.setdefault("body_id", f"catia_body_{idx}")
      entry.setdefault("is_solid", True)
      entry.setdefault("coord_frame", "part_local")
      if idx == 0:
        if (
            entry.get("volume_mm3") is None
            and mass_props.get("volume_mm3") is not None
        ):
          entry["volume_mm3"] = mass_props.get("volume_mm3")
        if (
            entry.get("area_mm2") is None
            and mass_props.get("area_mm2") is not None
        ):
          entry["area_mm2"] = mass_props.get("area_mm2")
        if entry.get("mass_g") is None and mass_props.get("mass_g") is not None:
          entry["mass_g"] = mass_props.get("mass_g")
        if cog_mm is not None and entry.get("centroid_x") is None:
          entry["centroid_x"] = cog_mm[0]
          entry["centroid_y"] = cog_mm[1]
          entry["centroid_z"] = cog_mm[2]
        if entry.get("bounding_box_mm") is None and bbox is not None:
          entry["bounding_box_mm"] = bbox
      bodies_out.append(entry)

    if not bodies_out and (mass_props or bbox is not None):
      fallback_body: dict[str, Any] = {
          "body_id": "catia_active_body",
          "name": str(raw.get("doc_name") or "CatiaBody"),
          "is_solid": True,
          "coord_frame": "part_local",
          "volume_mm3": mass_props.get("volume_mm3"),
          "area_mm2": mass_props.get("area_mm2"),
          "mass_g": mass_props.get("mass_g"),
          "bounding_box_mm": bbox,
      }
      if cog_mm is not None:
        fallback_body["centroid_x"] = cog_mm[0]
        fallback_body["centroid_y"] = cog_mm[1]
        fallback_body["centroid_z"] = cog_mm[2]
      bodies_out.append(fallback_body)

    return {
        "status": "ok",
        "doc_path": doc_path,
        "doc_type": doc_type,
        "domain": "mcad",
        "units": str(raw.get("units") or "mm"),
        "coord_frame": "world_asm" if doc_type == "assembly" else "part_local",
        "detail_level": "summary",
        "components": list(raw.get("components") or ()),
        "bodies": bodies_out,
        "features": list(raw.get("features") or ()),
        "parameters": list(raw.get("parameters") or ()),
        "native_metadata": {
            "source_tool": "catia_inspect_and_export",
            "doc_name": str(raw.get("doc_name") or ""),
            "mass_properties": dict(mass_props),
        },
    }
