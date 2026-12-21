"""Model DB query handler and post-tool indexing hook for GemCAD MCP server."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
import hashlib
import inspect
import math
import os
import re
from typing import Any

import cad_api_index
import model_db
import registry


def make_query_model_db_handler(
    hub: registry.GemCadHub,
    db_store: model_db.ModelDbStore,
    *,
    resolve_tool_watchdog_timeout_s: Callable[[str, Mapping[str, Any]], float],
    get_watchdog_max_caller_ceiling_s: Callable[[], float],
    get_model_db: Callable[[], Any] = lambda: model_db,
) -> Callable[[str, Mapping[str, Any]], dict[str, Any]]:
  """Builds the `gemcad_query_model_db` MCP tool handler for `hub`."""

  def _handle_query_model_db(
      conv_id: str, args: Mapping[str, Any]
  ) -> dict[str, Any]:
    mdb = get_model_db()
    action = str(args.get("action") or "query").strip().lower()
    req_adapter = str(args.get("adapter") or "").strip().lower()
    sql_text = str(args.get("sql") or "").strip()
    refresh = bool(args.get("refresh", False)) or action == "refresh"
    detail_level = str(args.get("detail_level") or "auto").strip().lower()
    if detail_level not in ("auto", "summary", "faces"):
      detail_level = "auto"
    comp_filter = str(args.get("component_filter") or "").strip()
    file_path = str(
        args.get("file_path") or args.get("step_path") or args.get("path") or ""
    ).strip()
    baseline_file_path = str(
        args.get("baseline_file_path")
        or args.get("baseline_step_path")
        or args.get("baseline_path")
        or ""
    ).strip()
    max_rows = int(args.get("max_rows") or mdb.DEFAULT_QUERY_MAX_ROWS)
    raw_timeout_s = args.get("timeout_s")
    req_timeout_s: float | None = None
    if raw_timeout_s is not None and not isinstance(raw_timeout_s, bool):
      try:
        parsed_to = float(raw_timeout_s)
        if math.isfinite(parsed_to) and parsed_to > 0.0:
          req_timeout_s = parsed_to
      except (TypeError, ValueError):
        req_timeout_s = None
    raw_sync_wait_s = args.get("sync_wait_s")
    req_sync_wait_s: float | None = None
    if raw_sync_wait_s is not None and not isinstance(raw_sync_wait_s, bool):
      try:
        parsed_sw = float(raw_sync_wait_s)
        if math.isfinite(parsed_sw) and parsed_sw >= 0.0:
          watchdog_budget_s = resolve_tool_watchdog_timeout_s(
              "gemcad_query_model_db", args
          )
          max_safe_sync_s = max(0.0, watchdog_budget_s - 10.0)
          req_sync_wait_s = min(parsed_sw, max_safe_sync_s)
      except (TypeError, ValueError):
        req_sync_wait_s = None
    req_job_id = str(args.get("job_id") or "").strip()
    req_cancel_job_id = str(args.get("cancel_job_id") or "").strip()

    if req_cancel_job_id:
      return mdb.cancel_step_extract_job(req_cancel_job_id)

    if action == "list_models":
      return {
          "status": "ok",
          "ok": True,
          "indexed_models": db_store.list_models(conv_id),
          "available_adapters": hub.adapter_names(),
          "schema_ddl": mdb.CANONICAL_DDL_SUMMARY,
      }

    raw_queries = args.get("queries")
    has_batch_queries = isinstance(raw_queries, Mapping) and bool(raw_queries)
    check_only = bool(args.get("check_only", False))
    skip_sql_preflight = bool(args.get("skip_preflight_lint", False))
    if req_adapter in ("allegro", "altium") or file_path.lower().endswith(
        ".kicad_pcb"
    ):
      preflight_domain = "ecad"
    else:
      preflight_domain = ""
    if (
        not skip_sql_preflight
        and action not in ("schema", "pin_baseline", "diff")
        and (sql_text or has_batch_queries)
    ):
      sql_pre_err = mdb.validate_sql_against_canonical_schema(
          sql=sql_text,
          queries=raw_queries if has_batch_queries else None,
          domain=preflight_domain,
      )
      if sql_pre_err is not None:
        if req_adapter:
          sql_pre_err["adapter"] = req_adapter
        return sql_pre_err
    if check_only:
      return {
          "status": "ok",
          "ok": True,
          "executed": False,
          "check_passed": True,
          "check_only": True,
          "tool": "gemcad_query_model_db",
          "adapter": req_adapter,
          "schema_ddl": mdb.CANONICAL_DDL_SUMMARY,
      }

    eff_doc_key = ""
    file_cache_hit = False
    shared_step_cache_hit = False
    xcaf_fallback_meta: dict[str, Any] = {}

    def _record_xcaf_fallback_meta(snap_obj: Any) -> None:
      if not isinstance(snap_obj, Mapping):
        return
      nm_obj = snap_obj.get("native_metadata")
      if not isinstance(nm_obj, Mapping) or not nm_obj.get(
          "xcaf_fallback_used"
      ):
        return
      xcaf_fallback_meta["xcaf_fallback_used"] = True
      if nm_obj.get("primary_xcaf_crash_rc") is not None:
        xcaf_fallback_meta["primary_xcaf_crash_rc"] = nm_obj[
            "primary_xcaf_crash_rc"
        ]
      if nm_obj.get("primary_xcaf_crash_signal"):
        xcaf_fallback_meta["primary_xcaf_crash_signal"] = str(
            nm_obj["primary_xcaf_crash_signal"]
        )
      if nm_obj.get("step_product_names_sample"):
        xcaf_fallback_meta["step_product_names_sample"] = list(
            nm_obj["step_product_names_sample"]
        )

    raw_queries = args.get("queries")
    all_sql_parts = [sql_text]
    if isinstance(raw_queries, Mapping):
      all_sql_parts.extend(str(v) for v in raw_queries.values())
    queries_faces_table = bool(
        re.search(
            r"\b(?:from|join)\s+faces\b",
            " ".join(all_sql_parts),
            re.IGNORECASE,
        )
    )

    def _enrich_local_step_error(
        step_err_map: Mapping[str, Any], raw_fp: str
    ) -> dict[str, Any]:
      err_code = str(step_err_map.get("error_code") or "").strip()
      err_detail = str(step_err_map.get("error") or "").strip()
      if not err_detail:
        err_detail = (
            f"Could not index local file {raw_fp!r} into model DB"
            " (supported local formats: .step/.stp via OCCT venv,"
            " .kicad_pcb)."
        )
      err_payload: dict[str, Any] = {
          "status": "error",
          "ok": False,
          "error": err_detail,
      }
      if err_code:
        err_payload["error_code"] = err_code
      if step_err_map.get("job_id"):
        err_payload["job_id"] = str(step_err_map["job_id"])
      if "timeout_s" in step_err_map:
        err_payload["timeout_s"] = step_err_map["timeout_s"]
      if step_err_map.get("step_product_names_sample"):
        err_payload["step_product_names_sample"] = list(
            step_err_map["step_product_names_sample"]
        )
      if step_err_map.get("step_metadata_scan"):
        err_payload["step_metadata_scan"] = dict(
            step_err_map["step_metadata_scan"]
        )
      for diag_key in (
          "returncode",
          "crash_signal",
          "last_phase",
          "xcaf_fallback_attempted",
          "xcaf_fallback_error",
          "primary_xcaf_crash_rc",
          "primary_xcaf_crash_signal",
      ):
        if diag_key in step_err_map and step_err_map[diag_key] is not None:
          err_payload[diag_key] = step_err_map[diag_key]
      if err_code == "step_extract_timeout":
        cur_timeout_raw = step_err_map.get("timeout_s")
        try:
          cur_timeout_s = (
              float(cur_timeout_raw) if cur_timeout_raw is not None else 0.0
          )
        except (TypeError, ValueError):
          cur_timeout_s = 0.0
        if not math.isfinite(cur_timeout_s) or cur_timeout_s < 0.0:
          cur_timeout_s = 0.0
        max_ceiling_s = float(get_watchdog_max_caller_ceiling_s())
        if step_err_map.get("job_id"):
          max_ceiling_s = min(max_ceiling_s, float(mdb.MAX_STEP_BG_TIMEOUT_S))
        if cur_timeout_s >= max_ceiling_s:
          timeout_advice = ""
        else:
          raw_suggested = (
              max(120.0, cur_timeout_s * 1.5) if cur_timeout_s > 0.0 else 120.0
          )
          suggested_timeout_s = min(
              int(max_ceiling_s), int(round(raw_suggested))
          )
          timeout_verb = (
              "pass a higher explicit"
              if cur_timeout_s < 180.0
              else "pass an even higher explicit"
          )
          timeout_advice = (
              f"{timeout_verb} `timeout_s` (e.g."
              f" `timeout_s={suggested_timeout_s}`), or raise"
              " `GEMCAD_MODEL_DB_STEP_TIMEOUT_S`"
          )
        if detail_level == "summary":
          suffix = f", or {timeout_advice}" if timeout_advice else ""
          err_payload["remediation"] = (
              "Large STEP assembly timed out during OCCT summary extraction."
              " Narrow with `component_filter='<substring>'` or inspect the"
              f" model in a connected desktop CAD session{suffix}."
          )
        else:
          suffix = (
              f", or {timeout_advice}"
              if timeout_advice
              else ", or inspect the model in a connected desktop CAD session"
          )
          err_payload["remediation"] = (
              "Large STEP assembly timed out during OCCT extraction. Retry"
              " with `detail_level='summary'`, narrow with"
              f" `component_filter='<substring>'`{suffix}."
          )
      elif err_code == "occt_venv_missing":
        err_payload["status"] = "needs_setup"
        err_payload["needs_setup"] = True
        err_payload["next_action"] = (
            "gemcad_setup(adapter='opensource',"
            " install_missing_packages=True, skip_apt=True)"
        )
        err_payload["remediation"] = (
            "Install or repair the local OpenCASCADE venv via"
            " `gemcad_setup(adapter='opensource',"
            " install_missing_packages=True, skip_apt=True)`."
        )
      elif err_code == "file_not_found":
        looks_win = len(raw_fp) >= 2 and (
            (raw_fp[0].isalpha() and raw_fp[1] == ":")
            or raw_fp.startswith("\\\\")
        )
        if os.name != "nt" and looks_win:
          err_payload["remediation"] = (
              f"{raw_fp!r} is a Windows path, whereas"
              " `gemcad_query_model_db(file_path=...)` inspects files on the"
              " local Linux filesystem. Query the active remote Windows CAD"
              " model via `adapter='creo'` / `'solidworks'` / `'nx'` /"
              " `'allegro'` without `file_path`, or transfer the exported"
              " STEP to Linux first."
          )
        else:
          err_payload["remediation"] = (
              f"Verify that {raw_fp!r} exists on disk and pass an absolute"
              " path."
          )
      elif err_code == "step_extract_crashed":
        err_payload["remediation"] = str(
            step_err_map.get("remediation")
            or (
                "OpenCASCADE crashed while importing the STEP file. Inspect"
                " `step_product_names_sample` if present, open the assembly in"
                " a connected native desktop CAD session, or export a smaller"
                " sub-assembly STEP."
            )
        )
      elif err_code == "step_extract_failed":
        if step_err_map.get("remediation"):
          err_payload["remediation"] = str(step_err_map["remediation"])
        elif detail_level == "summary":
          err_payload["remediation"] = (
              "Verify the STEP file is valid ISO-10303 (AP214/AP242) or"
              " inspect it in a connected native desktop CAD session."
          )
        else:
          err_payload["remediation"] = (
              "Verify the STEP file is valid ISO-10303 (AP214/AP242) and retry"
              " with `detail_level='summary'`."
          )
      elif step_err_map.get("remediation"):
        err_payload["remediation"] = str(step_err_map["remediation"])
      return err_payload

    def _ensure_local_file_indexed(
        raw_fp: str,
        *,
        force_refresh: bool = False,
        adapter_override: str = "",
        set_active: bool = True,
    ) -> tuple[str, str, bool, bool] | dict[str, Any]:
      resolved_fp = os.path.abspath(os.path.expanduser(raw_fp))
      target_adp = adapter_override or req_adapter or "opensource"
      base_fp_doc_key = mdb.doc_key_for_path(target_adp, resolved_fp)
      if comp_filter:
        flt_digest = hashlib.sha256(
            comp_filter.lower().encode("utf-8")
        ).hexdigest()[:8]
        fp_doc_key = f"{base_fp_doc_key}:flt_{flt_digest}"
      else:
        fp_doc_key = base_fp_doc_key
      cached_fp = db_store.get_entry(
          conv_id, adapter=target_adp, doc_key=fp_doc_key
      )
      cur_fp = mdb.local_file_fingerprint(resolved_fp)
      can_reuse_cached = bool(
          not force_refresh
          and cached_fp is not None
          and not bool(cached_fp.get("is_dirty"))
          and cur_fp
          and str(cached_fp.get("source_fingerprint") or "") == cur_fp
          and not (
              detail_level == "faces"
              and str(cached_fp.get("detail_level") or "") != "faces"
              and not bool(cached_fp.get("faces_capped"))
          )
          and os.path.isfile(str(cached_fp.get("db_path") or ""))
      )
      if (
          can_reuse_cached
          and cached_fp is not None
          and str(cached_fp.get("detail_level") or "") != "faces"
      ):
        cached_total_faces = int(cached_fp.get("total_faces") or 0)
        if (
            detail_level == "faces"
            and cached_total_faces <= mdb.MAX_EXPLICIT_FACES
        ) or (
            detail_level == "auto"
            and queries_faces_table
            and not bool(cached_fp.get("faces_capped"))
            and cached_total_faces <= mdb.MAX_AUTO_FACES
        ):
          can_reuse_cached = False
      if can_reuse_cached:
        return (target_adp, fp_doc_key, True, False)

      low_fp = resolved_fp.lower()
      snap: dict[str, Any] | None = None
      step_err: dict[str, Any] = {}
      step_async: dict[str, Any] = {}
      local_shared_hit = False
      if low_fp.endswith((".step", ".stp")):
        cache_ctx = (
            mdb.bypass_step_snapshot_cache()
            if force_refresh
            else contextlib.nullcontext()
        )
        with cache_ctx:
          extract_step_fn = mdb.extract_step_to_snapshot
          is_default_step_extract = extract_step_fn is getattr(
              mdb, "_default_extract_step_to_snapshot", None
          )
          eff_max_faces = (
              mdb.MAX_EXPLICIT_FACES
              if detail_level == "faces"
              else mdb.MAX_AUTO_FACES
          )
          if is_default_step_extract:
            snap = mdb.extract_step_to_snapshot_async(
                resolved_fp,
                detail_level=detail_level,
                component_filter=comp_filter,
                max_faces=eff_max_faces,
                timeout_s=req_timeout_s,
                error_out=step_err,
                allow_async_handoff=True,
                sync_wait_s=req_sync_wait_s,
                async_handoff_out=step_async,
                conv_id=conv_id,
                adapter=target_adp,
                doc_key=fp_doc_key,
            )
          else:
            snap = extract_step_fn(
                resolved_fp,
                detail_level=detail_level,
                component_filter=comp_filter,
                max_faces=eff_max_faces,
                timeout_s=req_timeout_s,
                error_out=step_err,
            )
        if step_async and snap is None:
          return dict(step_async)
        if isinstance(snap, Mapping):
          snap_nm = snap.get("native_metadata")
          if isinstance(snap_nm, Mapping) and bool(
              snap_nm.get("snapshot_cache_hit")
          ):
            local_shared_hit = True
          if set_active:
            _record_xcaf_fallback_meta(snap)
      elif low_fp.endswith(".kicad_pcb"):
        snap = mdb.extract_kicad_pcb_to_snapshot(resolved_fp)
      if snap is None:
        return _enrich_local_step_error(step_err, raw_fp)
      db_store.write_snapshot(
          conv_id,
          target_adp,
          snap,
          doc_key=fp_doc_key,
          set_active=set_active,
      )
      return (target_adp, fp_doc_key, False, local_shared_hit)

    if req_job_id:
      poll_res = mdb.poll_step_extract_job(
          req_job_id, timeout_s=req_timeout_s, wait_s=req_sync_wait_s
      )
      poll_st = str(poll_res.get("status") or "").strip().lower()
      if poll_st == "completed" and isinstance(
          poll_res.get("snapshot"), Mapping
      ):
        polled_adp = str(poll_res.get("adapter") or req_adapter or "opensource")
        polled_doc_key = str(poll_res.get("doc_key") or "")
        if not polled_doc_key and poll_res.get("step_path"):
          polled_doc_key = mdb.doc_key_for_path(
              polled_adp, str(poll_res["step_path"])
          )
        db_store.write_snapshot(
            conv_id,
            polled_adp,
            poll_res["snapshot"],
            doc_key=polled_doc_key,
            set_active=True,
        )
        _record_xcaf_fallback_meta(poll_res["snapshot"])
        req_adapter = polled_adp
        eff_doc_key = polled_doc_key
        file_path = str(poll_res.get("step_path") or file_path)
        refresh = False
      elif poll_st == "error":
        return _enrich_local_step_error(
            poll_res, str(poll_res.get("file_path") or file_path or req_job_id)
        )
      else:
        return poll_res
    elif file_path:
      fp_res = _ensure_local_file_indexed(file_path, force_refresh=refresh)
      if isinstance(fp_res, dict):
        return fp_res
      req_adapter, eff_doc_key, file_cache_hit, shared_step_cache_hit = fp_res
      refresh = False

    existing = db_store.get_entry(
        conv_id, adapter=req_adapter, doc_key=eff_doc_key
    )
    eff_adapter = req_adapter or (
        str(existing["adapter"]) if existing is not None else ""
    )
    needs_extract = bool(
        eff_adapter
        and not file_path
        and not file_cache_hit
        and (
            refresh
            or existing is None
            or bool(existing.get("is_dirty"))
            or (
                detail_level == "faces"
                and str(existing.get("detail_level") or "") != "faces"
            )
            or bool(comp_filter)
        )
    )
    if needs_extract and eff_adapter in hub.adapters:
      adp_obj = hub.adapters[eff_adapter]
      extract_fn = getattr(adp_obj, "extract_model_snapshot", None)
      snap_out: dict[str, Any] | None = None
      if callable(extract_fn):
        extract_kwargs: dict[str, Any] = {
            "detail_level": detail_level,
            "component_filter": comp_filter,
            "max_faces": mdb.MAX_AUTO_FACES,
        }
        if req_timeout_s is not None:
          try:
            sig = inspect.signature(extract_fn)
            if "timeout_s" in sig.parameters or any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in sig.parameters.values()
            ):
              extract_kwargs["timeout_s"] = req_timeout_s
          except (TypeError, ValueError):
            pass
        try:
          snap_out = extract_fn(conv_id, **extract_kwargs)
        except Exception as exc:  # pylint: disable=broad-exception-caught
          return {
              "status": "error",
              "ok": False,
              "adapter": eff_adapter,
              "error": (
                  f"Native model DB extraction failed on {eff_adapter!r}: {exc}"
              ),
          }
      if isinstance(snap_out, Mapping):
        snap_status = str(snap_out.get("status") or "").strip().lower()
        if (
            (snap_status and snap_status not in ("ok", "success", "partial"))
            or bool(snap_out.get("busy"))
            or (
                isinstance(snap_out.get("ok"), bool)
                and not snap_out.get("ok")
                and "domain" not in snap_out
            )
        ):
          return dict(snap_out)
        if "domain" in snap_out and "metrology" not in snap_out:
          normalized = snap_out
        else:
          normalized = mdb.snapshot_from_tool_result(
              eff_adapter, "extract_model_snapshot", snap_out
          )
        if normalized is not None:
          existing = db_store.write_snapshot(conv_id, eff_adapter, normalized)

    if not eff_doc_key and existing is not None:
      eff_doc_key = str(existing["doc_key"])

    if action == "pin_baseline":
      return db_store.pin_baseline(
          conv_id,
          adapter=eff_adapter,
          doc_key=eff_doc_key,
      )

    if action == "diff":
      raw_scope = args.get("declared_scope")
      scope_list: list[str] | None = None
      if isinstance(raw_scope, str) and raw_scope.strip():
        scope_list = [raw_scope.strip()]
      elif isinstance(raw_scope, Sequence) and not isinstance(
          raw_scope, (str, bytes)
      ):
        scope_list = [str(s).strip() for s in raw_scope if str(s).strip()]
      tol_kwargs: dict[str, Any] = {
          "declared_scope": scope_list,
      }
      if args.get("shape_tolerance_pct") is not None:
        tol_kwargs["shape_tolerance_pct"] = float(args["shape_tolerance_pct"])
      if args.get("position_tolerance_mm") is not None:
        tol_kwargs["position_tolerance_mm"] = float(
            args["position_tolerance_mm"]
        )
      if baseline_file_path:
        if not eff_adapter or not eff_doc_key:
          return db_store.diff_last_revision(
              conv_id,
              adapter=eff_adapter,
              doc_key=eff_doc_key,
              **tol_kwargs,
          )
        base_res = _ensure_local_file_indexed(
            baseline_file_path,
            adapter_override="opensource",
            set_active=False,
        )
        if isinstance(base_res, dict):
          return base_res
        return db_store.diff_entries(
            conv_id,
            before_adapter=base_res[0],
            before_doc_key=base_res[1],
            after_adapter=eff_adapter,
            after_doc_key=eff_doc_key,
            **tol_kwargs,
        )
      diff_res = db_store.diff_last_revision(
          conv_id,
          adapter=eff_adapter,
          doc_key=eff_doc_key,
          **tol_kwargs,
      )
      if (
          file_path
          and isinstance(diff_res, dict)
          and diff_res.get("verdict") == "no_baseline"
      ):
        diff_res["message"] = (
            str(diff_res.get("message") or "").rstrip()
            + " To compare two differently named exports (e.g. rev_a.step ->"
            " rev_b.step), pass `baseline_file_path='<prior.step>'` (or use"
            " `gemcad_check_step(baseline_step_path=...)`)."
        ).strip()
      return diff_res

    if action != "schema" and isinstance(raw_queries, Mapping) and raw_queries:
      out_res = db_store.query_sql_batch(
          conv_id,
          raw_queries,
          adapter=eff_adapter,
          doc_key=eff_doc_key,
          max_rows=max_rows,
      )
    else:
      out_res = db_store.query_sql(
          conv_id,
          "" if action == "schema" else sql_text,
          adapter=eff_adapter,
          doc_key=eff_doc_key,
          max_rows=max_rows,
      )
    if isinstance(out_res, dict):
      if file_path:
        out_res["cache_hit"] = bool(file_cache_hit)
        if shared_step_cache_hit:
          out_res["shared_step_cache_hit"] = True
      elif not needs_extract and existing is not None:
        out_res["cache_hit"] = True
      else:
        out_res["cache_hit"] = False
      if xcaf_fallback_meta:
        out_res.update(xcaf_fallback_meta)
    return out_res

  return _handle_query_model_db


def make_post_tool_model_db_hook(
    db_store: model_db.ModelDbStore,
    *,
    get_cad_api_index: Callable[[], Any] = lambda: cad_api_index,
    get_model_db: Callable[[], Any] = lambda: model_db,
) -> Callable[[str, str, str, Mapping[str, Any], dict[str, Any]], None]:
  """Builds the post-tool hook for error hints and model DB snapshot updates."""

  def _post_tool_model_db_hook(
      conv_id: str,
      adapter_name: str,
      tool_name: str,
      req_args: Mapping[str, Any],
      result: dict[str, Any],
  ) -> None:
    del req_args
    api_idx = get_cad_api_index()
    mdb = get_model_db()
    status = str(result.get("status") or "").strip().lower()
    if api_idx is not None and status not in (
        "needs_setup",
        "needs_ssh_reconnect",
        "worker_unreachable",
        "blocked_external_egress",
    ):
      err_code_low = str(result.get("error_code") or "").strip().lower()
      has_result_error = bool(str(result.get("result_error") or "").strip())
      has_actionable_err_code = bool(
          err_code_low
          and err_code_low not in api_idx.SKIP_ERROR_HINT_ERROR_CODES
      )
      if (
          status in (
              "error",
              "lint_failed",
              "preflight_check_failed",
              "failed",
              "timeout",
          )
          or (isinstance(result.get("ok"), bool) and not result.get("ok"))
          or bool(result.get("preflight_lint_failed"))
          or has_result_error
          or has_actionable_err_code
          or (
              isinstance(result.get("runtime_introspection"), Mapping)
              and bool(result.get("runtime_introspection"))
          )
          or (
              isinstance(result.get("api_introspection"), Mapping)
              and bool(result.get("api_introspection"))
          )
      ):
        api_idx.maybe_attach_error_hints(adapter_name, tool_name, result)
    if status in (
        "error",
        "needs_ssh_reconnect",
        "worker_unreachable",
        "blocked_external_egress",
    ):
      return
    snap = mdb.snapshot_from_tool_result(adapter_name, tool_name, result)
    if snap is not None:
      if bool(snap.get("is_dirty")):
        existing_entry = db_store.get_entry(conv_id, adapter=adapter_name)
        raw_existing_rows = (
            existing_entry.get("row_counts")
            if isinstance(existing_entry, Mapping)
            else None
        )
        existing_rows: Mapping[str, Any] = (
            raw_existing_rows if isinstance(raw_existing_rows, Mapping) else {}
        )
        snap_doc_path = str(snap.get("doc_path") or "").strip()
        existing_doc_path = str(
            existing_entry.get("doc_path") or ""
            if isinstance(existing_entry, Mapping)
            else ""
        ).strip()
        same_doc = (not snap_doc_path) or (
            existing_doc_path.lower() == snap_doc_path.lower()
        )
        has_richer_existing = bool(
            existing_entry is not None
            and same_doc
            and any(
                int(existing_rows.get(tbl, 0) or 0) > 0
                for tbl in ("bodies", "components", "faces")
            )
        )
        if has_richer_existing:
          if tool_name in mdb.MUTATING_TOOL_NAMES:
            db_store.mark_dirty(conv_id, adapter_name, reason=tool_name)
          return
      saved = db_store.write_snapshot(conv_id, adapter_name, snap)
      result.setdefault(
          "model_db_hint",
          {
              "adapter": saved["adapter"],
              "revision": saved["revision"],
              "detail_level": saved["detail_level"],
              "row_counts": saved["row_counts"],
              "query_tool": "gemcad_query_model_db",
          },
      )
    elif tool_name in mdb.MUTATING_TOOL_NAMES:
      db_store.mark_dirty(conv_id, adapter_name, reason=tool_name)

  return _post_tool_model_db_hook
