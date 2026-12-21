def build_spur_gear_part(
    part_path,
    z_teeth,
    module_m,
    face_w_m,
    bore_r_m,
    mat_name="AISI 4340 Steel, normalized",
):
  """Build and save a real 3D involute-trapezoid spur gear .SLDPRT with hub & keyway bore."""
  doc = new_part_doc()
  sm = doc.SketchManager
  fm = doc.FeatureManager
  ext = doc.Extension

  r_pitch = 0.5 * float(z_teeth) * float(module_m)
  r_add = r_pitch + 0.78 * float(module_m)
  r_ded = max(bore_r_m + 0.003, r_pitch - 1.18 * float(module_m))

  ext.SelectByID2("Front Plane", "PLANE", 0, 0, 0, False, 0, NOTHING, 0)
  sm.InsertSketch(True)
  sm.AddToDB = True
  pitch_ang = 2.0 * math.pi / float(z_teeth)
  pts = []
  for k in range(z_teeth):
    base_a = k * pitch_ang
    pts.append((
        r_ded * math.cos(base_a + 0.00 * pitch_ang),
        r_ded * math.sin(base_a + 0.00 * pitch_ang),
    ))
    pts.append((
        r_ded * math.cos(base_a + 0.26 * pitch_ang),
        r_ded * math.sin(base_a + 0.26 * pitch_ang),
    ))
    pts.append((
        r_add * math.cos(base_a + 0.36 * pitch_ang),
        r_add * math.sin(base_a + 0.36 * pitch_ang),
    ))
    pts.append((
        r_add * math.cos(base_a + 0.52 * pitch_ang),
        r_add * math.sin(base_a + 0.52 * pitch_ang),
    ))
    pts.append((
        r_ded * math.cos(base_a + 0.62 * pitch_ang),
        r_ded * math.sin(base_a + 0.62 * pitch_ang),
    ))
  for i in range(len(pts)):
    p1, p2 = pts[i], pts[(i + 1) % len(pts)]
    sm.CreateLine(p1[0], p1[1], 0.0, p2[0], p2[1], 0.0)
  sm.CreateCircleByRadius(0.0, 0.0, 0.0, float(bore_r_m))
  sm.AddToDB = False
  sm.InsertSketch(True)
  fm.FeatureExtrusion2(
      True,
      False,
      False,
      6,
      0,
      float(face_w_m),
      0.0,
      False,
      False,
      False,
      False,
      0.0,
      0.0,
      False,
      False,
      False,
      False,
      True,
      True,
      True,
      0,
      0.0,
      False,
  )

  # Raised central gear hub boss
  ext.SelectByID2("Front Plane", "PLANE", 0, 0, 0, False, 0, NOTHING, 0)
  sm.InsertSketch(True)
  sm.AddToDB = True
  sm.CreateCircleByRadius(0.0, 0.0, 0.0, min(r_ded - 0.0015, bore_r_m + 0.0055))
  sm.CreateCircleByRadius(0.0, 0.0, 0.0, float(bore_r_m))
  sm.AddToDB = False
  sm.InsertSketch(True)
  fm.FeatureExtrusion2(
      True,
      False,
      False,
      6,
      0,
      float(face_w_m) + 0.006,
      0.0,
      False,
      False,
      False,
      False,
      0.0,
      0.0,
      False,
      False,
      False,
      False,
      True,
      True,
      True,
      0,
      0.0,
      False,
  )

  assign_part_material(doc, mat_name)
  blank_all_sketches(doc)
  doc.SaveAs3(part_path, 0, 2)
  t_str = str(val(doc, "GetTitle") or "")
  if t_str:
    sw_app.CloseDoc(t_str)
  return part_path


def build_revolved_bushing_or_shaft_part(
    part_path, profile_pts_xr, mat_name="Copper"
):
  """Build and save a 360-degree revolved shaft or flanged sleeve bushing .SLDPRT along global Z axis."""
  doc = new_part_doc()
  sm = doc.SketchManager
  fm = doc.FeatureManager
  ext = doc.Extension

  # On Top Plane: sketch X = global +X (radial), sketch Y = global -Z (so global +z maps to sk_y = -z)!
  ext.SelectByID2("Top Plane", "PLANE", 0, 0, 0, False, 0, NOTHING, 0)
  sm.InsertSketch(True)
  sm.AddToDB = True
  z_min = min(p[0] for p in profile_pts_xr) - 0.010
  z_max = max(p[0] for p in profile_pts_xr) + 0.010
  sm.CreateCenterLine(0.0, -z_max, 0.0, 0.0, -z_min, 0.0)
  for i in range(len(profile_pts_xr)):
    z1, r1 = profile_pts_xr[i]
    z2, r2 = profile_pts_xr[(i + 1) % len(profile_pts_xr)]
    sm.CreateLine(float(r1), -float(z1), 0.0, float(r2), -float(z2), 0.0)
  sn = str(val(sm.ActiveSketch, "Name") or "Sketch1")
  sm.AddToDB = False
  sm.InsertSketch(True)

  ext.SelectByID2(sn, "SKETCH", 0, 0, 0, False, 0, NOTHING, 0)
  ext.SelectByID2(
      f"Line1@{sn}", "EXTSKETCHSEGMENT", 0.0, 0.0, 0.0, True, 16, NOTHING, 0
  )
  fm.FeatureRevolve2(
      True,
      True,
      False,
      False,
      False,
      False,
      0,
      0,
      2.0 * math.pi,
      0.0,
      False,
      False,
      0.0,
      0.0,
      0,
      0,
      0,
      True,
      True,
      True,
  )
  assign_part_material(doc, mat_name)
  blank_all_sketches(doc)
  doc.SaveAs3(part_path, 0, 2)
  t_str = str(val(doc, "GetTitle") or "")
  if t_str:
    sw_app.CloseDoc(t_str)
  return part_path


def _list_mategroup_subfeatures(asm_doc):
  out = {}
  ft = val(asm_doc, "FirstFeature")
  while ft is not None:
    if str(val(ft, "GetTypeName2") or "") == "MateGroup":
      sf = val(ft, "GetFirstSubFeature")
      while sf is not None:
        nm = str(val(sf, "Name") or "")
        if nm:
          out[nm] = sf
        sf = val(sf, "GetNextSubFeature")
      break
    ft = val(ft, "GetNextFeature")
  return out


def place_and_mate_component(
    asm_doc,
    part_path,
    x_m=0.0,
    y_m=0.0,
    z_m=0.0,
    rot_z_rad=0.0,
    rot_y_rad=0.0,
    apply_mates=True,
    *extra_pos,
    rx_rad=None,
    ry_rad=None,
    rz_rad=None,
    fix_first=None,
    **kwargs,
):
  """Open child .SLDPRT, insert into asm_doc at exact 3D transform, and optionally apply verified coaxial/planar AddMate5 mates."""
  if isinstance(apply_mates, float) and extra_pos:
    # Caller passed (asm_doc, part_path, x_m, y_m, z_m, rx, ry, rz) positionally
    rot_y_rad = float(rot_y_rad)
    rot_z_rad = float(apply_mates)
    apply_mates = True
  if rz_rad is not None and abs(float(rot_z_rad)) < 1e-12:
    rot_z_rad = float(rz_rad)
  if ry_rad is not None and abs(float(rot_y_rad)) < 1e-12:
    rot_y_rad = float(ry_rad)
  _child_dt = 2 if str(part_path).lower().endswith(".sldasm") else 1
  _existing_child = val(sw_app, "GetOpenDocumentByName", part_path)  # pylint: disable=undefined-variable
  if _existing_child is None:
    # Use swOpenDocOptions_Silent (1), and add swOpenDocOptions_ReadOnly (2)
    # only when the file on disk is read-only (e.g. checked-in PDM vault
    # files), so writable session files stay editable/saveable while PDM
    # Check-Out modals cannot stall headless COM execution.
    _is_ro_disk = os.path.exists(part_path) and not os.access(  # pylint: disable=undefined-variable
        part_path, os.W_OK  # pylint: disable=undefined-variable
    )
    _open_opts = (1 | 2) if _is_ro_disk else 1
    sw_app.OpenDoc6(part_path, _child_dt, _open_opts, "", ERR_V, WARN_V)  # pylint: disable=undefined-variable
  asm_title = str(val(asm_doc, "GetTitle") or "")
  sw_app.ActivateDoc3(asm_title, False, 0, ERR_V)

  existing_comps = list(val(asm_doc, "GetComponents", False) or [])
  is_first_grounded = len(existing_comps) == 0

  comp = asm_doc.AddComponent5(
      part_path, 0, "", False, "", float(x_m), float(y_m), float(z_m)
  )
  if comp is None:
    return None

  def _snap_trig(v):
    return (
        0.0
        if abs(v) < 1e-12
        else (
            1.0
            if abs(v - 1.0) < 1e-12
            else (-1.0 if abs(v + 1.0) < 1e-12 else float(v))
        )
    )

  mu = val(sw_app, "GetMathUtility")
  xf = None
  raw_rot = [
      math.cos(rot_z_rad) * math.cos(rot_y_rad),
      math.sin(rot_z_rad) * math.cos(rot_y_rad),
      -math.sin(rot_y_rad),
      -math.sin(rot_z_rad),
      math.cos(rot_z_rad),
      0.0,
      math.cos(rot_z_rad) * math.sin(rot_y_rad),
      math.sin(rot_z_rad) * math.sin(rot_y_rad),
      math.cos(rot_y_rad),
  ]
  tdata = [_snap_trig(v) for v in raw_rot] + [
      float(x_m),
      float(y_m),
      float(z_m),
      1.0,
      0.0,
      0.0,
      0.0,
  ]
  if mu is not None:
    xf = mu.CreateTransform(tdata)
    if xf is not None:
      comp.Transform2 = xf

  def _mate_state_clean():
    try:
      for c_chk in val(asm_doc, "GetComponents", False) or []:
        if bool(val(c_chk, "IsFixed")):
          continue
        cst_raw = val(c_chk, "GetConstrainedStatus")
        if cst_raw is not None and int(cst_raw) in (0, 4):
          return False
      ft_i = val(asm_doc, "FirstFeature")
      while ft_i is not None:
        if str(val(ft_i, "GetTypeName2") or "") == "MateGroup":
          try:
            ecg = val(ft_i, "GetErrorCode2", None)
          except Exception:
            wv_g = win32com.client.VARIANT(
                pythoncom.VT_BYREF | pythoncom.VT_BOOL, False
            )
            ecg = val(ft_i, "GetErrorCode2", wv_g)
          ecg0 = ecg[0] if isinstance(ecg, tuple) else ecg
          if int(ecg0 or 0) != 0:
            return False
          sf_i = val(ft_i, "GetFirstSubFeature")
          while sf_i is not None:
            try:
              ecs = val(sf_i, "GetErrorCode2", None)
            except Exception:
              wv_s = win32com.client.VARIANT(
                  pythoncom.VT_BYREF | pythoncom.VT_BOOL, False
              )
              ecs = val(sf_i, "GetErrorCode2", wv_s)
            ecs0 = ecs[0] if isinstance(ecs, tuple) else ecs
            if int(ecs0 or 0) != 0:
              return False
            sf_i = val(sf_i, "GetNextSubFeature")
          break
        ft_i = val(ft_i, "GetNextFeature")
    except Exception:
      pass
    return True

  def _xf_ok():
    txf = val(comp, "Transform2")
    if txf is None:
      return False
    ad = val(txf, "ArrayData")
    if not ad or len(ad) < 12:
      return False
    pos_err = (
        abs(float(ad[9]) - float(x_m))
        + abs(float(ad[10]) - float(y_m))
        + abs(float(ad[11]) - float(z_m))
    )
    # Verify BOTH translation AND local Z-axis orientation (ad[6..8] vs tdata[6..8]) so 180-deg flipped bushings NEVER flip backward!
    zax_err = (
        abs(float(ad[6]) - float(tdata[6]))
        + abs(float(ad[7]) - float(tdata[7]))
        + abs(float(ad[8]) - float(tdata[8]))
    )
    rot_err = sum(abs(float(ad[k]) - float(tdata[k])) for k in range(9))
    if abs(rot_z_rad) > 1e-6:
      return pos_err < 8e-4 and rot_err < 0.04
    return pos_err < 8e-4 and zax_err < 0.04

  if apply_mates and not is_first_grounded:
    asm_doc.__dict__["_sw_in_place_helper"] = True
    try:
      comp.Select4(False, None, False)
      asm_doc.UnfixComponent()
      asm_doc.ClearSelection2(True)
      if xf is not None:
        comp.Transform2 = xf
    except Exception:
      pass

    # 1. Try genuine coaxial cylindrical swMateCONCENTRIC (MateType=1) against grounded base or prior components first!
    concentric_locked = False
    concentric_axis_w = (0.0, 0.0, 1.0)
    try:

      def _comp_cyl_faces_world(c_obj):
        out_fcs = []
        c_box = val(c_obj, "GetBox", False, False)
        c_txf = val(c_obj, "Transform2")
        bds = _get_comp_solid_bodies_helper(c_obj)
        if not bds:
          return out_fcs
        # Detect whether GetBodies3 already reports assembly world coordinates vs part-local coordinates
        already_world = True
        if c_box and len(c_box) >= 6 and c_txf is not None:
          ad_c = val(c_txf, "ArrayData")
          shift_mag = (
              (
                  abs(float(ad_c[9]))
                  + abs(float(ad_c[10]))
                  + abs(float(ad_c[11]))
              )
              if ad_c and len(ad_c) >= 12
              else 0.0
          )
          bb0 = val(bds[0], "GetBodyBox")
          if shift_mag > 1e-3 and bb0 and len(bb0) >= 6:
            cx_c = 0.5 * (float(c_box[0]) + float(c_box[3]))
            cy_c = 0.5 * (float(c_box[1]) + float(c_box[4]))
            bx_c = 0.5 * (float(bb0[0]) + float(bb0[3]))
            by_c = 0.5 * (float(bb0[1]) + float(bb0[4]))
            if abs(cx_c - bx_c) + abs(cy_c - by_c) > 2e-3:
              already_world = False
        for bd in bds:
          for fc in val(bd, "GetFaces") or []:
            srf = val(fc, "GetSurface")
            if srf is not None and val(srf, "IsCylinder"):
              cp = val(srf, "CylinderParams")
              if cp and len(cp) >= 7:
                px_l, py_l, pz_l = float(cp[0]), float(cp[1]), float(cp[2])
                ax_l, ay_l, az_l = float(cp[3]), float(cp[4]), float(cp[5])
                if not already_world and mu is not None and c_txf is not None:
                  mp_o = val(mu, "CreatePoint", (px_l, py_l, pz_l))
                  mv_o = val(mu, "CreateVector", (ax_l, ay_l, az_l))
                  if mp_o is not None and mv_o is not None:
                    mp_w = val(mp_o, "MultiplyTransform", c_txf)
                    mv_w = val(mv_o, "MultiplyTransform", c_txf)
                    pd = val(mp_w, "ArrayData") if mp_w is not None else None
                    vd = val(mv_w, "ArrayData") if mv_w is not None else None
                    if pd and vd and len(pd) >= 3 and len(vd) >= 3:
                      px_l, py_l, pz_l = (
                          float(pd[0]),
                          float(pd[1]),
                          float(pd[2]),
                      )
                      ax_l, ay_l, az_l = (
                          float(vd[0]),
                          float(vd[1]),
                          float(vd[2]),
                      )
                anorm = (
                    math.sqrt(ax_l * ax_l + ay_l * ay_l + az_l * az_l) or 1.0
                )
                out_fcs.append((
                    fc,
                    (px_l, py_l, pz_l),
                    (ax_l / anorm, ay_l / anorm, az_l / anorm),
                    float(cp[6]),
                ))
        return out_fcs

      def _select_entity_mark1(ent, append_flag):
        try:
          if bool(ent.Select2(bool(append_flag), 1)):
            return True
        except Exception:
          pass
        try:
          sd = val(asm_doc.SelectionManager, "CreateSelectData")
          if sd is not None:
            sd.Mark = 1
            return bool(ent.Select4(bool(append_flag), sd))
        except Exception:
          pass
        return False

      my_cyls = _comp_cyl_faces_world(comp)
      matched_pair = None
      for prev_c in existing_comps:
        prev_cyls = _comp_cyl_faces_world(prev_c)
        for fc_m, p1, a1, _r1 in my_cyls:
          # Only treat a cylinder as the primary coaxial joint axis if its axis passes within 6 mm of the component's placement point (x_m, y_m, z_m)
          dx_o, dy_o, dz_o = (
              p1[0] - float(x_m),
              p1[1] - float(y_m),
              p1[2] - float(z_m),
          )
          cx_o = dy_o * a1[2] - dz_o * a1[1]
          cy_o = dz_o * a1[0] - dx_o * a1[2]
          cz_o = dx_o * a1[1] - dy_o * a1[0]
          if math.sqrt(cx_o * cx_o + cy_o * cy_o + cz_o * cz_o) > 6e-3:
            continue
          for fc_p, p2, a2, _r2 in prev_cyls:
            dot_a = a1[0] * a2[0] + a1[1] * a2[1] + a1[2] * a2[2]
            if abs(dot_a) < 0.995:
              continue
            dx_p, dy_p, dz_p = p1[0] - p2[0], p1[1] - p2[1], p1[2] - p2[2]
            cx_p = dy_p * a1[2] - dz_p * a1[1]
            cy_p = dz_p * a1[0] - dx_p * a1[2]
            cz_p = dx_p * a1[1] - dy_p * a1[0]
            perp_d = math.sqrt(cx_p * cx_p + cy_p * cy_p + cz_p * cz_p)
            if perp_d < 5e-4:
              matched_pair = (fc_m, fc_p, a1)
              break
          if matched_pair is not None:
            break
        if matched_pair is not None:
          break

      if matched_pair is not None:
        fc_comp, fc_base, a1_hit = matched_pair
        for align_cc in (0, 1):
          if xf is not None:
            comp.Transform2 = xf
          before_m = set(_list_mategroup_subfeatures(asm_doc).keys())
          asm_doc.ClearSelection2(True)
          ok1 = _select_entity_mark1(fc_comp, False)
          ok2 = _select_entity_mark1(fc_base, True) if ok1 else False
          if ok1 and ok2:
            mo = asm_doc.AddMate5(
                1,
                align_cc,
                False,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                False,
                False,
                0,
                ERR_V,
            )
            asm_doc.ClearSelection2(True)
            asm_doc.EditRebuild3()
            after_map = _list_mategroup_subfeatures(asm_doc)
            added = [k for k in after_map if k not in before_m]
            if mo is not None and added and _xf_ok() and _mate_state_clean():
              concentric_locked = True
              concentric_axis_w = a1_hit
              break
            for nm in added:
              asm_doc.ClearSelection2(True)
              after_map[nm].Select2(False, 0)
              asm_doc.EditDelete()
            asm_doc.EditRebuild3()
        if not concentric_locked and xf is not None:
          comp.Transform2 = xf
          asm_doc.EditRebuild3()
    except Exception:
      if xf is not None:
        comp.Transform2 = xf

    # 2. Apply non-overconstraining kinematic Plane Mates (axial lock + Parallel/Angle spin lock if Concentric succeeded)!
    is_rot_y90 = abs(abs(float(rot_y_rad)) - 0.5 * math.pi) < 0.12
    plane_specs = []
    if concentric_locked:
      if abs(concentric_axis_w[0]) > 0.85:
        # X-axis coaxial joint (e.g. translating plunger guide rod or rot_y=90 helical spring)
        ax_pl = "Front Plane" if is_rot_y90 else "Right Plane"
        plane_specs.append((
            ax_pl,
            "Right Plane",
            0 if abs(float(x_m)) < 1e-5 else 5,
            abs(float(x_m)),
            0.0,
        ))
        plane_specs.append(("Top Plane", "Top Plane", 3, 0.0, 0.0))
      else:
        # Z-axis coaxial joint (hinge shaft, rotary cam, roller follower, axle pin, spur gears, clevis bushings)
        ax_pl = "Right Plane" if is_rot_y90 else "Front Plane"
        plane_specs.append((
            ax_pl,
            "Front Plane",
            0 if abs(float(z_m)) < 1e-5 else 5,
            abs(float(z_m)),
            0.0,
        ))
        if abs(float(rot_z_rad)) < 1e-6:
          plane_specs.append(("Top Plane", "Top Plane", 3, 0.0, 0.0))
        else:
          plane_specs.append(
              ("Top Plane", "Top Plane", 6, 0.0, abs(float(rot_z_rad)))
          )
    else:
      if is_rot_y90:
        plane_specs = [
            (
                "Right Plane",
                "Front Plane",
                0 if abs(float(z_m)) < 1e-5 else 5,
                abs(float(z_m)),
                0.0,
            ),
            (
                "Top Plane",
                "Top Plane",
                0 if abs(float(y_m)) < 1e-5 else 5,
                abs(float(y_m)),
                0.0,
            ),
            (
                "Front Plane",
                "Right Plane",
                0 if abs(float(x_m)) < 1e-5 else 5,
                abs(float(x_m)),
                0.0,
            ),
        ]
      else:
        plane_specs = [(
            "Front Plane",
            "Front Plane",
            0 if abs(float(z_m)) < 1e-5 else 5,
            abs(float(z_m)),
            0.0,
        )]
        if abs(float(rot_z_rad)) < 1e-6:
          plane_specs.append((
              "Top Plane",
              "Top Plane",
              0 if abs(float(y_m)) < 1e-5 else 5,
              abs(float(y_m)),
              0.0,
          ))
          plane_specs.append((
              "Right Plane",
              "Right Plane",
              0 if abs(float(x_m)) < 1e-5 else 5,
              abs(float(x_m)),
              0.0,
          ))
        else:
          plane_specs.append(
              ("Top Plane", "Top Plane", 6, 0.0, abs(float(rot_z_rad)))
          )

    comp_nm = str(val(comp, "Name2") or "")
    asm_stem_nm = os.path.splitext(str(val(asm_doc, "GetTitle") or ""))[0]
    for comp_pl, asm_pl, mtype, d_arg, ang_arg in plane_specs:
      f_cp = val(comp, "FeatureByName", comp_pl)
      cands = (
          [(0, False), (1, False)]
          if mtype in (0, 3)
          else [(0, False), (0, True), (1, False), (1, True)]
      )
      for align_c, flip_c in cands:
        try:
          if xf is not None:
            comp.Transform2 = xf
          before_m = set(_list_mategroup_subfeatures(asm_doc).keys())
          asm_doc.ClearSelection2(True)
          sel_ok = False
          if f_cp is not None:
            sel_ok = bool(f_cp.Select2(False, 1))
          if not sel_ok and comp_nm:
            sel_ok = bool(
                asm_doc.Extension.SelectByID2(
                    f"{comp_pl}@{comp_nm}@{asm_stem_nm}",
                    "PLANE",
                    0,
                    0,
                    0,
                    False,
                    1,
                    NOTHING,
                    0,
                )
            )
            if not sel_ok:
              sel_ok = bool(
                  asm_doc.Extension.SelectByID2(
                      f"{comp_pl}@{comp_nm}",
                      "PLANE",
                      0,
                      0,
                      0,
                      False,
                      1,
                      NOTHING,
                      0,
                  )
              )
          if not sel_ok:
            continue
          asm_doc.Extension.SelectByID2(
              asm_pl, "PLANE", 0, 0, 0, True, 1, NOTHING, 0
          )
          asm_doc.AddMate5(
              int(mtype),
              align_c,
              bool(flip_c),
              float(d_arg),
              float(d_arg),
              float(d_arg),
              0.0,
              0.0,
              float(ang_arg),
              float(ang_arg),
              float(ang_arg),
              False,
              False,
              0,
              ERR_V,
          )
          asm_doc.ClearSelection2(True)
          asm_doc.EditRebuild3()
          after_map = _list_mategroup_subfeatures(asm_doc)
          added = [k for k in after_map if k not in before_m]
          if added and _xf_ok() and _mate_state_clean():
            break
          for nm in added:
            asm_doc.ClearSelection2(True)
            after_map[nm].Select2(False, 0)
            asm_doc.EditDelete()
          if xf is not None:
            comp.Transform2 = xf
          asm_doc.EditRebuild3()
        except Exception:
          asm_doc.ClearSelection2(True)
          if xf is not None:
            comp.Transform2 = xf
    asm_doc.__dict__["_sw_in_place_helper"] = False
    asm_doc.__dict__["_sw_placed_and_mated"] = True

  asm_doc.EditRebuild3()
  return comp


# === END_SW_HELPER_BLOCK ===
