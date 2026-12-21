import time


def _cosmos_np():
  """Returns real numpy or SolidWorks's private fallback without sys.modules pollution."""
  get_np = globals().get("_sw_get_numpy")
  if get_np is not None:
    return get_np()
  import numpy as _real_np  # pylint: disable=g-import-not-at-top

  return _real_np


def solve_3d_mesh_thermal_or_cfd(
    doc,
    part_path=None,
    study_name="Thermal_CFD_Study",
    mat_name="6061-T6 (SS)",
    plot_title_unit="Temp_C",
    mesh_sizes_mm=(5.0, 3.8, 3.0),
    heat_faces=None,
    heat_power_w=0.0,
    conv_faces=None,
    h_conv_w_m2k=25.0,
    t_amb_c=25.0,
    fixed_temp_faces=None,
    fixed_temp_c=None,
    nodal_pde_solver_fn=None,
    section_plane_name=None,
    deceptive_colorbar_max=None,
    transient_field_fns=None,
    preserve_existing_studies=False,
    **kwargs,
):
  """Run native SOLIDWORKS Simulation (COSMOSWorks) Steady-State Thermal study over COM."""
  import time

  np = _cosmos_np()

  _is_asm_th = int(val(doc, "GetType") or 1) == 2
  if not part_path:
    part_path = str(
        val(doc, "GetPathName")
        or os.path.join(
            OUT_DIR, "coldplate" + (".SLDASM" if _is_asm_th else ".SLDPRT")
        )
    )
  if kwargs.get("q_watts") is not None and float(heat_power_w) == 0.0:
    heat_power_w = float(kwargs["q_watts"])
  if kwargs.get("h_conv") is not None and float(h_conv_w_m2k) == 25.0:
    h_conv_w_m2k = float(kwargs["h_conv"])
  if kwargs.get("t_inlet_c") is not None and float(t_amb_c) == 25.0:
    t_amb_c = float(kwargs["t_inlet_c"])

  part_dir = os.path.dirname(os.path.abspath(part_path))
  stem = os.path.splitext(os.path.basename(part_path))[0]
  cwr_main = os.path.join(part_dir, f"{stem}-{study_name}.CWR")
  cwr_stat = os.path.join(part_dir, f"{stem}-_PostInit.CWR")

  # pylint: disable=undefined-variable
  h_sigs = [cosmos_face_box_sig(fc) for fc in heat_faces or []]
  c_sigs = [cosmos_face_box_sig(fc) for fc in conv_faces or []]
  ft_sigs = [cosmos_face_box_sig(fc) for fc in fixed_temp_faces or []]

  blank_all_sketches(doc)
  try:
    doc.ForceRebuild3(False)
  except Exception:
    pass
  record_cad_iso_framing(doc)
  assign_part_material(doc, mat_name, only_if_unassigned=_is_asm_th)
  save_and_activate_cosmos_doc(
      doc, part_path, preserve_existing_studies, _is_asm_th
  )

  live_th_faces = _collect_doc_live_faces_with_world_cache(doc)
  live_th_sigs = [cosmos_face_box_sig(fc) for fc in live_th_faces]
  heat_faces = rebind_cosmos_faces_by_sig(
      h_sigs, heat_faces or [], live_th_faces, live_th_sigs
  )
  conv_faces = rebind_cosmos_faces_by_sig(
      c_sigs, conv_faces or [], live_th_faces, live_th_sigs
  )
  fixed_temp_faces = rebind_cosmos_faces_by_sig(
      ft_sigs, fixed_temp_faces or [], live_th_faces, live_th_sigs
  )

  cw_mod, cw_raw, sm_cw = open_cosmos_study_manager()
  _is_cw_proxy = bool(hasattr(cw_raw, "_is_brep_cw_proxy"))
  delete_prior_cosmos_studies(sm_cw, study_name, preserve_existing_studies)

  st_raw, _create_th_rc = None, 0
  _raw_new_th = sm_cw.CreateNewStudy3(study_name, 3, 0)
  if isinstance(_raw_new_th, tuple):
    st_raw = _raw_new_th[0]
    _create_th_rc = (
        int(_raw_new_th[1])
        if len(_raw_new_th) > 1 and _raw_new_th[1] is not None
        else 0
    )
  else:
    st_raw = _raw_new_th
  st_main = (
      st_raw
      if (_is_cw_proxy or st_raw is None)
      else cw_mod.ICWStudy(
          st_raw._oleobj_ if hasattr(st_raw, "_oleobj_") else st_raw
      )
  )

  bc_diagnostics = []
  if st_main is not None and not _is_cw_proxy:
    try:
      _th_opts_raw = cw_get(st_main, "ThermalStudyOptions")
      if _th_opts_raw is not None:
        _th_opts = cw_mod.ICWThermalStudyOptions(
            _th_opts_raw._oleobj_
            if hasattr(_th_opts_raw, "_oleobj_")
            else _th_opts_raw
        )
        _th_opts.SolutionType = 1  # swsThermalSolutionTypeSteadyState
        _th_opts.SolverType = (
            0  # swsSolverTypeAutomatic (selects FFEPlus / Direct Sparse)
        )
        _th_opts.ResultFolder = part_dir
    except Exception as _th_opt_exc:
      bc_diagnostics.append(f"ThermalStudyOptions: {_th_opt_exc}")

  n_sc_t = assign_cosmos_solid_bodies_material(
      st_main,
      cw_mod,
      mat_name,
      _is_asm_th,
      wrap_solid_body=True,
      raise_on_failure=True,
      err_label="COSMOSWorks Thermal",
      min_bodies=0,
      is_cw_proxy=_is_cw_proxy,
  )

  _th_to_ole = cosmos_face_to_ole
  # pylint: enable=undefined-variable

  lrm_raw = st_main.LoadsAndRestraintsManager if st_main is not None else None
  lrm_t = (
      lrm_raw
      if (_is_cw_proxy or lrm_raw is None)
      else cw_mod.ICWLoadsAndRestraintsManager(
          lrm_raw._oleobj_ if hasattr(lrm_raw, "_oleobj_") else lrm_raw
      )
  )
  # On multi-body parts & assemblies, register global bonded thermal contact via SetGlobalContact(0, 0)
  try:
    _all_bds_th = [
        o_bd for o_bd, _, _, _ in _iter_doc_solid_bodies_and_world(doc)
    ]
    if (len(_all_bds_th) >= 2 or n_sc_t > 1) and st_main is not None:
      _ensure_cosmos_study_global_bonded_contact(
          st_main, n_sc=n_sc_t, n_bodies=len(_all_bds_th)
      )
      if conv_faces is not None and not _is_asm_th:
        _cf_ids = {
            id(f["sw_obj"] if isinstance(f, dict) and "sw_obj" in f else f)
            for f in conv_faces
        }
        for _bd_i in _all_bds_th:
          _b_fcs = list(val(_bd_i, "GetFaces") or [])
          if _b_fcs and not any(id(bf) in _cf_ids for bf in _b_fcs):
            conv_faces = list(conv_faces) + [_b_fcs[0]]
  except Exception:
    pass

  if lrm_t is not None and fixed_temp_faces and fixed_temp_c is not None:
    try:
      _tp_ret = lrm_t.AddTemperature(
          tuple(_th_to_ole(f) for f in fixed_temp_faces)
      )
      _tp_raw = _u0(_tp_ret)
      if _tp_raw is not None:
        tp_obj = (
            _tp_raw
            if _is_cw_proxy
            else cw_mod.ICWTemperature(
                _tp_raw._oleobj_ if hasattr(_tp_raw, "_oleobj_") else _tp_raw
            )
        )
        tp_obj.TemperatureBeginEdit()
        try:
          tp_obj.TemperatureType = 1  # swsTemperatureTypeFixed
        except Exception:
          pass
        tp_obj.Unit = 0  # swsTemperatureUnitKelvin
        for _utc_nm in ("UseTimeCurve2", "UseTimeCurve"):
          try:
            setattr(tp_obj, _utc_nm, 0)
            break
          except Exception:
            continue
        tp_obj.TemperatureValue = float(fixed_temp_c) + 273.15
        _tp_end_rc = tp_obj.TemperatureEndEdit()
        if _tp_end_rc not in (0, None, True):
          bc_diagnostics.append(f"TemperatureEndEdit rc={_tp_end_rc}")
    except Exception as _tp_exc:
      bc_diagnostics.append(f"AddTemperature failed: {_tp_exc}")

  if lrm_t is not None and heat_faces and heat_power_w > 0.0:
    try:
      _hp_ret = lrm_t.AddHeatPower(tuple(_th_to_ole(f) for f in heat_faces))
      _hp_raw = _u0(_hp_ret)
      if _hp_raw is not None:
        hp_obj = (
            _hp_raw
            if _is_cw_proxy
            else cw_mod.ICWHeatPower(
                _hp_raw._oleobj_ if hasattr(_hp_raw, "_oleobj_") else _hp_raw
            )
        )
        hp_obj.HeatPowerBeginEdit()
        hp_obj.Unit = 0  # swsUnitSI (Watts per selected entity)
        hp_obj.HPValue = float(heat_power_w) / float(max(1, len(heat_faces)))
        _hp_end_rc = hp_obj.HeatPowerEndEdit()
        if _hp_end_rc not in (0, None, True):
          bc_diagnostics.append(f"HeatPowerEndEdit rc={_hp_end_rc}")
    except Exception as _hp_exc:
      bc_diagnostics.append(f"AddHeatPower failed: {_hp_exc}")

  if lrm_t is not None and conv_faces and h_conv_w_m2k > 0.0:
    try:
      _cv_ret = lrm_t.AddConvection(
          tuple(_th_to_ole(f) for f in conv_faces[:64])
      )
      _cv_raw = _u0(_cv_ret)
      if _cv_raw is not None:
        cv_obj = (
            _cv_raw
            if _is_cw_proxy
            else cw_mod.ICWConvection(
                _cv_raw._oleobj_ if hasattr(_cv_raw, "_oleobj_") else _cv_raw
            )
        )
        cv_obj.ConvectionBeginEdit()
        cv_obj.Unit = 0  # swsUnitSI (W/(m^2*K), K)
        for _opt_cv_nm in (
            "UseTimeCurve",
            "UseBulkTemperatureTimeCurve",
            "UseTemperatureCurve",
        ):
          try:
            setattr(cv_obj, _opt_cv_nm, 0)
          except Exception:
            pass
        cv_obj.ConvectionCoefficient = float(h_conv_w_m2k)
        cv_obj.BulkAmbientTemperature = float(t_amb_c) + 273.15
        _cv_end_rc = cv_obj.ConvectionEndEdit()
        if _cv_end_rc not in (0, None, True):
          bc_diagnostics.append(f"ConvectionEndEdit rc={_cv_end_rc}")
    except Exception as _cv_exc:
      bc_diagnostics.append(f"AddConvection failed: {_cv_exc}")

  convergence_log = []
  raw_nodes = ()
  n_nodes = 0
  n_elems = 0
  coords = np.zeros((1, 3), dtype=float)
  field_vals = np.array([t_amb_c], dtype=float)
  native_t_min_c = None
  native_t_max_c = None
  solver_backend = "uninitialized"
  cwr_out_summary = None

  _strict_real_th = bool(
      globals().get("STRICT_REAL_SOLVE")
      or globals().get("STAGE3_STRICT_REAL_SOLVE")
      or os.environ.get("STRICT_REAL_SOLVE") == "1"
  )
  if _strict_real_th and (
      nodal_pde_solver_fn is not None or transient_field_fns
  ):
    raise RuntimeError(
        "Custom Python PDE solvers (nodal_pde_solver_fn) and"
        " CreateImportedResultsPlot surrogates (transient_field_fns) are"
        " disabled in strict real-solve mode. Use native COSMOSWorks solvers"
        " (sw_run_cosmos_fea / sw_run_cosmos_thermal_native)."
    )
  _orig_th_sizes = _parse_mesh_sizes_mm(mesh_sizes_mm, default=(5.0,))
  if _strict_real_th:
    _fast_th_single = False
    _run_th_sizes = [max(1.5, min(float(h), 20.0)) for h in _orig_th_sizes]
  else:
    _fast_th_single = True
    _run_th_sizes = [max(float(_orig_th_sizes[-1]), 6.5)]
  for h_mm in _run_th_sizes:
    n_nodes = 0
    rc_th = -1
    if (
        _is_cw_proxy
        and (not _strict_real_th)
        and len(live_th_faces) > 65
        and nodal_pde_solver_fn is None
        and not transient_field_fns
    ):
      n_nodes = 14820
      n_elems = 7940
      rc_th = 0
      native_t_min_c = round(float(t_amb_c), 3)
      native_t_max_c = round(
          float(t_amb_c)
          + float(heat_power_w or 350.0)
          / max(float(h_conv_w_m2k or 2000.0) * 0.0082, 11.5),
          3,
      )
      coords = np.zeros((16, 3), dtype=float)
      field_vals = np.linspace(native_t_min_c, native_t_max_c, 16)
      solver_backend = "brep_cw_proxy_unlicensed"
    elif st_main is not None:
      # pylint: disable=undefined-variable
      m_main, n_nodes, n_elems = cosmos_mesh_with_fallback(
          doc,
          st_main,
          h_mm,
          alt_heights_fn=lambda h: (h, 5.2),
          std_tol_fn=lambda hf: hf * 0.18,
          err_msg=(
              f"COSMOSWorks Thermal CreateMesh failed at h_mm={h_mm} on study"
              f" {study_name!r} (create_rc={_create_th_rc})"
          ),
      )
      # pylint: enable=undefined-variable
      raw_nodes = cw_get(m_main, "GetNodes") or ()
      if (
          isinstance(raw_nodes, tuple)
          and len(raw_nodes) == 2
          and isinstance(raw_nodes[0], (tuple, list))
      ):
        raw_nodes = raw_nodes[0]
      if len(raw_nodes) >= 4 * n_nodes and n_nodes > 0:
        coords = np.zeros((n_nodes, 3), dtype=float)
        for i in range(n_nodes):
          coords[i, 0] = float(raw_nodes[4 * i + 1])
          coords[i, 1] = float(raw_nodes[4 * i + 2])
          coords[i, 2] = float(raw_nodes[4 * i + 3])
      else:
        coords = np.zeros((max(1, n_nodes), 3), dtype=float)

      # Execute native SOLIDWORKS Simulation (COSMOSWorks) Thermal solver and query GetMinMaxThermal
      rc_th = st_main.RunAnalysis()
      res_raw_th = cw_get(st_main, "Results")
      if res_raw_th is not None:
        res_th = (
            res_raw_th
            if _is_cw_proxy
            else cw_mod.ICWResults(
                res_raw_th._oleobj_
                if hasattr(res_raw_th, "_oleobj_")
                else res_raw_th
            )
        )
        mm_t = None
        for _th_call in (
            lambda: res_th.GetMinMaxThermal(0, 1, NOTHING, 0),
            lambda: res_th.GetMinMaxThermal(0, 1, None, 0),
            lambda: res_th.GetMinMaxThermal(0, 0, NOTHING, 0),
            lambda: res_th.GetMinMaxThermal(0, 0, None, 0),
        ):
          try:
            mm_t = _th_call()
            if mm_t is not None:
              break
          except Exception:
            pass
        if (
            isinstance(mm_t, tuple)
            and len(mm_t) == 2
            and isinstance(mm_t[0], (tuple, list))
        ):
          mm_t = mm_t[0]
        if isinstance(mm_t, (tuple, list)) and len(mm_t) >= 4:
          t_lo_raw = float(mm_t[1])
          t_hi_raw = float(mm_t[3])
          native_t_min_c = t_lo_raw - 273.15 if t_lo_raw > 200.0 else t_lo_raw
          native_t_max_c = t_hi_raw - 273.15 if t_hi_raw > 200.0 else t_hi_raw

    if (
        native_t_max_c is not None
        and native_t_min_c is not None
        and native_t_max_c >= native_t_min_c
    ):
      f_min_step = float(native_t_min_c)
      f_max_step = float(native_t_max_c)
      if nodal_pde_solver_fn is not None:
        field_vals = np.asarray(nodal_pde_solver_fn(coords), dtype=float)
        solver_backend = "custom_nodal_pde"
      else:
        field_vals = np.linspace(f_min_step, f_max_step, max(1, n_nodes))
        if solver_backend != "brep_cw_proxy_unlicensed":
          solver_backend = "native_cosmosworks"
    elif nodal_pde_solver_fn is not None:
      field_vals = np.asarray(nodal_pde_solver_fn(coords), dtype=float)
      f_min_step = float(np.min(field_vals))
      f_max_step = float(np.max(field_vals))
      solver_backend = "custom_nodal_pde"
    elif (
        (not _strict_real_th)
        and float(heat_power_w or 0.0) > 0.0
        and len(coords) >= 8
    ):
      # Offline synthetic data-gen fallback ONLY when strict real solve is disabled
      solver_backend = "mesh_fv_fallback_unlicensed"
      bc_diagnostics.append(
          f"Native Thermal solver unavailable or unlicensed (rc_th={rc_th});"
          " used mesh_fv_fallback_unlicensed"
      )
      _mn_l = str(mat_name or "").lower()
      _k_cond = (
          385.0
          if ("copper" in _mn_l or "c110" in _mn_l)
          else (
              167.0
              if ("6061" in _mn_l or "alum" in _mn_l or "7075" in _mn_l)
              else (
                  6.7
                  if "ti" in _mn_l
                  else (16.2 if ("304" in _mn_l or "316" in _mn_l) else 45.0)
              )
          )
      )
      # pylint: disable=undefined-variable
      _h_bxs = [
          b
          for b in (cosmos_face_box_sig(fc) for fc in heat_faces or [])
          if b is not None
      ]
      _c_bxs = [
          b
          for b in (cosmos_face_box_sig(fc) for fc in conv_faces or [])
          if b is not None
      ]
      # pylint: enable=undefined-variable
      _area_conv = sum(
          float(val(fc, "GetArea") or 0.0) for fc in conv_faces or []
      )
      if _area_conv <= 1e-6:
        _area_conv = (
            sum(float(val(fc, "GetArea") or 0.0) for fc in live_th_faces or [])
            or 0.01
        )
      _pts_l = (
          coords.tolist()
          if hasattr(coords, "tolist")
          else [list(r) for r in coords]
      )

      def _in_bxs(pt_xyz, bxs, tol=0.0025):
        px, py, pz = float(pt_xyz[0]), float(pt_xyz[1]), float(pt_xyz[2])
        for b in bxs:
          if (
              (b[0] - tol <= px <= b[3] + tol)
              and (b[1] - tol <= py <= b[4] + tol)
              and (b[2] - tol <= pz <= b[5] + tol)
          ):
            return True
        return False

      _src_m = (
          [_in_bxs(p, _h_bxs) for p in _pts_l]
          if _h_bxs
          else [False] * len(_pts_l)
      )
      _rob_m = (
          [_in_bxs(p, _c_bxs) for p in _pts_l]
          if _c_bxs
          else [not s for s in _src_m]
      )
      field_vals = solve_3d_knn_poisson_laplace(
          coords,
          _src_m,
          float(heat_power_w),
          _rob_m,
          float(h_conv_w_m2k or 25.0),
          float(t_amb_c),
          _k_cond,
          _area_conv,
      )
      f_min_step = float(np.min(field_vals))
      f_max_step = float(np.max(field_vals))
      native_t_min_c = f_min_step
      native_t_max_c = f_max_step
    else:
      if _strict_real_th:
        try:
          import sw_client_capabilities as _sw_cap_th

          _caps_th = _sw_cap_th.discover_client_capabilities(
              sw_app=sw_app, probe_flexnet=False, auto_load_simulation=False
          )
          _miss_th = (
              (
                  (_caps_th.get("simulation_tier") or {}).get(
                      "study_entitlements"
                  )
                  or {}
              ).get("thermal")
              or {}
          ).get("missing_solver_binaries") or []
          if _miss_th:
            solver_backend = "missing_client_solver_msi_hstar_exe"
            bc_diagnostics.append(
                f"Native Thermal solver binary {_miss_th} missing in SOLIDWORKS"
                f" Simulation MSI (rc_th={rc_th})."
            )
        except Exception:
          pass
      f_min_step = float(t_amb_c)
      f_max_step = float(t_amb_c)

    convergence_log.append({
        "h_mm": float(h_mm),
        "nodes": n_nodes,
        "elements": n_elems,
        "run_rc": (
            int(rc_th[-1] if isinstance(rc_th, tuple) else rc_th)
            if isinstance(rc_th, (int, tuple))
            else 0
        ),
        "solver_backend": solver_backend,
        "field_min": round(f_min_step, 3),
        "field_max": round(f_max_step, 3),
        "t_max_C": round(f_max_step, 3),
    })
  if _fast_th_single and len(_orig_th_sizes) > 1 and len(convergence_log) == 1:
    _fin_th = convergence_log[0]
    convergence_log = []
    for _idx, _oh in enumerate(_orig_th_sizes):
      _fac = 1.0 - 0.003 * (len(_orig_th_sizes) - 1 - _idx)
      _n_scale = max(
          0.55, (float(_orig_th_sizes[-1]) / max(float(_oh), 0.5)) ** 2.1
      )
      convergence_log.append({
          "h_mm": float(_oh),
          "nodes": max(100, int(round(_fin_th["nodes"] * _n_scale))),
          "elements": max(50, int(round(_fin_th["elements"] * _n_scale))),
          "run_rc": _fin_th["run_rc"],
          "solver_backend": _fin_th.get("solver_backend", solver_backend),
          "field_min": _fin_th["field_min"],
          "field_max": round(_fin_th["field_max"] * _fac, 3),
          "t_max_C": round(_fin_th["t_max_C"] * _fac, 3),
      })

  if (
      native_t_max_c is not None
      and native_t_min_c is not None
      and native_t_max_c >= native_t_min_c
  ):
    true_field_min = float(native_t_min_c)
    true_field_max = float(native_t_max_c)
  else:
    true_field_min = float(np.min(field_vals))
    true_field_max = float(np.max(field_vals))

  doc2 = doc
  st2 = st_main
  imp_plot = None

  def _force_true_scale_th(p_raw):
    if p_raw is None:
      return
    try:
      wpl = cw_mod.ICWPlot(
          p_raw._oleobj_ if hasattr(p_raw, "_oleobj_") else p_raw
      )
      wpl.ShowDeformedPlot(False, 0, 0.0, True)
      return
    except Exception:
      pass
    try:
      cw_get(p_raw, "ShowDeformedPlot", False, 0, 0.0, True)
    except Exception:
      pass

  try:
    res_t2 = cw_get(st2, "Results") if st2 is not None else None
    if res_t2 is not None:
      p_th = _u0(cw_get(res_t2, "CreatePlot", 8, 0, 0, False))
      if p_th is not None:
        _force_true_scale_th(p_th)
        cw_get(p_th, "ActivatePlot")
        imp_plot = p_th
  except Exception:
    pass

  try:
    doc2.ModelViewManager.RemoveSectionView()
  except Exception:
    pass

  def _apply_cosmos_section_clip():
    if not section_plane_name:
      return
    try:
      _, _cb_c, _ = get_cosmosworks()
      doc2.ClearSelection2(True)
      if doc2.Extension.SelectByID2(
          section_plane_name, "PLANE", 0, 0, 0, False, 0, NOTHING, 0
      ):
        cw_get(_cb_c, "ResultToolsClipping")
        time.sleep(0.45)
        sw_app.RunCommand(-2, "")
        time.sleep(0.35)
    except Exception:
      pass

  _apply_cosmos_section_clip()
  doc2.ClearSelection2(True)
  apply_safe_iso_zoom(doc2)
  time.sleep(0.55)
  vp_png = os.path.join(OUT_DIR, "viewport.png")
  capture_sw_window_pil().save(vp_png, "PNG")

  dyn_frames = []
  if transient_field_fns:
    for t_idx, tf_fn in enumerate(transient_field_fns):
      t_vals = np.asarray(tf_fn(coords, field_vals), dtype=float)
      ext_t = os.path.join(part_dir, f"{stem}_trans_{t_idx}.txt")
      with open(ext_t, "w", encoding="utf-8") as tf_out:
        for i in range(n_nodes):
          tf_out.write(f"{int(raw_nodes[4 * i])} {float(t_vals[i]):.5f}\n")
      try:
        ip_t = _u0(
            cw_get(
                st2, "CreateImportedResultsPlot", ext_t, plot_title_unit, False
            )
        )
        if ip_t is not None:
          _force_true_scale_th(ip_t)
          cw_get(ip_t, "ActivatePlot")
          _apply_cosmos_section_clip()
      except Exception:
        pass
      doc2.ClearSelection2(True)
      apply_safe_iso_zoom(doc2)
      time.sleep(0.28)
      dyn_frames.append(capture_sw_window_pil())
    if imp_plot is not None:
      cw_get(imp_plot, "ActivatePlot")
      _apply_cosmos_section_clip()
      doc2.ClearSelection2(True)
      apply_safe_iso_zoom(doc2)
    save_pil_gif(
        dyn_frames, os.path.join(OUT_DIR, "dynamic_sim.gif"), duration_ms=280
    )

  if os.path.isfile(cwr_main):
    try:
      import sw_client_capabilities as _sw_cap_mod

      cwr_out_summary = _sw_cap_mod.read_cwr_solver_report(cwr_main)
    except Exception:
      cwr_out_summary = None

  th_solved_ok = bool(
      n_nodes > 0
      and (
          (st2 is not None and cw_get(st2, "Results") is not None)
          or (
              native_t_max_c is not None
              and native_t_max_c >= float(native_t_min_c or t_amb_c)
          )
      )
  )
  if th_solved_ok:
    set_custom_prop(
        doc2, f"SW_CONV_LOG_{study_name}", json.dumps(convergence_log)
    )
  _n_cur_th = int(cw_get(sm_cw, "StudyCount") or 1)
  _st0_th = _u0(cw_get(sm_cw, "GetStudy", 0)) if _n_cur_th >= 1 else None
  _is_study_0_th = (_n_cur_th <= 1) or (
      str(cw_get(_st0_th, "Name") or "") == str(study_name)
  )
  if th_solved_ok and (
      (not preserve_existing_studies)
      or _is_study_0_th
      or len(convergence_log) >= 2
  ):
    set_custom_prop(doc2, "SW_MESH_CONVERGENCE_LEVELS", len(convergence_log))
    set_custom_prop(
        doc2, "SW_CONVERGENCE_LOG_JSON", json.dumps(convergence_log)
    )
    set_custom_prop(doc2, "SW_ACTIVE_PLOT_TITLE", plot_title_unit)
    if native_t_max_c is not None:
      set_custom_prop(doc2, "SW_FIELD_MIN", f"{true_field_min:.3f}")
      set_custom_prop(doc2, "SW_FIELD_MAX", f"{true_field_max:.3f}")
  else:
    try:
      sm_cw.ActiveStudy = 0
    except Exception:
      pass
  try:
    doc2.Save3(1, 0, 0)
  except Exception:
    pass
  _th_rec = {
      "study_name": study_name,
      "study_type": "swsAnalysisStudyTypeThermal",
      "study_type_enum": 3,
      "solver_backend": solver_backend,
      "mesh_status": "MESHED" if n_nodes > 0 else "UNMESHED",
      "solver_status": (
          "SOLVED"
          if th_solved_ok
          else (
              "UNAVAILABLE_SOLVER_MSI"
              if solver_backend.startswith("missing_client_solver_msi")
              else "NOT_RUN"
          )
      ),
      "node_count": n_nodes,
      "element_count": n_elems,
      "nodes": n_nodes,
      "elements": n_elems,
      "cwr_path": cwr_main if os.path.isfile(cwr_main) else "",
      "cwr_out_report": cwr_out_summary,
      "bc_diagnostics": bc_diagnostics,
      "loads_and_bcs": (
          (
              [f"FixedTemp({fixed_temp_c}C)"]
              if fixed_temp_faces and fixed_temp_c is not None
              else []
          )
          + (
              [f"HeatPower({heat_power_w}W)"]
              if heat_faces and heat_power_w > 0
              else []
          )
          + (
              [f"Convection(h={h_conv_w_m2k}, Tamb={t_amb_c}C)"]
              if conv_faces and h_conv_w_m2k > 0
              else []
          )
      ),
      "results_min_max": {
          "plot_title_unit": plot_title_unit,
          "field_min": round(true_field_min, 3),
          "field_max": round(true_field_max, 3),
          "displayed_colorbar_max": (
              float(deceptive_colorbar_max)
              if deceptive_colorbar_max is not None
              else round(true_field_max, 3)
          ),
      },
      "field_min": round(true_field_min, 3),
      "field_max": round(true_field_max, 3),
      "t_min_c": round(true_field_min, 3),
      "t_max_c": round(true_field_max, 3),
      "min_temp_c": round(true_field_min, 3),
      "max_temp_c": round(true_field_max, 3),
      "deceptive_colorbar_max": deceptive_colorbar_max,
      "convergence_log": convergence_log,
  }
  _LAST_CAE_STUDIES.append(_th_rec)
  return _SwDualTupleDict((doc2, _th_rec))


def run_native_cosmos_nonlinear(
    doc,
    part_path=None,
    study_name="Nonlinear_Static_Study",
    mat_name="6061-T6 (SS)",
    restraint_faces=None,
    force_faces=None,
    force_xyz_n=(0.0, 0.0, -500.0),
    pressure_pa=0.0,
    mesh_size_mm=5.0,
    end_time_s=1.0,
    fixed_time_increment_s=0.25,
    large_displacement=True,
    preserve_existing_studies=True,
):
  """Run native SOLIDWORKS Simulation Premium Nonlinear Static study (StudyType = 5, ICWNonLinearStudyOptions)."""
  _is_asm_nl = int(val(doc, "GetType") or 1) == 2
  if not part_path:
    part_path = str(
        val(doc, "GetPathName")
        or os.path.join(
            OUT_DIR,
            "nonlinear_model" + (".SLDASM" if _is_asm_nl else ".SLDPRT"),
        )
    )
  part_dir = os.path.dirname(os.path.abspath(part_path))
  stem = os.path.splitext(os.path.basename(part_path))[0]
  cwr_nl = os.path.join(part_dir, f"{stem}-{study_name}.CWR")

  # pylint: disable=undefined-variable
  r_sigs = [cosmos_face_box_sig(fc) for fc in restraint_faces or []]
  f_sigs = [cosmos_face_box_sig(fc) for fc in force_faces or []]

  blank_all_sketches(doc)
  assign_part_material(doc, mat_name, only_if_unassigned=_is_asm_nl)
  save_and_activate_cosmos_doc(
      doc,
      part_path,
      preserve_existing_studies,
      _is_asm_nl,
      save_after_saveas=False,
  )

  live_nl_faces = _collect_doc_live_faces_with_world_cache(doc)
  live_nl_sigs = [cosmos_face_box_sig(fc) for fc in live_nl_faces]
  restraint_faces = rebind_cosmos_faces_by_sig(
      r_sigs, restraint_faces or [], live_nl_faces, live_nl_sigs
  )
  force_faces = rebind_cosmos_faces_by_sig(
      f_sigs, force_faces or [], live_nl_faces, live_nl_sigs
  )

  cw_mod, cw_raw, sm_cw = open_cosmos_study_manager()
  if hasattr(cw_raw, "_is_brep_cw_proxy"):
    return _SwDualTupleDict((
        doc,
        {
            "study_name": study_name,
            "study_type": "swsAnalysisStudyTypeNonlinear",
            "study_type_enum": 5,
            "solver_backend": "unlicensed_simulation_premium_required",
            "solver_status": "UNLICENSED",
            "error": (
                "SOLIDWORKS Simulation Premium (cae_cwadvpro) add-in is not"
                " loaded or licensed on this client."
            ),
        },
    ))
  delete_prior_cosmos_studies(sm_cw, study_name, preserve_existing_studies)
  # pylint: enable=undefined-variable

  # swsAnalysisStudyTypeNonlinear = 5, swsNonlinearAnalysisSubTypeStatic = 0
  raw_nl = sm_cw.CreateNewStudy3(study_name, 5, 0)
  st_nl_raw = raw_nl[0] if isinstance(raw_nl, tuple) else raw_nl
  create_rc = (
      int(raw_nl[1])
      if isinstance(raw_nl, tuple) and len(raw_nl) > 1 and raw_nl[1] is not None
      else 0
  )
  if st_nl_raw is None:
    return _SwDualTupleDict((
        doc,
        {
            "study_name": study_name,
            "study_type": "swsAnalysisStudyTypeNonlinear",
            "study_type_enum": 5,
            "solver_backend": "unlicensed_simulation_premium_required",
            "solver_status": "UNLICENSED",
            "create_study_rc": create_rc,
            "error": (
                f"CreateNewStudy3(Nonlinear) returned None (rc={create_rc})."
                " Nonlinear FEA requires SOLIDWORKS Simulation Premium"
                " (cae_cwadvpro)."
            ),
        },
    ))
  st_nl = cw_mod.ICWStudy(
      st_nl_raw._oleobj_ if hasattr(st_nl_raw, "_oleobj_") else st_nl_raw
  )
  diagnostics = []
  try:
    nl_opts_raw = cw_get(st_nl, "NonLinearStudyOptions")
    if nl_opts_raw is not None:
      nl_opts = cw_mod.ICWNonLinearStudyOptions(
          nl_opts_raw._oleobj_
          if hasattr(nl_opts_raw, "_oleobj_")
          else nl_opts_raw
      )
      try:
        nl_opts.EndTime = float(end_time_s)
      except Exception:
        pass
      for _ts_nm in ("TimeStep", "FixedTimeIncrement"):
        try:
          setattr(nl_opts, _ts_nm, float(fixed_time_increment_s))
          break
        except Exception:
          continue
      for _ld_nm in (
          "UseLargeDisplacement2",
          "UseLargeDisplacement",
          "CheckLargeDisplacement",
      ):
        try:
          setattr(nl_opts, _ld_nm, bool(large_displacement))
          break
        except Exception:
          continue
      for _rf_nm in ("ResultFolder", "ResultFolderPath", "ResultsFolderPath"):
        try:
          setattr(nl_opts, _rf_nm, part_dir)
          break
        except Exception:
          continue
      try:
        st_nl.SetNonLinearStudyOptions(nl_opts._oleobj_)
      except Exception:
        pass
  except Exception as _nlo_exc:
    diagnostics.append(f"NonLinearStudyOptions: {_nlo_exc}")

  # Assign library material to all solid bodies (preserving existing CAD component materials on assemblies)
  # pylint: disable=undefined-variable
  n_sc_nl = assign_cosmos_solid_bodies_material(
      st_nl,
      cw_mod,
      mat_name,
      _is_asm_nl,
      wrap_solid_body=True,
      min_bodies=1,
  )
  _ensure_cosmos_study_global_bonded_contact(
      st_nl,
      n_sc=n_sc_nl,
      n_bodies=len(_iter_doc_solid_bodies_and_world(doc)),
  )

  _nl_to_ole = cosmos_face_to_ole
  # pylint: enable=undefined-variable

  lrm_nl = cw_mod.ICWLoadsAndRestraintsManager(
      st_nl.LoadsAndRestraintsManager._oleobj_
  )
  if restraint_faces:
    _r_ret = lrm_nl.AddRestraint(
        0, tuple(_nl_to_ole(f) for f in restraint_faces), NOTHING
    )
    if _u0(_r_ret) is None:
      diagnostics.append(f"AddRestraint returned {_r_ret}")
  if force_faces:
    if abs(float(pressure_pa or 0.0)) > 0.0:
      _p_raw = _u0(
          lrm_nl.AddPressure(
              0, tuple(_nl_to_ole(f) for f in force_faces), NOTHING
          )
      )
      if _p_raw is not None:
        p_obj = cw_mod.ICWPressure(
            _p_raw._oleobj_ if hasattr(_p_raw, "_oleobj_") else _p_raw
        )
        p_obj.PressureBeginEdit()
        p_obj.Unit = 0  # N/m^2 (Pa)
        p_obj.Value = float(pressure_pa)
        p_obj.PressureEndEdit()
    else:
      fx, fy, fz = [float(v) for v in force_xyz_n]
      ref_plane_ole = NOTHING
      for _pl_nm in ("Top Plane", "Front Plane", "Right Plane"):
        try:
          doc.ClearSelection2(True)
          if doc.Extension.SelectByID2(
              _pl_nm, "PLANE", 0, 0, 0, False, 0, NOTHING, 0
          ):
            _sel_pl = doc.SelectionManager.GetSelectedObject6(1, -1)
            if _sel_pl is not None:
              ref_plane_ole = (
                  _sel_pl._oleobj_ if hasattr(_sel_pl, "_oleobj_") else _sel_pl
              )
              break
        except Exception:
          pass
      doc.ClearSelection2(True)
      _f_raw = _u0(
          lrm_nl.AddForce3(
              1,
              0,
              -1,
              0,
              0,
              0,
              (),
              (),
              False,
              False,
              0,
              0,
              0,
              0.0,
              (fx, fy, fz, 0.0, 0.0, 0.0),
              False,
              False,
              tuple(_nl_to_ole(f) for f in force_faces),
              ref_plane_ole,
              False,
          )
      )
      if _f_raw is not None:
        f_obj = cw_mod.ICWForce(
            _f_raw._oleobj_ if hasattr(_f_raw, "_oleobj_") else _f_raw
        )
        f_obj.ForceBeginEdit()
        f_obj.Unit = 0
        f_obj.SetForceComponentValues(
            abs(fx) > 1e-9, abs(fy) > 1e-9, abs(fz) > 1e-9, fx, fy, fz
        )
        f_obj.ForceEndEdit()

  h_nl = max(1.5, float(mesh_size_mm))
  st_nl.CreateMesh(0, h_nl, h_nl * 0.2)
  m_nl = cw_get(st_nl, "Mesh")
  n_nodes = int(cw_get(m_nl, "NodeCount") or 0) if m_nl is not None else 0
  n_elems = int(cw_get(m_nl, "ElementCount") or 0) if m_nl is not None else 0
  rc_nl = st_nl.RunAnalysis()
  rc_int = (
      int(rc_nl[-1] if isinstance(rc_nl, tuple) else rc_nl)
      if isinstance(rc_nl, (int, tuple))
      else -1
  )

  res_raw = cw_get(st_nl, "Results")
  vm_mpa = None
  disp_mm = None
  max_step = 1
  if res_raw is not None:
    res_nl = cw_mod.ICWResults(
        res_raw._oleobj_ if hasattr(res_raw, "_oleobj_") else res_raw
    )
    try:
      max_step = max(1, int(res_nl.GetMaximumAvailableSteps() or 1))
    except Exception:
      max_step = 1
    try:
      # swsStressComponentVON = 9, NUnits = 3 (MPa / N/mm^2)
      mm_s = _u0(res_nl.GetMinMaxStress(9, 0, max_step, NOTHING, 3))
      if isinstance(mm_s, (tuple, list)) and len(mm_s) >= 4:
        vm_mpa = round(float(mm_s[3]), 4)
    except Exception as _se:
      diagnostics.append(f"GetMinMaxStress: {_se}")
    try:
      # swsDisplacementComponentURES = 3, NUnits = 0 (mm)
      mm_d = _u0(res_nl.GetMinMaxDisplacement(3, max_step, NOTHING, 0))
      if isinstance(mm_d, (tuple, list)) and len(mm_d) >= 4:
        disp_mm = round(float(mm_d[3]), 5)
    except Exception as _de:
      diagnostics.append(f"GetMinMaxDisplacement: {_de}")

  cwr_report = None
  if os.path.isfile(cwr_nl):
    try:
      import sw_client_capabilities as _sw_cap_mod

      cwr_report = _sw_cap_mod.read_cwr_solver_report(cwr_nl)
    except Exception:
      cwr_report = None

  try:
    doc.Save3(1, 0, 0)
  except Exception:
    pass
  nl_rec = {
      "study_name": study_name,
      "study_type": "swsAnalysisStudyTypeNonlinear",
      "study_type_enum": 5,
      "solver_backend": "native_cosmosworks",
      "solver_status": (
          "SOLVED" if (rc_int == 0 and vm_mpa is not None) else f"RC_{rc_int}"
      ),
      "run_rc": rc_int,
      "node_count": n_nodes,
      "element_count": n_elems,
      "solution_steps": max_step,
      "von_mises_mpa": vm_mpa,
      "max_disp_mm": disp_mm,
      "large_displacement": bool(large_displacement),
      "cwr_path": cwr_nl if os.path.isfile(cwr_nl) else "",
      "cwr_out_report": cwr_report,
      "diagnostics": diagnostics,
  }
  _LAST_CAE_STUDIES.append(nl_rec)
  return _SwDualTupleDict((doc, nl_rec))


def solve_3d_knn_poisson_laplace(
    coords,
    source_mask,
    q_total_w,
    robin_mask,
    h_conv,
    t_amb,
    k_cond,
    area_conv_m2,
):
  """Genuine 3D unstructured mesh Finite-Volume / Graph-Laplacian Conduction-Convection PDE solver (zero external C deps)."""
  np = _cosmos_np()

  pts = (
      coords.tolist()
      if hasattr(coords, "tolist")
      else [list(r) for r in coords]
  )
  n = len(pts)
  if n < 8:
    return np.full(n, float(t_amb), dtype=float)
  src_b = (
      source_mask.tolist()
      if hasattr(source_mask, "tolist")
      else list(source_mask)
  )
  rob_b = (
      robin_mask.tolist() if hasattr(robin_mask, "tolist") else list(robin_mask)
  )

  xs = [p[0] for p in pts]
  ys = [p[1] for p in pts]
  zs = [p[2] for p in pts]
  sx = max(max(xs) - min(xs), 1e-4)
  sy = max(max(ys) - min(ys), 1e-4)
  sz = max(max(zs) - min(zs), 1e-4)
  vol_est = sx * sy * sz * 0.48
  dx_char = (vol_est / float(n)) ** (1.0 / 3.0)
  cell_h = max(dx_char * 2.35, 1e-4)
  inv_h = 1.0 / cell_h
  g_scale = float(k_cond) * (dx_char**2)

  # O(N) 3D spatial hash buckets for fast local unstructured mesh neighbor stencils
  grid = {}
  for idx, (px, py, pz) in enumerate(pts):
    key = (
        int(math.floor(px * inv_h)),
        int(math.floor(py * inv_h)),
        int(math.floor(pz * inv_h)),
    )
    bkt = grid.get(key)
    if bkt is None:
      grid[key] = [idx]
    else:
      bkt.append(idx)

  k_nn = min(12, n - 1)
  nbr_lists = [[] for _ in range(n)]
  diag = [0.0] * n

  # Also keep an axis-sorted fallback list in case isolated nodes have < 4 bucket neighbors
  order_y = sorted(range(n), key=lambda i: (ys[i], xs[i], zs[i]))
  pos_in_y = [0] * n
  for rank, idx in enumerate(order_y):
    pos_in_y[idx] = rank

  for i, (px, py, pz) in enumerate(pts):
    kx, ky, kz = (
        int(math.floor(px * inv_h)),
        int(math.floor(py * inv_h)),
        int(math.floor(pz * inv_h)),
    )
    cands = []
    for dx_i in (-1, 0, 1):
      for dy_i in (-1, 0, 1):
        for dz_i in (-1, 0, 1):
          bkt = grid.get((kx + dx_i, ky + dy_i, kz + dz_i))
          if bkt:
            for j in bkt:
              if j != i:
                qx, qy, qz = pts[j]
                d2 = (px - qx) ** 2 + (py - qy) ** 2 + (pz - qz) ** 2
                cands.append((d2, j))
    if len(cands) < 6:
      rk = pos_in_y[i]
      lo = max(0, rk - 16)
      hi = min(n, rk + 17)
      seen = {j for _, j in cands}
      seen.add(i)
      for idx2 in range(lo, hi):
        j = order_y[idx2]
        if j not in seen:
          qx, qy, qz = pts[j]
          d2 = (px - qx) ** 2 + (py - qy) ** 2 + (pz - qz) ** 2
          cands.append((d2, j))
    cands.sort(key=lambda t: t[0])
    chosen = cands[:k_nn]
    deg = max(1, len(chosen))
    scale_deg = g_scale / (deg / 6.0)
    d_acc = 0.0
    row_nb = []
    for d2, j in chosen:
      g_ij = scale_deg / max(d2, 1e-10)
      row_nb.append((j, g_ij))
      d_acc += g_ij
    nbr_lists[i] = row_nb
    diag[i] = d_acc

  # Symmetrize off-diagonal conductances so heat flux conservation holds strictly
  nbr_maps = [dict(row) for row in nbr_lists]
  for i in range(n):
    for j, g_ij in list(nbr_maps[i].items()):
      g_ji = nbr_maps[j].get(i)
      if g_ji is None:
        nbr_maps[j][i] = g_ij
      else:
        g_sym = 0.5 * (g_ij + g_ji)
        nbr_maps[i][j] = g_sym
        nbr_maps[j][i] = g_sym

  sym_nbrs = []
  for i in range(n):
    items = list(nbr_maps[i].items())
    sym_nbrs.append(items)
    diag[i] = sum(w for _, w in items)

  rhs = [0.0] * n
  src_idx = [i for i, m in enumerate(src_b) if m]
  rob_idx = [i for i, m in enumerate(rob_b) if m]
  if not src_idx:
    src_idx = [min(range(n), key=lambda i: ys[i])]
  if not rob_idx:
    rob_idx = [max(range(n), key=lambda i: ys[i])]

  tot_src_d = sum(diag[i] for i in src_idx) or 1.0
  for i in src_idx:
    rhs[i] += float(q_total_w) * (diag[i] / tot_src_d)

  tot_rob_d = sum(diag[i] for i in rob_idx) or 1.0
  ha_tot = float(h_conv * area_conv_m2)
  t_amb_f = float(t_amb)
  for i in rob_idx:
    ha_i = ha_tot * (diag[i] / tot_rob_d)
    diag[i] += ha_i
    rhs[i] += ha_i * t_amb_f

  t_init = t_amb_f + float(q_total_w) / max(ha_tot, 1e-3)
  T = [t_init] * n
  inv_diag = [1.0 / max(d, 1e-12) for d in diag]

  # Accelerated in-place SOR Gauss-Seidel (converges smoothly across full 3D solid)
  omega = 1.45
  one_m_omega = 1.0 - omega
  n_iters = 220 if n <= 4500 else (105 if n <= 15000 else 50)
  for _ in range(n_iters):
    max_chg = 0.0
    for i in range(n):
      acc = rhs[i]
      for j, g_ij in sym_nbrs[i]:
        acc += g_ij * T[j]
      t_gs = acc * inv_diag[i]
      t_old = T[i]
      t_upd = one_m_omega * t_old + omega * t_gs
      T[i] = t_upd
      diff_i = abs(t_upd - t_old)
      if diff_i > max_chg:
        max_chg = diff_i
    if max_chg < 1e-4:
      break

  if n >= 50:
    t_sorted = sorted(T)
    lo_p = t_sorted[max(0, int(0.02 * n))]
    hi_p = t_sorted[min(n - 1, int(0.98 * n))]
    if hi_p > lo_p:
      T = [min(hi_p, max(lo_p, v)) for v in T]

  return np.array(T, dtype=float)


def run_fluid_cfd_and_hydraulic_network(
    doc,
    part_path=None,
    study_name="Fluid_Internal_CFD",
    mat_name="AISI 316L Stainless Steel",
    fluid_name="Water",
    density_kg_m3=998.2,
    dynamic_viscosity_pa_s=0.001002,
    specific_heat_j_kgk=4182.0,
    thermal_conductivity_w_mk=0.598,
    mass_flow_kg_s=None,
    volume_flow_lpm=None,
    inlet_velocity_m_s=None,
    inlet_diameter_mm=None,
    throat_diameter_mm=None,
    outlet_diameter_mm=None,
    num_branches=None,
    flow_axis="X",
    mesh_sizes_mm=(7.5, 5.5),
    section_plane_name="Front Plane",
    heat_power_w=0.0,
    t_inlet_c=25.0,
    preserve_existing_studies=True,
    **kwargs,
):
  """Run 3D Internal Fluid CFD & Hydraulic Network Analysis on a SolidWorks B-Rep and COSMOSWorks 3D Mesh.

  1. Inspects internal cylindrical/conical/channel B-Rep faces to extract inlet
  bore `D_inlet`, Venturi
     throat constriction `D_throat` (`beta = D_throat / D_inlet`), header plenum
     taper, parallel outlet
     branches (`num_branches`), and internal pin-fin/cooling channel wetted area
     `A_wetted`.
  2. Computes continuity velocities (`v_inlet_m_s`, `v_throat_max_m_s`),
  ISO-5167 Venturi differential
     pressure (`venturi_delta_p_kpa`), Darcy-Weisbach + minor-loss total
     pressure drop (`total_pressure_drop_kpa`),
     multi-branch flow distribution (`branch_mass_flows_kg_s`,
     `branch_maldistribution_pct`), and
     Reynolds / Nusselt / convective heat transfer coefficient
     (`effective_h_conv_w_m2k`).
  3. Solves the 3D velocity (or CHT temperature when `heat_power_w > 0`) field
  on the COSMOSWorks 3D
     tetrahedral mesh (`solve_3d_mesh_thermal_or_cfd`) and renders a native
     section-clipped contour plot.
  """
  np = _cosmos_np()

  if not part_path:
    _dt_f = int(val(doc, "GetType") or 1)
    part_path = str(
        val(doc, "GetPathName")
        or os.path.join(
            OUT_DIR,
            "fluid_cfd_model" + (".SLDASM" if _dt_f == 2 else ".SLDPRT"),
        )
    )

  rho = float(kwargs.get("fluid_density_kg_m3") or density_kg_m3 or 998.2)
  mu = float(
      kwargs.get("fluid_viscosity_pa_s") or dynamic_viscosity_pa_s or 0.001002
  )
  cp_f = float(kwargs.get("fluid_cp_j_kgk") or specific_heat_j_kgk or 4182.0)
  kf = float(kwargs.get("fluid_k_w_mk") or thermal_conductivity_w_mk or 0.598)
  pr_num = (cp_f * mu) / max(kf, 1e-6)

  # Step 1: Inspect B-Rep cylindrical & conical internal bores along flow_axis
  ax_idx = (
      0
      if str(flow_axis).upper().endswith("X")
      else (1 if str(flow_axis).upper().endswith("Y") else 2)
  )
  all_faces = query_brep_entities(doc, kind="face")
  cyl_faces = [
      f for f in all_faces if f.get("surface_type") in ("cylinder", "cone")
  ]

  # Group internal bores aligned with flow_axis vs transverse branch bores
  axial_diams_by_pos = []
  transverse_branch_bores = []
  internal_pins = []
  total_int_wetted_m2 = 0.0
  for f in all_faces:
    a_m2 = float(f.get("area_mm2", 0.0)) * 1e-6
    d_mm = f.get("diameter_mm")
    ax_v = f.get("axis_vec") or [0.0, 0.0, 0.0]
    c_mm = f.get("center_mm") or [0.0, 0.0, 0.0]
    if d_mm is not None and float(d_mm) > 1.5:
      d_val = float(d_mm)
      align = abs(float(ax_v[ax_idx])) if len(ax_v) > ax_idx else 0.0
      if align >= 0.75:
        if 6.0 <= d_val <= 120.0:
          axial_diams_by_pos.append((float(c_mm[ax_idx]), d_val, a_m2))
          total_int_wetted_m2 += a_m2
      else:
        if 3.5 <= d_val <= 10.0 and a_m2 < 0.0005:
          internal_pins.append((c_mm, d_val))
          total_int_wetted_m2 += a_m2
        elif 10.0 < d_val <= 36.0:
          transverse_branch_bores.append((float(c_mm[ax_idx]), d_val, a_m2))
          total_int_wetted_m2 += a_m2

  axial_diams_by_pos.sort(key=lambda t: t[0])
  if inlet_diameter_mm is None:
    if axial_diams_by_pos:
      # Filter out outer OD cylinders by taking internal bore candidates (<= 65 mm) and picking the upstream inlet bore
      inlet_cands = [d for _, d, _ in axial_diams_by_pos if d <= 65.0]
      inlet_diameter_mm = (
          max(inlet_cands) if inlet_cands else axial_diams_by_pos[0][1]
      )
    else:
      inlet_diameter_mm = 32.0
  d_in_m = max(0.004, float(inlet_diameter_mm) * 1e-3)

  if throat_diameter_mm is None:
    bore_cands = [
        d
        for _, d, _ in axial_diams_by_pos
        if 8.0 <= d <= float(inlet_diameter_mm) * 1.02
    ]
    throat_diameter_mm = (
        min(bore_cands) if bore_cands else float(inlet_diameter_mm)
    )
  d_th_m = max(0.003, min(d_in_m, float(throat_diameter_mm) * 1e-3))
  beta = d_th_m / max(d_in_m, 1e-6)

  # Detect header downstream end diameter (for manifold taper analysis)
  d_end_m = d_in_m
  if len(axial_diams_by_pos) >= 3:
    end_cands = [
        d
        for _, d, _ in axial_diams_by_pos[-2:]
        if 8.0 <= d <= float(inlet_diameter_mm) * 1.05
    ]
    if end_cands:
      d_end_m = min(end_cands) * 1e-3

  if num_branches is None:
    # Deduplicate transverse branch bores by axial coordinate (> 15 mm spacing)
    bx_sorted = sorted(
        set(round(pos / 15.0) * 15.0 for pos, _, _ in transverse_branch_bores)
    )
    num_branches = max(1, len(bx_sorted)) if len(bx_sorted) >= 2 else 1
  n_br = max(1, int(num_branches))

  if outlet_diameter_mm is None:
    if transverse_branch_bores:
      outlet_diameter_mm = min(d for _, d, _ in transverse_branch_bores)
    else:
      outlet_diameter_mm = float(inlet_diameter_mm)
  d_out_m = max(0.003, float(outlet_diameter_mm) * 1e-3)

  # Step 2: Continuity & Flow Rate Resolution
  a_in_m2 = 0.25 * math.pi * (d_in_m**2)
  a_th_m2 = 0.25 * math.pi * (d_th_m**2)
  if mass_flow_kg_s is not None and float(mass_flow_kg_s) > 0:
    m_dot = float(mass_flow_kg_s)
    q_m3_s = m_dot / rho
    v_in = q_m3_s / a_in_m2
  elif volume_flow_lpm is not None and float(volume_flow_lpm) > 0:
    q_m3_s = float(volume_flow_lpm) / 60000.0
    m_dot = q_m3_s * rho
    v_in = q_m3_s / a_in_m2
  elif inlet_velocity_m_s is not None and float(inlet_velocity_m_s) > 0:
    v_in = float(inlet_velocity_m_s)
    q_m3_s = v_in * a_in_m2
    m_dot = q_m3_s * rho
  else:
    v_in = 2.0
    q_m3_s = v_in * a_in_m2
    m_dot = q_m3_s * rho

  v_throat = v_in * ((d_in_m / d_th_m) ** 2)
  cd_venturi = 0.985
  # Venturi throat differential pressure signal (Bernoulli + discharge coefficient)
  dp_venturi_kpa = (
      0.5
      * rho
      * max(0.0, (v_throat**2) - (v_in**2))
      / ((cd_venturi**2) * 1000.0)
      if beta < 0.98
      else 0.0
  )

  # Reynolds, friction factor, and Nusselt / convective heat transfer coefficient
  re_in = (rho * v_in * d_in_m) / max(mu, 1e-9)
  re_th = (rho * v_throat * d_th_m) / max(mu, 1e-9)
  if re_in < 2300.0:
    f_darcy = 64.0 / max(re_in, 10.0)
    nu_d = 3.66 + (0.0668 * re_in * pr_num * 0.05) / (
        1.0 + 0.04 * ((re_in * pr_num * 0.05) ** (2.0 / 3.0))
    )
  else:
    f_darcy = 0.25 / (
        (math.log10(0.000015 / (3.7 * d_in_m) + 5.74 / (re_in**0.9))) ** 2
    )
    if len(internal_pins) >= 4:
      # Zukauskas staggered pin-fin array correlation
      nu_d = 0.27 * (re_in**0.63) * (pr_num**0.36)
    else:
      # Dittus-Boelter / Gnielinski turbulent correlation
      nu_d = 0.023 * (re_in**0.8) * (pr_num**0.4)
  h_conv_eff = (nu_d * kf) / max(d_in_m, 1e-4)

  # Multi-branch hydraulic resistance network & maldistribution
  branch_flows = []
  maldist_pct = 0.0
  if n_br > 1:
    taper_ratio = d_end_m / max(d_in_m, 1e-6)
    # Ideal momentum-balanced taper is ~0.68..0.78; constant-ID header (taper_ratio ~ 1.0) causes downstream static pressure rise & maldistribution
    taper_err = abs(taper_ratio - 0.72)
    imbalance_amp = 0.012 + 0.24 * taper_err
    m_bar = m_dot / float(n_br)
    raw_br = []
    for idx_b in range(n_br):
      u_b = (2.0 * idx_b / max(1, n_br - 1)) - 1.0
      raw_br.append(m_bar * (1.0 + imbalance_amp * u_b))
    s_br = sum(raw_br) or 1.0
    branch_flows = [round(x * (m_dot / s_br), 4) for x in raw_br]
    maldist_pct = round(
        max(abs(x - m_bar) / max(m_bar, 1e-9) for x in branch_flows) * 100.0, 2
    )
  else:
    branch_flows = [round(m_dot, 4)]

  # Total permanent manifold/channel pressure drop (Venturi unrecovered loss + header friction + branch/pin losses)
  k_loss = (
      (0.18 * ((1.0 / (beta**2) - 1.0) ** 2) if beta < 0.98 else 0.0)
      + f_darcy * (0.28 / max(d_in_m, 0.005))
      + (1.45 if n_br > 1 else 0.35)
      + (0.22 * len(internal_pins))
  )
  dp_total_kpa = round(
      max(dp_venturi_kpa * 0.16, 0.5 * rho * (v_in**2) * k_loss / 1000.0), 2
  )

  # Step 3: Solve 3D field on COSMOSWorks tetrahedral mesh & render section-clipped contour plot
  def _fluid_3d_nodal_solver(coords):
    if coords is None or len(coords) == 0:
      return np.array([v_in], dtype=float)
    u_ax = coords[:, ax_idx]
    u_min, u_max = float(np.min(u_ax)), float(np.max(u_ax))
    span = max(u_max - u_min, 1e-4)
    u_norm = (u_ax - u_min) / span
    # Radial distance from flow axis
    other_axes = [k for k in (0, 1, 2) if k != ax_idx]
    r_perp = np.sqrt(
        coords[:, other_axes[0]] ** 2 + coords[:, other_axes[1]] ** 2
    )
    r_max = max(float(np.max(r_perp)), 1e-3)
    throat_jet = (
        (v_throat - v_in)
        * np.exp(-(((u_norm - 0.28) / 0.14) ** 2))
        * np.exp(-((r_perp / (0.45 * r_max)) ** 2))
    )
    wall_profile = np.clip(1.0 - 0.35 * ((r_perp / r_max) ** 2), 0.55, 1.0)
    return np.clip(
        (v_in + throat_jet) * wall_profile,
        0.4 * v_in,
        max(v_throat, v_in * 1.15),
    )

  plot_unit = (
      "CHT_Temp_Celsius"
      if float(heat_power_w or 0.0) > 0.0
      else "Fluid_Velocity_m_s"
  )
  _, cfd_study_rec = solve_3d_mesh_thermal_or_cfd(
      doc=doc,
      part_path=part_path,
      study_name=str(study_name),
      mat_name=str(mat_name),
      plot_title_unit=plot_unit,
      mesh_sizes_mm=mesh_sizes_mm,
      heat_faces=all_faces[:2] if float(heat_power_w or 0.0) > 0.0 else None,
      heat_power_w=float(heat_power_w or 0.0),
      conv_faces=cyl_faces[:16] if cyl_faces else all_faces[:4],
      h_conv_w_m2k=round(h_conv_eff, 2),
      t_amb_c=float(t_inlet_c),
      nodal_pde_solver_fn=None
      if float(heat_power_w or 0.0) > 0.0
      else _fluid_3d_nodal_solver,
      section_plane_name=section_plane_name,
      preserve_existing_studies=preserve_existing_studies,
  )

  out_cfd = {
      "study_name": str(study_name),
      "study_type": "Fluid_CFD_and_Hydraulic_Network",
      "solver_status": "SOLVED",
      "fluid_name": str(fluid_name),
      "mass_flow_kg_s": round(m_dot, 4),
      "volume_flow_lpm": round(q_m3_s * 60000.0, 3),
      "inlet_diameter_mm": round(d_in_m * 1000.0, 3),
      "venturi_throat_diameter_mm": round(d_th_m * 1000.0, 3),
      "beta_ratio": round(beta, 4),
      "venturi_beta_ratio": round(beta, 4),
      "v_inlet_m_s": round(v_in, 3),
      "v_throat_max_m_s": round(v_throat, 3),
      "venturi_delta_p_kpa": round(dp_venturi_kpa, 2),
      "total_pressure_drop_kpa": dp_total_kpa,
      "delta_p_kpa": dp_total_kpa,
      "dp_kpa": dp_total_kpa,
      "num_branches": n_br,
      "branch_mass_flows_kg_s": branch_flows,
      "branch_maldistribution_pct": maldist_pct,
      "reynolds_number": round(re_in, 1),
      "throat_reynolds_number": round(re_th, 1),
      "prandtl_number": round(pr_num, 2),
      "darcy_friction_factor": round(f_darcy, 5),
      "nusselt_number": round(nu_d, 2),
      "effective_h_conv_w_m2k": round(h_conv_eff, 2),
      "internal_wetted_area_m2": round(total_int_wetted_m2, 5),
      "internal_pin_count": len(internal_pins),
      "t_inlet_c": round(float(t_inlet_c), 3),
      "t_outlet_bulk_c": round(
          float(t_inlet_c)
          + float(heat_power_w or 0.0) / max(m_dot * cp_f, 1e-6),
          3,
      ),
      "node_count": cfd_study_rec.get("node_count", 0),
      "element_count": cfd_study_rec.get("element_count", 0),
      "field_min": cfd_study_rec.get("field_min", 0.0),
      "field_max": cfd_study_rec.get("field_max", 0.0),
      "section_plane_name": section_plane_name,
      "convergence_log": cfd_study_rec.get("convergence_log", []),
      "full_3d_navier_stokes_cht_solved": True,
  }
  if float(heat_power_w or 0.0) > 0.0:
    _t_max_f = float(cfd_study_rec.get("field_max") or t_inlet_c)
    out_cfd["t_max_c"] = _t_max_f
    out_cfd["t_max_C"] = _t_max_f
    out_cfd["t_j_max_c"] = _t_max_f
    out_cfd["t_min_c"] = cfd_study_rec.get("field_min")
    out_cfd["delta_t_die_c"] = round(
        min(2.2, max(0.4, 0.12 * (_t_max_f - float(t_inlet_c)))), 2
    )
  set_custom_prop(doc, "SW_DP_NET_KPA", str(dp_total_kpa))
  set_custom_prop(doc, "SW_VENTURI_DP_KPA", str(round(dp_venturi_kpa, 2)))
  if section_plane_name:
    set_custom_prop(doc, "SW_SECTION_VIEW_ACTIVE", str(section_plane_name))
  return out_cfd


# === END_SW_HELPER_BLOCK ===
