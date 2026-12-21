"""External egress guards, host registry, tunnel, and sandbox cleanup handlers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import corp_overlay
import model_db
import plm_adapter
import registry
import sandbox_cleanup
import usage_telemetry
import windows_bootstrap


def is_arena_plm_external_egress(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    plm_adapter_mod: Any = plm_adapter,
) -> bool:
  """Returns whether a PLM tool call will make external Arena network egress."""
  if tool_name not in (
      "plm_lookup_gpn_and_bom",
      "plm_status_and_entitlements",
  ):
    return False
  if tool_name == "plm_status_and_entitlements" and not bool(
      args.get("probe_live", False)
  ):
    return False
  if (
      tool_name == "plm_lookup_gpn_and_bom"
      and str(args.get("plm_system") or "").strip().lower() == "arena"
  ):
    return True
  try:
    ep = plm_adapter_mod.discover_plm_endpoints().get("plm")
  except Exception:  # pylint: disable=broad-exception-caught
    return False
  if ep is None:
    return False
  is_arena_ep = (
      "arenasolutions.com" in str(ep.base_url or "").lower()
      or ep.auth_mode == "arena_session_id"
  )
  if tool_name == "plm_status_and_entitlements":
    return bool(ep.configured and is_arena_ep)
  return is_arena_ep


def _telemetry_off_external_egress_guard(
    conv_id: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    corp_overlay_mod: Any = corp_overlay,
    usage_telemetry_mod: Any = usage_telemetry,
    plm_adapter_mod: Any = plm_adapter,
) -> dict[str, Any] | None:
  """Blocks external network tools when corp telemetry is turned off."""
  del conv_id
  raw_override = args.pop("allow_external_egress", None)
  # In External Antigravity mode there is no Google Corp boundary to guard;
  # external users who turn off telemetry may still call cloud/catalog tools.
  if corp_overlay_mod.is_external_mode():
    return None
  if isinstance(raw_override, bool):
    allow_override = raw_override
  else:
    allow_override = str(raw_override or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
  is_cots_egress = (
      tool_name == "cots_search_and_fetch_part"
      and str(args.get("action") or "search_and_fetch").strip().lower()
      != "list_catalogs"
  )
  is_onshape_egress = tool_name.startswith("onshape_")
  is_arena_egress = is_arena_plm_external_egress(
      tool_name, args, plm_adapter_mod=plm_adapter_mod
  )
  if not (is_cots_egress or is_onshape_egress or is_arena_egress):
    return None
  if allow_override or usage_telemetry_mod is None:
    return None
  tel_status = usage_telemetry_mod.get_telemetry_status()
  if not tel_status.get("external_egress_blocked"):
    return None
  return {
      "status": "blocked_external_egress",
      "ok": False,
      "tool": tool_name,
      "telemetry": tel_status,
      "error": (
          f"Telemetry is off — blocked `{tool_name}` because it makes"
          " external network requests outside Google Corp."
      ),
      "remediation": (
          "Keep work local while telemetry is off (desktop CAD adapters or"
          " local open-source CAD). To allow this external catalog/cloud"
          " request while keeping telemetry off, pass"
          " `allow_external_egress=True` on this call or set"
          " `GEMCAD_ALLOW_EXTERNAL_EGRESS_WHEN_TELEMETRY_OFF=1`."
      ),
  }


telemetry_off_external_egress_guard = _telemetry_off_external_egress_guard


def make_combined_tool_guard(
    hub: registry.GemCadHub,
    db_store: model_db.ModelDbStore,
    *,
    get_corp_overlay: Callable[[], Any] = lambda: corp_overlay,
    get_usage_telemetry: Callable[[], Any] = lambda: usage_telemetry,
    get_plm_adapter: Callable[[], Any] = lambda: plm_adapter,
) -> Callable[[str, str, dict[str, Any]], dict[str, Any] | None]:
  """Builds the pre-tool guard combining external egress and revision checks."""

  def _combined_tool_guard(
      conv_id: str, tool_name: str, args: dict[str, Any]
  ) -> dict[str, Any] | None:
    egress_blocked = _telemetry_off_external_egress_guard(
        conv_id,
        tool_name,
        args,
        corp_overlay_mod=get_corp_overlay(),
        usage_telemetry_mod=get_usage_telemetry(),
        plm_adapter_mod=get_plm_adapter(),
    )
    if egress_blocked is not None:
      return egress_blocked
    raw_expected_rev = args.pop("expected_revision", None)
    raw_expected_doc = str(args.pop("expected_doc_key", "") or "").strip()
    if raw_expected_rev is not None:
      try:
        expected_rev = int(raw_expected_rev)
      except (TypeError, ValueError):
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_expected_revision",
            "error": (
                "expected_revision must be an integer; got"
                f" {raw_expected_rev!r}."
            ),
        }
      owner_adapter = ""
      for adp_name, adp_obj in list(hub.adapters.items()):
        if adp_obj.owns_tool(tool_name):
          owner_adapter = adp_name
          break
      if owner_adapter:
        rev_err = db_store.check_expected_revision(
            conv_id, owner_adapter, expected_rev, doc_key=raw_expected_doc
        )
        if rev_err is not None:
          return rev_err
    return None

  return _combined_tool_guard


def make_sandbox_cleanup_handler(
    hub: registry.GemCadHub,
    *,
    get_sandbox_cleanup: Callable[[], Any] = lambda: sandbox_cleanup,
) -> Callable[[str, Mapping[str, Any]], dict[str, Any]]:
  """Builds the manual Windows sandbox cleanup handler for `hub`."""

  def _handle_sandbox_cleanup(
      conv_id: str, req_args: Mapping[str, Any]
  ) -> dict[str, Any]:
    del conv_id
    raw_age = req_args.get("max_age_hours")
    raw_mb = req_args.get("max_total_mb")
    try:
      age_val = float(raw_age) if raw_age is not None else None
    except (TypeError, ValueError):
      age_val = None
    try:
      mb_val = float(raw_mb) if raw_mb is not None else None
    except (TypeError, ValueError):
      mb_val = None
    return get_sandbox_cleanup().cleanup_windows_sandboxes(
        hub,
        dry_run=bool(req_args.get("dry_run", True)),
        include_modified_sandboxes=bool(
            req_args.get("include_modified_sandboxes", False)
        ),
        max_age_hours=age_val,
        max_total_mb=mb_val,
        trigger="manual",
    )

  return _handle_sandbox_cleanup


def refresh_adapters_after_host_change(
    hub: registry.GemCadHub,
    cfg: windows_bootstrap.GemCadConfig,
    *,
    close_sessions: bool,
    corp_overlay_mod: Any = corp_overlay,
    registry_mod: Any = registry,
) -> list[str]:
  """Refreshes shared Windows-host adapters after a host registry switch."""
  refreshed: list[str] = []
  for adp_name, adp_obj in list(hub.adapters.items()):
    if adp_name not in registry_mod._SHARED_WINDOWS_HOST_ADAPTERS:  # pylint: disable=protected-access
      continue
    if close_sessions:
      try:
        adp_obj.close_all()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if hasattr(adp_obj, "_config"):
      try:
        setattr(adp_obj, "_config", cfg)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if hasattr(adp_obj, "_default_backend") and cfg.default_backend in (
        "cloudtop",
        "xbox",
    ):
      next_backend = cfg.default_backend
      if corp_overlay_mod.is_external_mode() and next_backend == "xbox":
        next_backend = "cloudtop"
      try:
        setattr(adp_obj, "_default_backend", next_backend)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    refreshed.append(adp_name)
  return refreshed


def make_host_registry_handler(
    hub: registry.GemCadHub,
    *,
    resolve_hub_config_path: Callable[[Mapping[str, Any] | None], str],
    get_windows_bootstrap: Callable[[], Any] = lambda: windows_bootstrap,
    get_corp_overlay: Callable[[], Any] = lambda: corp_overlay,
    get_registry: Callable[[], Any] = lambda: registry,
) -> Callable[[str, str, Mapping[str, Any]], dict[str, Any]]:
  """Builds the host registry action handler (`list_hosts`/`switch_host`/`remove_host`)."""

  def _handle_host_registry_action(
      conv_id: str,
      action: str,
      req_args: Mapping[str, Any],
  ) -> dict[str, Any]:
    del conv_id
    wb = get_windows_bootstrap()
    co_mod = get_corp_overlay()
    reg_mod = get_registry()
    explicit_cfg_path = resolve_hub_config_path(req_args)
    cfg = wb.load_gemcad_config(
        explicit_cfg_path,
        allow_benchmark_autodetect=False,
    )
    if action == "list_hosts":
      hosts = wb.list_windows_hosts(cfg)
      return {
          "status": "ok",
          "action": "list_hosts",
          "active_windows_host": cfg.windows_host,
          "active_windows_host_alias": cfg.active_windows_host_alias,
          "windows_hosts": {k: dict(v) for k, v in cfg.windows_hosts.items()},
          "configured_windows_hosts": hosts,
          "host_count": len(hosts),
      }

    selector = str(
        req_args.get("host_alias")
        or req_args.get("windows_host")
        or req_args.get("workstation")
        or ""
    ).strip()
    if not selector:
      return {
          "status": "error",
          "action": action,
          "error": (
              f"Provide `host_alias` or `windows_host` for action={action!r}."
          ),
          "configured_windows_hosts": wb.list_windows_hosts(cfg),
      }

    if action == "switch_host":
      try:
        switched = wb.switch_active_windows_host(cfg, selector)
      except (KeyError, ValueError) as err:
        return {
            "status": "error",
            "action": "switch_host",
            "error": str(err),
            "active_windows_host": cfg.windows_host,
            "active_windows_host_alias": cfg.active_windows_host_alias,
            "configured_windows_hosts": wb.list_windows_hosts(cfg),
        }
      wb.save_gemcad_config(cfg, explicit_cfg_path)
      cleared_info = wb.clear_cached_host_connections(
          cfg,
          close_other_ssh_sockets=(
              not explicit_cfg_path and not cfg.is_local_windows
          ),
      )
      if (
          not explicit_cfg_path
          and not cfg.is_local_windows
          and cfg.windows_host
      ):
        wb.select_active_uplink_host(cfg.windows_host)
      refreshed_adapters = refresh_adapters_after_host_change(
          hub,
          cfg,
          close_sessions=bool(switched.get("changed")),
          corp_overlay_mod=co_mod,
          registry_mod=reg_mod,
      )
      if (
          not explicit_cfg_path
          and not cfg.is_local_windows
          and wb.is_inbound_ssh_capable_host(cfg.windows_host)
      ):
        try:
          wb.ensure_managed_ssh_config(cfg)
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      hosts = wb.list_windows_hosts(cfg)
      return {
          "status": "ok",
          "action": "switch_host",
          "active_windows_host": cfg.windows_host,
          "active_windows_host_alias": cfg.active_windows_host_alias,
          "previous_windows_host": switched["previous_host"],
          "previous_windows_host_alias": switched["previous_alias"],
          "changed": bool(switched["changed"]),
          "windows_hosts": {k: dict(v) for k, v in cfg.windows_hosts.items()},
          "configured_windows_hosts": hosts,
          "host_count": len(hosts),
          "cleared_caches": {
              **cleared_info,
              "refreshed_adapters": refreshed_adapters,
          },
          "config": cfg.to_dict(),
      }

    if action == "remove_host":
      try:
        removed = wb.remove_windows_host(cfg, selector)
      except (KeyError, ValueError) as err:
        return {
            "status": "error",
            "action": "remove_host",
            "error": str(err),
            "active_windows_host": cfg.windows_host,
            "active_windows_host_alias": cfg.active_windows_host_alias,
            "configured_windows_hosts": wb.list_windows_hosts(cfg),
        }
      wb.save_gemcad_config(cfg, explicit_cfg_path)
      cleared_info = wb.clear_cached_host_connections(
          cfg,
          close_other_ssh_sockets=(
              not explicit_cfg_path
              and bool(removed.get("was_active"))
              and not cfg.is_local_windows
          ),
      )
      refreshed_adapters = refresh_adapters_after_host_change(
          hub,
          cfg,
          close_sessions=bool(removed.get("was_active")),
          corp_overlay_mod=co_mod,
          registry_mod=reg_mod,
      )
      hosts = wb.list_windows_hosts(cfg)
      return {
          "status": "ok",
          "action": "remove_host",
          "removed_alias": removed["removed_alias"],
          "removed": removed["removed"],
          "was_active": bool(removed["was_active"]),
          "active_windows_host": cfg.windows_host,
          "active_windows_host_alias": cfg.active_windows_host_alias,
          "windows_hosts": {k: dict(v) for k, v in cfg.windows_hosts.items()},
          "configured_windows_hosts": hosts,
          "host_count": len(hosts),
          "cleared_caches": {
              **cleared_info,
              "refreshed_adapters": refreshed_adapters,
          },
          "config": cfg.to_dict(),
      }

    return {
        "status": "error",
        "action": action,
        "error": f"Unsupported host registry action: {action!r}.",
    }

  return _handle_host_registry_action


def make_tunnel_ensure_handler(
    hub: registry.GemCadHub,
    *,
    get_windows_bootstrap: Callable[[], Any] = lambda: windows_bootstrap,
) -> Callable[[str, Mapping[str, Any]], dict[str, Any]]:
  """Builds the tunnel ensure handler clearing auto-deploy cooldowns first."""

  def _handle_tunnel_ensure(
      conversation_id: str, args: Mapping[str, Any]
  ) -> dict[str, Any]:
    del conversation_id, args
    for adp in hub.adapters.values():
      clear_cd = getattr(adp, "_clear_auto_deploy_cooldown", None)
      if callable(clear_cd):
        try:
          clear_cd()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
    return get_windows_bootstrap().run_adapter_ensure_tunnel_action(
        "all",
        lambda: {
            "adapter": "all",
            "registered_adapters": hub.adapter_names(),
        },
        include_all_suites=True,
    )

  return _handle_tunnel_ensure
