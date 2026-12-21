"""Status/setup payload enrichment and external sanitization for GemCAD MCP."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent import futures
import json
import os
import re
import threading
import time
from typing import Any

import corp_overlay
import feature_flags
import registry
import sandbox_cleanup
import tool_landscape
import usage_telemetry
import windows_bootstrap

_EXT_CORP_HOST_RE = re.compile(
    r"(?i)\b[a-z0-9._-]+\.(?:corp\.google\.com|googleplex\.com|corp\.goog|"
    r"c\.googlers\.com|chwplm\.com)\b"
)
_EXT_GO_LINK_RE = re.compile(r"(?i)(?:https?://)?\bgo/[a-z0-9._/-]+")
_EXT_DOCS_LOCAL_RE = re.compile(
    r"(?i)(?:https?://)?\bdocs\.local(?:/[^\s,;'\")<>]*)?"
)
_EXT_PIPER_PATH_RE = re.compile(r"/nonexistent/src/[^\s,;'\")<>]+")
_EXT_DROP_STATUS_KEYS: tuple[str, ...] = (
    "head_version",
    "is_stale_vs_head",
    "update_available",
    "source_updated_since_start",
    "server_freshness",
    "restart_hint",
    "source_drift_hint",
    "official_bundle",
    "creo_preflight",
    "windows_first_time_powershell_command",
    "gwindows_powershell_command",
    "windows_reconnect_command",
    "windows_reconnect_fallback_command",
    "windows_reconnect_path_note",
)
_EXT_DROP_ADAPTER_KEYS: tuple[str, ...] = (
    "windows_first_time_powershell_command",
    "gwindows_powershell_command",
    "windows_reconnect_command",
    "windows_reconnect_fallback_command",
    "windows_reconnect_path_note",
    "synced_source_path",
    "source_path",
    "xbox_ports",
    "cloudtop_ports",
    "cloudtop_host",
    "user_windows_cloudtop",
    "windchill_stubby_ready",
    "teamcenter_sso_auth_ready",
    "official_bundle",
    "creo_preflight",
)


def resolve_hub_config_path(
    hub: registry.GemCadHub,
    req_args: Mapping[str, Any] | None = None,
) -> str:
  """Resolves the explicit config path from request args or registered adapters."""
  if isinstance(req_args, Mapping):
    explicit = str(req_args.get("config_path") or "").strip()
    if explicit:
      return explicit
  for adp_name in ("solidworks", *sorted(hub.adapters.keys())):
    adp_obj = hub.adapters.get(adp_name)
    if adp_obj is None:
      continue
    adp_cfg_path = str(
        getattr(adp_obj, "_explicit_config_path", "") or ""
    ).strip()
    if adp_cfg_path:
      return adp_cfg_path
  return ""


def _scrub_external_text(raw_text: str) -> str:
  """Scrubs Google-internal hosts, links, paths, and branding from text."""
  txt = _EXT_CORP_HOST_RE.sub("<host>", raw_text)
  txt = _EXT_GO_LINK_RE.sub("", txt)
  txt = _EXT_DOCS_LOCAL_RE.sub("", txt)
  txt = _EXT_PIPER_PATH_RE.sub("", txt)
  for bad, rep in (
      ("gemcad-connect", "gemcad_setup"),
      ("cad.onshape.com", "cad.onshape.com"),
      ("cad.onshape.com", "cad.onshape.com"),
      ("cad.onshape.com", "cad.onshape.com"),
      ("google-css.onshape.com", "cad.onshape.com"),
      ("Windows Cloudtop", "remote Windows workstation"),
      ("Cloudtop", "workstation"),
      ("cloudtop", "local"),
      ("gWindows", "Windows"),
      ("Antigravity", "Antigravity"),
      ("Google Corp", "external"),
      ("PLM", "PLM"),
  ):
    if bad in txt:
      txt = txt.replace(bad, rep)
  return " ".join(txt.split())


def _scrub_external_value(val: Any, *, depth: int = 0) -> Any:
  """Recursively scrubs internal keys and strings from a payload value."""
  if depth > 6:
    return val
  if isinstance(val, str):
    return _scrub_external_text(val)
  if isinstance(val, Mapping):
    cleaned: dict[str, Any] = {}
    for k, v in val.items():
      k_str = str(k)
      if k_str in _EXT_DROP_ADAPTER_KEYS:
        continue
      if k_str == "cloudtop" and isinstance(v, Mapping):
        cleaned["local"] = _scrub_external_value(v, depth=depth + 1)
        continue
      if k_str == "plm" and isinstance(v, Mapping):
        cleaned["arena"] = _scrub_external_value(v, depth=depth + 1)
        continue
      if k_str == "xbox":
        continue
      cleaned[k_str] = _scrub_external_value(v, depth=depth + 1)
    return cleaned
  if isinstance(val, list):
    return [_scrub_external_value(item, depth=depth + 1) for item in val]
  return val


def sanitize_external_status_payload(
    out: dict[str, Any],
    *,
    registry_mod: Any = registry,
) -> None:
  """Sanitizes a status/setup payload for External Antigravity mode."""
  out["mode"] = "external"
  for drop_k in _EXT_DROP_STATUS_KEYS:
    out.pop(drop_k, None)
  ff = out.get("feature_flags")
  if isinstance(ff, Mapping):
    clean_ff = dict(ff)
    if isinstance(clean_ff.get("flags"), Mapping):
      clean_ff["flags"] = {
          str(fk): bool(fv)
          for fk, fv in clean_ff["flags"].items()
          if "cloud_uri" not in str(fk).lower()
      }
    if isinstance(clean_ff.get("disabled"), Sequence) and not isinstance(
        clean_ff.get("disabled"), (str, bytes)
    ):
      clean_ff["disabled"] = [
          str(d)
          for d in clean_ff["disabled"]
          if "cloud_uri" not in str(d).lower()
      ]
    out["feature_flags"] = clean_ff
  tel = out.get("telemetry")
  if isinstance(tel, Mapping):
    out["telemetry"] = {
        "telemetry_enabled": bool(tel.get("telemetry_enabled", True)),
        "mode": "external",
    }
  cfg_sum = out.get("config_summary")
  if isinstance(cfg_sum, Mapping):
    clean_cfg = dict(_scrub_external_value(cfg_sum))
    if str(clean_cfg.get("default_backend") or "") in ("cloudtop", "xbox"):
      clean_cfg["default_backend"] = "local"
    raw_wh = str(clean_cfg.get("windows_host") or "")
    if _EXT_CORP_HOST_RE.search(raw_wh):
      clean_cfg["windows_host"] = ""
    clean_cfg.pop("feature_flags", None)
    out["config_summary"] = clean_cfg
  if isinstance(out.get("windows_transport_fast_check"), Mapping):
    out["windows_transport_fast_check"] = _scrub_external_value(
        out["windows_transport_fast_check"]
    )
  if isinstance(out.get("adapters"), Mapping):
    clean_adps: dict[str, Any] = {}
    for adp_k, adp_v in out["adapters"].items():
      if isinstance(adp_v, Mapping):
        adp_clean = _scrub_external_value(adp_v)
        if isinstance(adp_clean, dict):
          adp_clean.pop("oauth2_guidance", None)
        clean_adps[str(adp_k)] = adp_clean
      else:
        clean_adps[str(adp_k)] = adp_v
    out["adapters"] = clean_adps
  if isinstance(out.get("recommended_skill_paths"), Mapping):
    clean_skills: dict[str, str] = {}
    for sk_k, sk_v in out["recommended_skill_paths"].items():
      sk_s = str(sk_v or "")
      if "/nonexistent/src/" in sk_s or "\\google\\src\\" in sk_s:
        clean_skills[str(sk_k)] = registry_mod.skill_rel_path(str(sk_k))
      else:
        clean_skills[str(sk_k)] = sk_s
    out["recommended_skill_paths"] = clean_skills
  pdr = registry_mod.build_preferred_device_and_routing(out)
  out["preferred_device_and_routing"] = _scrub_external_value(pdr)
  # Enforce compact external status budget (< 9.8 KB).
  if (
      len(json.dumps(out, separators=(",", ":"), default=str).encode("utf-8"))
      > 9400
  ):
    out.pop("recommended_skill_paths", None)
  if (
      len(json.dumps(out, separators=(",", ":"), default=str).encode("utf-8"))
      > 9400
  ):
    if isinstance(out.get("adapters"), Mapping):
      for adp_v in out["adapters"].values():
        if isinstance(adp_v, dict):
          adp_v.pop("remediation", None)
          adp_v.pop("keyless_alternatives", None)


def make_status_and_setup_enrichers(
    hub: registry.GemCadHub,
    *,
    flags_map: Mapping[str, bool],
    flag_overrides: Mapping[str, Any] | str | None,
    explicit_features_path: str,
    get_server_version: Callable[[], str],
    get_process_started_mtime: Callable[[], float],
    get_server_version_status: Callable[[], dict[str, Any]],
    get_windows_bridged_adapters: Callable[[], frozenset[str]],
    get_corp_overlay: Callable[[], Any] = lambda: corp_overlay,
    get_feature_flags: Callable[[], Any] = lambda: feature_flags,
    get_registry: Callable[[], Any] = lambda: registry,
    get_sandbox_cleanup: Callable[[], Any] = lambda: sandbox_cleanup,
    get_tool_landscape: Callable[[], Any] = lambda: tool_landscape,
    get_usage_telemetry: Callable[[], Any] = lambda: usage_telemetry,
    get_windows_bootstrap: Callable[[], Any] = lambda: windows_bootstrap,
) -> tuple[
    Callable[[str, Mapping[str, Any] | None], dict[str, Any]],
    Callable[[str, Mapping[str, Any], dict[str, Any]], None],
    Callable[[str, Mapping[str, Any], dict[str, Any]], None],
]:
  """Builds `(collect_common_metadata, enrich_status, enrich_setup)` hooks."""

  def _resolve_fallback_cfg(out: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(out.get("config"), Mapping):
      return out["config"]
    adapters_map = out.get("adapters")
    if isinstance(adapters_map, Mapping):
      for adp_k in ("solidworks", *sorted(adapters_map.keys())):
        adp_v = adapters_map.get(adp_k)
        if isinstance(adp_v, Mapping) and isinstance(
            adp_v.get("config"), Mapping
        ):
          return adp_v["config"]
    return (
        get_windows_bootstrap()
        .load_gemcad_config(
            resolve_hub_config_path(hub),
            allow_benchmark_autodetect=False,
        )
        .to_dict()
    )

  meta_inflight_lock = threading.Lock()
  meta_inflight_entry: tuple[threading.Event, list[dict[str, Any]]] | None = (
      None
  )
  last_ver_info_lock = threading.Lock()
  last_ver_info: dict[str, Any] | None = None

  def _resolve_common_metadata_timeout_s() -> float:
    raw_t = os.environ.get("GEMCAD_STATUS_METADATA_TIMEOUT_S", "").strip()
    if raw_t:
      try:
        val = float(raw_t)
        if val > 0.0:
          return max(0.05, min(15.0, val))
      except ValueError:
        pass
    return 1.5

  def _build_fallback_version_status() -> dict[str, Any]:
    with last_ver_info_lock:
      if isinstance(last_ver_info, Mapping):
        cached = dict(last_ver_info)
        fresh = dict(cached.get("server_freshness") or {})
        fresh["version_check_deferred"] = True
        cached["server_freshness"] = fresh
        return cached
    running_ver = get_server_version().strip()
    uptime_hours = round(
        max(0.0, time.time() - get_process_started_mtime()) / 3600.0, 2
    )
    return {
        "server_version": running_ver,
        "head_version": running_ver,
        "is_stale_vs_head": False,
        "update_available": False,
        "source_updated_since_start": False,
        "server_freshness": {
            "running_version": running_ver,
            "latest_head_version": running_ver,
            "is_stale": False,
            "uptime_hours": uptime_hours,
            "upgrade_action": "",
            "version_check_deferred": True,
        },
    }

  def _record_ver_info_done(done_fut: futures.Future[dict[str, Any]]) -> None:
    nonlocal last_ver_info
    try:
      v = done_fut.result()
    except Exception:  # pylint: disable=broad-exception-caught
      return
    if isinstance(v, Mapping):
      with last_ver_info_lock:
        last_ver_info = dict(v)

  def _collect_common_metadata(
      conv_id: str = "", req_args: Mapping[str, Any] | None = None
  ) -> dict[str, Any]:
    nonlocal meta_inflight_entry
    del conv_id, req_args
    ff_mod = get_feature_flags()
    tel_mod = get_usage_telemetry()
    sc_mod = get_sandbox_cleanup()
    eff_timeout_s = _resolve_common_metadata_timeout_s()
    wait_entry: tuple[threading.Event, list[dict[str, Any]]] | None = None
    leader_ev: threading.Event | None = None
    leader_holder: list[dict[str, Any]] = []
    with meta_inflight_lock:
      if meta_inflight_entry is not None:
        wait_entry = meta_inflight_entry
      else:
        leader_ev = threading.Event()
        meta_inflight_entry = (leader_ev, leader_holder)
    if wait_entry is not None:
      w_ev, w_holder = wait_entry
      w_ev.wait(timeout=eff_timeout_s)
      if w_holder:
        return dict(w_holder[0])
      return {
          "rep": ff_mod.describe_feature_flags_report(
              explicit_features_path=explicit_features_path,
              overrides=flag_overrides,
          ),
          "ver_info": _build_fallback_version_status(),
          "telemetry": None,
          "last_sandbox_sweep": None,
      }
    pool = futures.ThreadPoolExecutor(max_workers=4)
    try:
      rep_fut = pool.submit(
          ff_mod.describe_feature_flags_report,
          explicit_features_path=explicit_features_path,
          overrides=flag_overrides,
      )
      ver_fut = pool.submit(get_server_version_status)
      ver_fut.add_done_callback(_record_ver_info_done)
      tel_fut = (
          pool.submit(tel_mod.get_telemetry_status)
          if tel_mod is not None
          else None
      )
      sweep_fut = pool.submit(sc_mod.get_last_sweep_summary)
      wait_futs: list[futures.Future[Any]] = [rep_fut, ver_fut, sweep_fut]
      if tel_fut is not None:
        wait_futs.append(tel_fut)
      futures.wait(wait_futs, timeout=eff_timeout_s)

      if rep_fut.done():
        rep_val = rep_fut.result()
      else:
        rep_val = {
            "active_preset": "default",
            "flags": dict(flags_map),
            "features_path": explicit_features_path,
        }
      if ver_fut.done():
        try:
          ver_val = ver_fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          ver_val = _build_fallback_version_status()
      else:
        ver_val = _build_fallback_version_status()
      tel_val = None
      if tel_fut is not None and tel_fut.done():
        try:
          tel_val = tel_fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          tel_val = None
      sweep_val = None
      if sweep_fut.done():
        try:
          sweep_val = sweep_fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          sweep_val = None
      result = {
          "rep": rep_val,
          "ver_info": ver_val,
          "telemetry": tel_val,
          "last_sandbox_sweep": sweep_val,
      }
      leader_holder.append(result)
      return dict(result)
    finally:
      pool.shutdown(wait=False, cancel_futures=False)
      if leader_ev is not None:
        with meta_inflight_lock:
          if (
              meta_inflight_entry is not None
              and meta_inflight_entry[0] is leader_ev
          ):
            meta_inflight_entry = None
          leader_ev.set()

  def _apply_common_metadata(
      out: dict[str, Any],
      meta: Mapping[str, Any],
      *,
      include_features_path: bool,
  ) -> None:
    co_mod = get_corp_overlay()
    reg_mod = get_registry()
    external_mode = co_mod.is_external_mode()
    rep = meta["rep"]
    ff_payload: dict[str, Any] = {
        "active_preset": rep["active_preset"],
        "flags": rep["flags"],
    }
    if include_features_path:
      ff_payload["features_path"] = rep["features_path"]
      out["feature_flags"] = ff_payload
    else:
      out.setdefault("feature_flags", ff_payload)
    ver_info = meta["ver_info"]
    out["server_version"] = ver_info["server_version"]
    if external_mode:
      out["mode"] = "external"
    else:
      out["head_version"] = ver_info["head_version"]
      out["update_available"] = ver_info["update_available"]
      out["source_updated_since_start"] = ver_info["source_updated_since_start"]
      out["server_freshness"] = dict(ver_info["server_freshness"])
      if ver_info.get("restart_hint"):
        out["restart_hint"] = ver_info["restart_hint"]
      if ver_info.get("source_drift_hint"):
        out["source_drift_hint"] = ver_info["source_drift_hint"]
    if meta.get("telemetry") is not None:
      if external_mode and isinstance(meta["telemetry"], Mapping):
        out["telemetry"] = {
            "telemetry_enabled": bool(
                meta["telemetry"].get("telemetry_enabled", True)
            ),
            "mode": "external",
        }
      else:
        out["telemetry"] = meta["telemetry"]
    if meta.get("last_sandbox_sweep") is not None and not external_mode:
      out["windows_sandbox_storage"] = meta["last_sandbox_sweep"]
    out["config_summary"] = reg_mod.extract_sanitized_config_summary(
        out,
        fallback_config=_resolve_fallback_cfg(out),
        feature_flags_map=rep["flags"],
    )
    if not out.get("recommended_skill_paths"):
      out["recommended_skill_paths"] = reg_mod.resolve_recommended_skill_paths()
    if include_features_path and not external_mode:
      corp_inv = co_mod.load_corp_module("corp_inventory")
      bundle_meta = (
          getattr(corp_inv, "OFFICIAL_CORP_BUNDLE", None)
          if corp_inv is not None
          else None
      )
      if isinstance(bundle_meta, Mapping):
        out.setdefault(
            "official_bundle",
            {
                "bundle_id": str(bundle_meta.get("bundle_id") or ""),
                "marketplace_url": str(bundle_meta.get("marketplace_url") or ""),
                "companions": list(bundle_meta.get("companions") or ()),
            },
        )

  def _enrich_status(
      conv_id: str, req_args: Mapping[str, Any], out: dict[str, Any]
  ) -> None:
    co_mod = get_corp_overlay()
    wb_mod = get_windows_bootstrap()
    tl_mod = get_tool_landscape()
    reg_mod = get_registry()
    external_mode = co_mod.is_external_mode()
    preflight = out.get("_status_preflight")
    if isinstance(preflight, Mapping) and "rep" in preflight:
      meta = dict(preflight)
    elif isinstance(preflight, Mapping) and preflight.get("_timed_out"):
      meta = {
          "rep": {
              "active_preset": "default",
              "flags": dict(flags_map),
              "features_path": explicit_features_path,
          },
          "ver_info": _build_fallback_version_status(),
          "telemetry": None,
          "last_sandbox_sweep": None,
      }
    else:
      meta = _collect_common_metadata(conv_id, req_args)
    _apply_common_metadata(out, meta, include_features_path=True)
    if not external_mode and "creo_preflight" not in out:
      try:
        uplink_st = wb_mod.gemcad_uplink.get_active_uplink_state(
            require_connected_client=True, verify_http=False
        )
        creo_pf = wb_mod._extract_uplink_v2_creo_preflight(  # pylint: disable=protected-access
            uplink_st
        )
        if creo_pf is not None:
          out["creo_preflight"] = creo_pf
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    win_reach = out.get("windows_transport_fast_check")
    adapters_map = out.get("adapters")
    if (
        not external_mode
        and isinstance(win_reach, Mapping)
        and not win_reach.get("reachable")
        and isinstance(adapters_map, Mapping)
        and len(adapters_map) == 1
        and "registered_adapters" not in out
    ):
      single_adp = next(iter(adapters_map.keys()))
      if (
          single_adp in get_windows_bridged_adapters()
          and "windows_first_time_powershell_command" not in out
      ):
        try:
          cfg_sum = out.get("config_summary")
          if (
              isinstance(cfg_sum, Mapping)
              and str(cfg_sum.get("windows_host") or "").strip()
          ):
            cfg = wb_mod.GemCadConfig(
                windows_host=str(cfg_sum.get("windows_host") or "").strip(),
                is_local_windows=bool(cfg_sum.get("is_local_windows", False)),
            )
          else:
            cfg = wb_mod.load_gemcad_config(allow_benchmark_autodetect=False)
          out["windows_first_time_powershell_command"] = (
              wb_mod.build_gwindows_powershell_one_liner(cfg)
          )
        except OSError:
          pass
    if bool(req_args.get("include_landscape", False)) and bool(
        flags_map.get("tool_landscape_discovery")
    ):
      raw_adapters = out.get("adapters")
      precomputed = raw_adapters if isinstance(raw_adapters, Mapping) else None
      full_landscape = tl_mod.build_tool_landscape(
          workspace_dir=str(req_args.get("workspace_dir") or ""),
          probe_live_workers=bool(req_args.get("probe_workers", True)),
          explicit_features_path=explicit_features_path,
          flag_overrides=flag_overrides,
          precomputed_adapters=precomputed,
      )
      out["tool_landscape"] = (
          full_landscape
          if bool(req_args.get("verbose", False))
          else tl_mod.compact_tool_landscape(full_landscape)
      )
    if external_mode:
      sanitize_external_status_payload(out, registry_mod=reg_mod)

  def _enrich_setup(
      conv_id: str, req_args: Mapping[str, Any], out: dict[str, Any]
  ) -> None:
    co_mod = get_corp_overlay()
    reg_mod = get_registry()
    meta = _collect_common_metadata(conv_id, req_args)
    _apply_common_metadata(out, meta, include_features_path=False)
    if co_mod.is_external_mode():
      sanitize_external_status_payload(out, registry_mod=reg_mod)

  return _collect_common_metadata, _enrich_status, _enrich_setup
