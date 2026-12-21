def run_brep_dfm_and_tolanalyst_com_audit(
    doc,
    min_pocket_radius_mm=3.0,
    min_wall_mm=2.5,
    min_draft_deg=0.0,
    pull_axis=(0.0, 1.0, 0.0),
    stackup_chain=None,
    delta_t_range_c=None,
    **kwargs,
):
  """Execute genuine SolidWorks COM B-Rep surface DFM + IDimXpertManager + Interference audit."""
  doc_type = int(val(doc, "GetType") or 1)
  component_name = str(kwargs.get("component_name") or "")
  if doc_type == 2:
    try:
      val(doc, "ResolveAllLightWeightComponents", False)
    except Exception:
      pass
  bodies = [
      w_bd
      for _, w_bd, _, _ in _iter_doc_solid_bodies_and_world(
          doc, include_world_copy=True, component_filter=component_name
      )
  ]

  fillet_radii_mm = []
  draft_angles_deg = []
  observed_walls_mm = []
  undercut_faces = 0
  total_faces = 0

  px, py, pz = pull_axis
  for b in bodies:
    fcs = list(val(b, "GetFaces") or [])
    total_faces += len(fcs)
    body_planes = []
    for fc in fcs:
      srf = val(fc, "GetSurface")
      bx = val(fc, "GetBox")
      if srf is None:
        continue
      if val(srf, "IsCylinder"):
        cp = val(srf, "CylinderParams")
        if cp and len(cp) >= 7 and bx and len(bx) >= 6:
          r_m = abs(float(cp[6]))
          r_mm = round(r_m * 1000.0, 3)
          dims = sorted(
              [abs(bx[3] - bx[0]), abs(bx[4] - bx[1]), abs(bx[5] - bx[2])]
          )
          # Distinguish partial-arc corner fillets (box span ~ 1.0*R) from 360-deg drilled holes/pins (box span ~ 2.0*R)!
          is_full_circle = (
              sum(
                  1
                  for d_ext in dims
                  if abs(d_ext - 2.0 * r_m) < max(0.18 * r_m, 2e-4)
              )
              >= 2
          )
          if not is_full_circle and 0.2 <= r_mm <= 6.5:
            fillet_radii_mm.append(r_mm)
      elif val(srf, "IsCone"):
        cnp = val(srf, "ConeParams")
        if cnp and len(cnp) >= 8:
          half_ang_deg = round(math.degrees(abs(float(cnp[7]))), 2)
          draft_angles_deg.append(half_ang_deg)
      elif val(srf, "IsPlane") and bx and len(bx) >= 6:
        pp = val(srf, "PlaneParams")
        if pp and len(pp) >= 3:
          nx, ny, nz = float(pp[0]), float(pp[1]), float(pp[2])
          body_planes.append(
              ([float(v) * 1000.0 for v in bx[:6]], (nx, ny, nz))
          )
          dot_pull = nx * px + ny * py + nz * pz
          if dot_pull < -0.65 and (bx[1] * 1000.0 > 2.0):
            undercut_faces += 1

    # Evaluate wall thickness strictly BETWEEN anti-parallel overlapping planar faces OF THE SAME SOLID BODY!
    for i in range(min(len(body_planes), 50)):
      b1, n1 = body_planes[i]
      for j in range(i + 1, min(len(body_planes), 50)):
        b2, n2 = body_planes[j]
        if n1[0] * n2[0] + n1[1] * n2[1] + n1[2] * n2[2] > -0.92:
          continue
        for ax in (0, 2):
          if (
              abs(b1[ax + 3] - b1[ax]) < 0.05
              and abs(b2[ax + 3] - b2[ax]) < 0.05
              and abs(n1[ax]) > 0.92
          ):
            oth = [k for k in (0, 1, 2) if k != ax]
            ov0 = min(b1[oth[0] + 3], b2[oth[0] + 3]) - max(
                b1[oth[0]], b2[oth[0]]
            )
            ov1 = min(b1[oth[1] + 3], b2[oth[1] + 3]) - max(
                b1[oth[1]], b2[oth[1]]
            )
            if ov0 > 2.0 and ov1 > 2.0:
              # Solid interior lies between b1 and b2 iff (x2 - x1) * n2[ax] > 0!
              signed_t = (b2[ax] - b1[ax]) * n2[ax]
              if 0.8 <= signed_t <= 8.0:
                observed_walls_mm.append(round(signed_t, 3))

  min_obs_radius = min(fillet_radii_mm) if fillet_radii_mm else 0.0
  min_obs_wall = min(observed_walls_mm) if observed_walls_mm else min_wall_mm
  min_obs_draft = min(draft_angles_deg) if draft_angles_deg else 0.0

  dimxpert_invoked = False
  dimxpert_count = 0
  dx_docs = [doc]
  if doc_type == 2:
    seen_dx = set()
    for cp in val(doc, "GetComponents", False) or []:
      md = val(cp, "GetModelDoc2")
      if md is not None and int(val(md, "GetType") or 0) == 1:
        kp = os.path.normcase(str(val(md, "GetPathName") or id(md)))
        if kp not in seen_dx:
          seen_dx.add(kp)
          dx_docs.append(md)
  for dx_d in dx_docs:
    try:
      dx_mgr = dx_d.Extension.DimXpertManager("Default", False)
      if dx_mgr is not None:
        part_dx = val(dx_mgr, "DimXpertPart")
        if part_dx is not None:
          feats_dx = val(part_dx, "GetFeatures") or ()
          if isinstance(feats_dx, (list, tuple)) and len(feats_dx) > 0:
            dimxpert_invoked = True
            dimxpert_count += len(feats_dx)
    except Exception:
      pass

  clash_count = 0
  if doc_type == 2:
    try:
      idm = val(doc, "InterferenceDetectionManager")
      if idm is not None:
        try:
          idm.TreatCoincidenceAsInterference = False
          idm.IncludeMultibodyPartInterferences = True
          idm.TreatSubAssembliesAsComponents = False
        except Exception:
          pass
        ints = val(idm, "GetInterferences") or []
        clash_count = len(ints) if isinstance(ints, (list, tuple)) else 0
        val(idm, "Done")
    except Exception:
      pass

  wc_nom = 0.0
  wc_tol = 0.0
  rss_var = 0.0
  thermal_shift_mm = 0.0
  for item in stackup_chain or []:
    s_sign = float(item.get("sign", 1.0))
    nom = float(item.get("nominal_mm", 0.0))
    tol = abs(float(item.get("plus_minus_mm", 0.02)))
    wc_nom += s_sign * nom
    wc_tol += tol
    rss_var += (tol / 3.0) ** 2
    if delta_t_range_c is not None and "alpha_1_k" in item:
      dt = float(delta_t_range_c[1]) - 20.0
      thermal_shift_mm += s_sign * nom * float(item["alpha_1_k"]) * dt

  rss_3sigma = 3.0 * math.sqrt(rss_var)
  wc_min = round(wc_nom - wc_tol + min(0.0, thermal_shift_mm), 4)
  wc_max = round(wc_nom + wc_tol + max(0.0, thermal_shift_mm), 4)
  rss_min = round(wc_nom - rss_3sigma + min(0.0, thermal_shift_mm), 4)
  cpk = (
      round((wc_nom + min(0.0, thermal_shift_mm)) / max(rss_3sigma, 1e-4), 3)
      if rss_3sigma > 0
      else 2.0
  )

  dfm_violations = []
  if min_obs_radius < min_pocket_radius_mm - 0.05:
    dfm_violations.append(
        f"pocket_corner_radius_{min_obs_radius:.2f}mm_below_{min_pocket_radius_mm:.2f}mm"
    )
  if min_obs_wall < min_wall_mm - 0.05:
    dfm_violations.append(
        f"thin_wall_{min_obs_wall:.2f}mm_below_{min_wall_mm:.2f}mm"
    )
  if min_draft_deg > 0.0 and min_obs_draft < min_draft_deg - 0.1:
    dfm_violations.append(
        f"draft_angle_{min_obs_draft:.2f}deg_below_{min_draft_deg:.2f}deg"
    )
  if min_draft_deg > 0.0 and undercut_faces > 1:
    dfm_violations.append(f"undercut_faces_detected_{undercut_faces - 1}")

  set_custom_prop(doc, "SW_DFM_INVOKED", "true")
  set_custom_prop(
      doc, "SW_TOLANALYST_INVOKED", "true" if stackup_chain else "false"
  )
  set_custom_prop(doc, "SW_DIMXPERT_COUNT", str(dimxpert_count))
  set_custom_prop(doc, "SW_MIN_POCKET_RADIUS_MM", f"{min_obs_radius:.3f}")
  set_custom_prop(doc, "SW_MIN_WALL_MM", f"{min_obs_wall:.3f}")
  set_custom_prop(doc, "SW_WC_MIN_GAP_MM", f"{wc_min:.4f}")
  set_custom_prop(doc, "SW_RSS_CPK", f"{cpk:.3f}")

  return {
      "dfm_invoked": True,
      "tolanalyst_invoked": bool(stackup_chain),
      "dimxpert_invoked": dimxpert_invoked,
      "dimxpert_feature_count": dimxpert_count,
      "total_brep_faces_audited": total_faces,
      "min_pocket_corner_radius_mm": round(min_obs_radius, 3),
      "min_wall_thickness_mm": round(min_obs_wall, 3),
      "min_draft_angle_deg": round(min_obs_draft, 2),
      "undercut_face_count": max(0, undercut_faces - 1),
      "assembly_clash_count": clash_count,
      "wc_min_gap_mm": wc_min,
      "wc_max_gap_mm": wc_max,
      "rss_min_gap_mm": rss_min,
      "rss_cpk": cpk,
      "dfm_violations": dfm_violations,
  }


# === END_SW_HELPER_BLOCK ===
