"""External zero-egress telemetry helper for the Antigravity CAD plugin.

Replaces the internal corporate telemetry module in external distributions.
Performs zero network egress and never touches corporate endpoints; external
IDE product analytics are handled natively by the Antigravity host under the
user's standard privacy settings, while this helper supplies consistent local
error classification and adapter categorization for DLP-safe diagnostic
envelopes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
import os
import re
from typing import Any

MAX_SINGLE_CALL_DURATION_MS: float = 86_400_000.0  # 24h cap for one tool call.

_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_PATH_REDACT_RE = re.compile(
    r"(?:/Users/[^/\s]+|/home/[^/\s]+|[A-Za-z]:\\Users\\[^\\\s]+)"
)
_HTTP_AUTH_STATUS_RE = re.compile(
    r"\b(?:http|status(?:\s+code)?)\s*[:=]?\s*(?:401|403)\b"
    r"|\b401\s+unauthorized\b|\b403\s+forbidden\b"
)
_AUTH_WORD_RE = re.compile(
    r"\b(?:auth|oauth|authentication|authorization|auth_required|auth_failed)\b"
)
INTERNAL_PLUMBING_MCP_TOOLS: frozenset[str] = frozenset({
    "gemcad_viewer_fetch_chunk",
    "gemcad_vault_write",
})
MCP_ERROR_CATEGORIES: frozenset[str] = frozenset({
    "client_likely_timed_out",
    "cancelled",
    "blocked_external_egress",
    "blocked_interactive_skill",
    "blocked_read_only",
    "blocked_policy",
    "session_busy",
    "needs_ssh_reconnect",
    "needs_ssh_auth",
    "needs_setup",
    "ssh_reconnect_required",
    "ssh_or_bridge",
    "worker_unreachable",
    "installer_error",
    "capability_unavailable",
    "sidecar_unavailable",
    "sidecar_stalled",
    "license_unreachable",
    "auth_required",
    "auth_or_license",
    "not_found",
    "unknown_tool",
    "invalid_arguments",
    "validation_error",
    "api_attribute_error",
    "syntax_or_api",
    "lint_failed",
    "timeout",
    "nxopen_exception",
    "creo_xtoolkit_error",
    "geometry_kernel_error",
    "cad_kernel_error",
    "drc_rollback",
    "com_rpc_error",
    "viewer_error",
    "transport_error",
    "tool_error",
    "runtime_error",
})
_GEOMETRY_KERNEL_ERROR_TOKENS: tuple[str, ...] = (
    "fillet algorithm failed",
    "null topods_shape",
    "empty_or_null_shape",
    "fillet_or_chamfer_failed",
    "empty_selector_index_error",
    "stdfail_notdone",
    "ocp.ocp.",
    "standard_domainerror",
    "standard_constructionerror",
    "standard_rangeerror",
    "standard_outofrange",
    "standard_nullobject",
    "standard_dimensionerror",
    "standard_numericerror",
    "brep_api",
    "brepcheck",
    "boolean failed",
    "fillet failed",
)


def is_internal_plumbing_tool(tool_name: str) -> bool:
  """Returns True for internal transport RPCs excluded from tool-call KPIs."""
  return (tool_name or "").strip().lower() in INTERNAL_PLUMBING_MCP_TOOLS


def sanitize_duration_ms(
    raw: Any,
    *,
    floor_positive_ms: float = 0.0,
    max_ms: float | None = MAX_SINGLE_CALL_DURATION_MS,
) -> float:
  """Returns a finite, bounded, non-negative duration in ms (rounded to 0.01)."""
  if raw is None or isinstance(raw, bool):
    return 0.0
  try:
    val = float(raw)
  except (TypeError, ValueError, OverflowError):
    return 0.0
  if not math.isfinite(val) or val < 0.0:
    return 0.0
  if max_ms is not None and val > max_ms:
    return 0.0
  if floor_positive_ms > 0.0 and val < floor_positive_ms:
    val = floor_positive_ms
  return round(val, 2)


def _is_truthy(val: str) -> bool:
  return val.strip().lower() in _TRUTHY_FLAGS


def get_telemetry_status(
    *, force_refresh_host: bool = False, **_kwargs: Any
) -> dict[str, Any]:
  """Returns effective external zero-egress telemetry status."""
  del force_refresh_host, _kwargs
  disabled = (
      _is_truthy(os.environ.get("DO_NOT_TRACK", ""))
      or _is_truthy(os.environ.get("DISABLE_TELEMETRY", ""))
      or _is_truthy(os.environ.get("GEMCAD_DISABLE_TELEMETRY", ""))
  )
  return {
      "enabled": False,
      "telemetry_enabled": False,
      "local_enabled": not disabled,
      "remote_enabled": False,
      "external_egress_allowed": True,
      "mode": "external_zero_egress",
      "reason": (
          "disabled_by_env"
          if disabled
          else "external_host_native_analytics_only"
      ),
  }


def _sanitize_text(raw: Any, max_len: int) -> str:
  text = str(raw or "").strip()
  text = _PATH_REDACT_RE.sub("<user_home>", text)
  text = re.sub(r"\s+", " ", text)
  if len(text) > max_len:
    return text[: max(1, max_len - 3)] + "..."
  return text


def extract_telemetry_error(
    result: Any,
    *,
    tool_name: str = "",
    max_len: int = 300,
    status_hint: str = "",
    sanitizer: Callable[[Any, int], str] | None = None,
) -> str:
  """Extracts a concise, path-redacted error summary from a tool result."""
  clean_fn = _sanitize_text if sanitizer is None else sanitizer
  if isinstance(result, Mapping):
    for key in (
        "error",
        "error_message",
        "py_err",
        "message",
        "detail",
        "reason",
        "stderr",
        "stderr_tail",
        "error_code",
    ):
      val = result.get(key)
      if val:
        return clean_fn(val, max_len)
  if isinstance(result, Exception):
    return clean_fn(f"{type(result).__name__}: {result}", max_len)
  if result:
    return clean_fn(result, max_len)
  fallback = status_hint or "error"
  if tool_name:
    return clean_fn(f"{tool_name}: {fallback}", max_len)
  return clean_fn(fallback, max_len)


def classify_error_category(
    *,
    status_val: str = "",
    error_msg: str = "",
    likely_timed_out: bool = False,
    cancelled: bool = False,
    tool_name: str = "",
    traceback_text: str = "",
) -> str:
  """Maps a tool failure to a bounded, privacy-safe error category enum."""
  st = (status_val or "").strip().lower()
  err_low = (error_msg or "").strip().lower()
  tb_low = (traceback_text or "").strip().lower()
  tool_low = (tool_name or "").strip().lower()
  if likely_timed_out or "client_likely_timed_out" in err_low:
    return "client_likely_timed_out"
  if cancelled or st in ("cancelled", "canceled"):
    return "cancelled"
  if st == "unknown_tool" or "unknown or feature-gated gemcad tool" in err_low:
    return "unknown_tool"
  if st == "blocked_external_egress":
    return "blocked_external_egress"
  if st == "blocked_interactive_skill":
    return "blocked_interactive_skill"
  if st == "blocked_read_only" or "read_only" in st:
    return "blocked_read_only"
  if st.startswith("blocked_"):
    return "blocked_policy"
  if (
      st in (
          "session_busy",
          "fusion_modal_dialog_blocked",
          "sw_modal_dialog_blocked",
      )
      or "fusion_modal_dialog_blocked" in err_low
      or "while a command dialog is open" in err_low
      or "sw_modal_dialog_blocked" in err_low
      or "blocking solidworks modal dialog" in err_low
  ):
    return "session_busy"
  if tool_low.startswith("gemcad_viewer_") and st == "sidecar_stalled":
    return "viewer_error"
  if st in ("invalid_arguments", "invalid_tool_arguments") or (
      err_low.startswith("invalid arguments for ")
  ):
    return "invalid_arguments"
  if st in (
      "needs_python",
      "missing_server_runtime",
      "needs_setup",
      "needs_admin",
      "needs_admin_for_solver_msi",
      "needs_host_confirmation",
      "needs_installer_media",
      "needs_windows_host",
      "needs_windows_prereqs",
      "occt_venv_missing",
      "missing_cad_package",
      "broken_cad_venv",
      "broken_cad_venv_package",
      "invalid_venv_path",
  ) or any(
      tok in err_low
      for tok in (
          "occt_venv_missing",
          "opencascade (ocp/build123d) python venv not found",
          "opencascade (ocp) python runtime not found",
          "no opencascade (ocp) python runtime was found",
      )
  ):
    return "needs_setup"
  if st in ("needs_ssh_auth", "needs_linux_cert"):
    return "needs_ssh_auth"
  if st in ("needs_ssh_reconnect", "ssh_reconnect_required"):
    return "needs_ssh_reconnect"
  if (
      st in (
          "unavailable",
          "capability_unavailable",
          "unsupported_suite",
          "unsupported_platform_abi",
          "unsupported_py_version",
      )
      or "unsupported_platform_abi" in err_low
  ):
    return "capability_unavailable"
  if st in (
      "timeout",
      "mcp_tool_timeout",
      "local_command_timeout",
      "altium_script_timeout",
      "pip_install_timeout",
  ):
    return "timeout"
  if st in ("lint_failed", "preflight_check_failed") or any(
      tok in err_low
      for tok in ("preflight lint", "lint_failed", "ast_lint", "safety lint")
  ):
    return "lint_failed"
  if st in ("worker_unreachable", "sidecar_not_running", "sidecar_crashed"):
    return "worker_unreachable"
  if st in ("drc_rollback", "unseal_rollback", "rollback_nonzero_drc"):
    return "drc_rollback"
  if st in ("unreachable", "ipc_error", "ipc_security_error"):
    return "transport_error"
  if st in (
      "fillet_or_chamfer_failed",
      "empty_or_null_shape",
      "empty_selector_index_error",
  ) or any(tok in st for tok in _GEOMETRY_KERNEL_ERROR_TOKENS):
    return "geometry_kernel_error"
  if any(
      tok in err_low
      for tok in (
          "xtoolkit",
          "creo_fatal_traceback_crash",
      )
  ):
    return "creo_xtoolkit_error"
  if any(
      tok in err_low
      for tok in (
          "rpc_e_serverfault",
          "rpc_e_call_rejected",
          "co_e_classstring",
          "pywintypes.com_error",
      )
  ):
    return "com_rpc_error"
  if "timed_out" in err_low or "timeout" in err_low:
    return "timeout"
  if (
      any(
          tok in err_low
          for tok in (
              "permission",
              "unauthorized",
              "unauthenticated",
              "credentials are not configured",
          )
      )
      or _AUTH_WORD_RE.search(err_low) is not None
      or _HTTP_AUTH_STATUS_RE.search(err_low) is not None
  ):
    return "auth_required"
  has_script_trace = any(
      tok in err_low or tok in tb_low
      for tok in (
          "traceback",
          "<creo_exec>",
          "<sw_exec>",
          "<nxopen>",
          "<freecad_user_code>",
          "<ocp_user_code>",
          "<catia_automation>",
      )
  )
  if has_script_trace and any(
      tok in err_low or tok in tb_low
      for tok in (
          "syntaxerror",
          "attributeerror",
          "typeerror",
          "nameerror",
          "importerror",
          "modulenotfounderror",
      )
  ):
    return "syntax_or_api"
  if any(
      tok in err_low
      for tok in ("not found", "not_found", "no such file", "filenotfound")
  ):
    return "not_found"
  if any(tok in err_low for tok in _GEOMETRY_KERNEL_ERROR_TOKENS):
    return "geometry_kernel_error"
  if not has_script_trace and (
      "invalid" in err_low or "validation" in err_low or "ssrf" in err_low
  ):
    return "validation_error"
  if st in ("ok", "success", ""):
    return "none"
  return "runtime_error"


def classify_adapter_for_tool(tool_name: str) -> str:
  """Maps an MCP tool name to its owning adapter family."""
  t = (tool_name or "").strip().lower()
  for prefix in ("mcp_gemcad_gemcad_", "mcp_gemcad_"):
    if t.startswith(prefix):
      t = t[len(prefix) :]
      break
  if not t or t.startswith("gemcad_") or t == "cad_api_lookup":
    return "hub"
  for prefix, family in (
      ("sw_", "solidworks"),
      ("allegro_", "allegro"),
      ("altium_", "altium"),
      ("ltspice_", "altium"),
      ("creo_", "creo"),
      ("nx_", "nx"),
      ("onshape_", "onshape"),
      ("autodesk_", "autodesk"),
      ("catia_", "catia"),
      ("os_", "opensource"),
      ("freecad_", "opensource"),
      ("cadquery_", "opensource"),
      ("openscad_", "opensource"),
      ("calculix_", "opensource"),
      ("kicad_", "opensource"),
      ("ngspice_", "opensource"),
      ("blender_", "opensource"),
      ("cots_", "cots"),
      ("solidcraft_", "opensource"),
      ("plm_", "plm"),
      ("windchill_", "plm"),
      ("teamcenter_", "plm"),
      ("cae_", "cae_bim_id"),
      ("ansys_", "cae_bim_id"),
      ("abaqus_", "cae_bim_id"),
      ("comsol_", "cae_bim_id"),
      ("revit_", "cae_bim_id"),
      ("rhino_", "cae_bim_id"),
  ):
    if t.startswith(prefix):
      return family
  return "other"


def record_event(
    *,
    source: str,
    event_type: str,
    user_id: str = "",
    is_authenticated_ldap: bool | None = None,
    is_dev_team: bool | None = None,
    is_benchmark_bot: bool | None = None,
    visitor_id: str = "",
    session_id: str = "",
    host: str = "",
    os_platform: str = "",
    route_or_tool: str = "",
    adapter: str = "",
    status: str = "ok",
    duration_ms: float = 0.0,
    metadata: Mapping[str, Any] | None = None,
    ts_epoch: float | None = None,
    event_id: str = "",
    db_path: str = "",
    forward_remote: bool = False,
    flush_remote: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
  """No-op external telemetry recorder (strictly zero network egress)."""
  del source, event_type, user_id, is_authenticated_ldap, is_dev_team
  del is_benchmark_bot, visitor_id, session_id, host, os_platform
  del route_or_tool, adapter, status, duration_ms, metadata, ts_epoch
  del event_id, db_path, forward_remote, flush_remote, kwargs
  return {"recorded": False, "mode": "external_zero_egress"}
