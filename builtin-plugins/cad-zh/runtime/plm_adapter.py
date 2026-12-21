"""External-safe generic REST PLM adapter for Antigravity CAD & Simulation.

Provides read-only PLM search, BOM, and status across user-configured PTC
Windchill OData, Arena PLM REST, and Siemens Teamcenter Active Workspace REST
endpoints (backed by `connector_engine` / OS keychain credentials) with zero
corporate-specific endpoints or binaries.
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
import dataclasses
import os
from typing import Any


@dataclasses.dataclass(frozen=True)
class PlmEndpointConfig:
  """Normalized PLM REST endpoint configuration."""

  system: str
  base_url: str
  auth_mode: str = "bearer"
  configured: bool = False
  transport: str = "https_rest"

  def to_dict(self) -> dict[str, Any]:
    return dataclasses.asdict(self)


def discover_plm_endpoints() -> dict[str, PlmEndpointConfig]:
  """Discovers user-configured external PLM REST endpoints from environment."""
  windchill_url = os.environ.get("GEMCAD_WINDCHILL_URL", "").strip()
  arena_url = os.environ.get(
      "GEMCAD_ARENA_URL", "https://api.arenasolutions.com/v1"
  ).strip()
  arena_configured = bool(
      os.environ.get("GEMCAD_ARENA_EMAIL")
      or os.environ.get("GEMCAD_ARENA_TOKEN")
      or os.environ.get("ARENA_SESSION_ID")
  )
  teamcenter_url = os.environ.get("GEMCAD_TEAMCENTER_URL", "").strip()
  return {
      "windchill": PlmEndpointConfig(
          system="windchill",
          base_url=windchill_url,
          auth_mode="basic_or_oauth",
          configured=bool(windchill_url),
      ),
      "arena": PlmEndpointConfig(
          system="arena",
          base_url=arena_url,
          auth_mode="arena_session_id",
          configured=arena_configured,
      ),
      "teamcenter": PlmEndpointConfig(
          system="teamcenter",
          base_url=teamcenter_url,
          auth_mode="bearer",
          configured=bool(teamcenter_url),
      ),
  }


_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    {
        "name": "plm_status_and_entitlements",
        "description": (
            "Inspects configured Windchill OData, Arena PLM, and Teamcenter"
            " Active Workspace REST endpoints and connector credentials."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "probe_live": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "windchill_search_parts_and_docs",
        "description": (
            "Searches a user-configured PTC Windchill OData REST server"
            " for parts and CAD documents."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "windchill_get_bom_and_where_used",
        "description": (
            "Queries multi-level BOM or where-used structures on a"
            " user-configured PTC Windchill OData REST server."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "part_number": {"type": "string"},
            },
            "required": ["part_number"],
        },
    },
    {
        "name": "windchill_download_cad_and_drawings",
        "description": (
            "Downloads neutral STEP/PDF representations from a"
            " user-configured Windchill REST endpoint."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "part_number": {"type": "string"},
                "output_dir": {"type": "string", "default": ""},
            },
            "required": ["part_number"],
        },
    },
    {
        "name": "teamcenter_search_and_bom",
        "description": (
            "Searches items and BOMs on a user-configured Siemens"
            " Teamcenter Active Workspace REST endpoint."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["query"],
        },
    },
)

_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in _TOOL_SCHEMAS)


class PlmAdapter:
  """External-clean read-only PLM adapter using standard REST connectors.

  Structurally implements `registry.EngineeringAdapter`. It deliberately does
  not subclass that `typing.Protocol`: doing so silently inherits the `...`
  stub bodies (which return `None`) for any member left unimplemented.
  """

  name = "plm"
  display_name = "Enterprise PLM (Windchill / Arena / Teamcenter REST)"
  category = "plm"
  description = (
      "Read-only Enterprise PLM search, BOM, and status adapter for"
      " user-configured PTC Windchill OData, Arena PLM, and Siemens Teamcenter"
      " Active Workspace REST endpoints."
  )

  def __init__(self, *, scratch_root_override: str | None = None) -> None:
    self._scratch_root = scratch_root_override or ""

  def list_tools(self) -> list[dict[str, Any]]:
    return [copy.deepcopy(schema) for schema in _TOOL_SCHEMAS]

  def owns_tool(self, tool_name: str) -> bool:
    return tool_name in _TOOL_NAMES

  def status(
      self, conversation_id: str = "default", probe_workers: bool = True
  ) -> dict[str, Any]:
    """Reports which PLM REST endpoints are configured in the environment."""
    del conversation_id, probe_workers
    eps = discover_plm_endpoints()
    configured = [k for k, v in eps.items() if v.configured]
    if configured:
      remediation = ""
    else:
      remediation = (
          "Configure Windchill, Arena PLM, or Teamcenter REST endpoints"
          " via `gemcad_service_connectors(action='configure', ...)` and"
          " enter credentials via the inline `gemcad_manage_secrets` OS"
          " keychain card (never paste tokens in chat)."
      )
    return {
        "adapter": self.name,
        "status": "ready" if configured else "needs_configuration",
        "mode": "external_rest",
        "configured_systems": configured,
        "endpoints": {k: v.to_dict() for k, v in eps.items()},
        "remediation": remediation,
        "tool_count": len(_TOOL_SCHEMAS),
    }

  def setup(
      self, conversation_id: str, params: Mapping[str, Any]
  ) -> dict[str, Any]:
    del conversation_id, params
    return {
        "ok": True,
        "status": "needs_configuration",
        "adapter": self.name,
        "next_steps": [
            (
                "Use `gemcad_service_connectors(action='list_presets')` to"
                " configure `arena_plm`, `windchill`, or `teamcenter`, then"
                " call `gemcad_manage_secrets(connector=...)` to open the"
                " inline local OS-keychain card."
            ),
        ],
    }

  def session_control(
      self,
      conversation_id: str,
      action: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Handles `gemcad_session` lifecycle actions for the stateless adapter.

    Args:
      conversation_id: Conversation whose session the action applies to.
      action: `info` (default), `release`, or `reload_tools`. Unrecognized
        actions fall back to `info`, matching the internal PLM adapter.
      params: Unused; accepted for `EngineeringAdapter` compatibility.

    Returns:
      A JSON-serializable result dict.
    """
    del params
    normalized_action = (action or "info").strip().lower()
    if normalized_action == "reload_tools":
      return {
          "status": "ok",
          "action": "reload_tools",
          "tool_count": len(_TOOL_SCHEMAS),
      }
    if normalized_action == "release":
      # Every call is a stateless REST lookup, so there is never a held
      # session to release.
      return {"status": "ok", "action": "release", "released": False}
    return self.status(conversation_id=conversation_id, probe_workers=False)

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Answers `tool_name` with endpoint status or configuration guidance."""
    del conversation_id
    if tool_name not in _TOOL_NAMES:
      return {
          "ok": False,
          "status": "error",
          "tool": tool_name,
          "error": f"Tool {tool_name!r} is not a PLM adapter tool.",
      }
    if tool_name == "plm_status_and_entitlements":
      return {
          "ok": True,
          **dict(self.status(probe_workers=bool(arguments.get("probe_live")))),
      }
    eps = discover_plm_endpoints()
    sys_key = (
        "teamcenter" if tool_name.startswith("teamcenter") else "windchill"
    )
    ep = eps.get(sys_key)
    if ep is None or not ep.configured:
      return {
          "ok": False,
          "status": "needs_credentials",
          "tool": tool_name,
          "system": sys_key,
          "error": (
              f"No {sys_key} REST endpoint is configured. Configure it using"
              " `gemcad_service_connectors(action='configure',"
              f" preset='{sys_key}', ...)` or set the corresponding"
              " `GEMCAD_*_URL` environment variable."
          ),
      }
    return {
        "ok": False,
        "status": "capability_unavailable",
        "error_code": "connector_required",
        "tool": tool_name,
        "system": sys_key,
        "base_url": ep.base_url,
        "remediation": (
            f"Run requests against your configured {sys_key} endpoint via"
            " `gemcad_service_connectors(action='request', ...)` with OS"
            " keychain auth."
        ),
    }

  def reap_idle_sessions(self) -> list[str]:
    return []

  def close_conversation(self, conversation_id: str) -> None:
    del conversation_id

  def close_all(self) -> None:
    return None
