"""Standalone FreeCAD STEP snapshot extractor fallback for `model_db.py`.

Loaded and parameterized by `model_db._extract_step_with_freecad` via
`script_loader.render_python_script(...)`.
"""

# pylint: disable=g-import-not-at-top,import-outside-toplevel,unused-import

from __future__ import annotations

import json
import os
import time
from typing import Any


def main(cfg: dict[str, Any]) -> None:
  """Extracts STEP solids and analytic faces via FreeCAD's bundled OCCT."""
  import FreeCAD
  import Part

  del FreeCAD  # Imported to initialize FreeCAD headless runtime.
  t_start = time.monotonic()
  step_file = str(cfg["step_file"])
  out_json = str(cfg["out_json"])
  req_detail = str(cfg["req_detail"])
  comp_flt = str(cfg["comp_flt"])
  max_faces = int(cfg["max_faces"])
  soft_budget_s = float(cfg["soft_budget_s"])

  shape = Part.read(step_file)
  solids = list(getattr(shape, "Solids", []) or [])
  if not solids and getattr(shape, "Faces", None):
    solids = [shape]

  def _bb_list(s: Any) -> list[list[float]]:
    bb = s.BoundBox
    return [
        [
            round(float(bb.XMin), 4),
            round(float(bb.YMin), 4),
            round(float(bb.ZMin), 4),
        ],
        [
            round(float(bb.XMax), 4),
            round(float(bb.YMax), 4),
            round(float(bb.ZMax), 4),
        ],
    ]

  bodies: list[dict[str, Any]] = []
  matched_indices: set[int] = set()
  total_faces = 0
  matched_faces = 0
  budget_degraded = False
  for b_idx, solid in enumerate(solids):
    if (time.monotonic() - t_start) >= soft_budget_s:
      budget_degraded = True
    b_name = f"STEP_Solid_{b_idx}"
    bid = f"step_solid_{b_idx}"
    f_cnt = len(solid.Faces)
    e_cnt = len(solid.Edges)
    total_faces += f_cnt
    if not comp_flt or comp_flt in b_name.lower() or comp_flt in bid.lower():
      matched_indices.add(b_idx)
      matched_faces += f_cnt
    bb_mm = _bb_list(solid)
    cm = solid.CenterOfMass
    bodies.append({
        "body_id": bid,
        "name": b_name,
        "is_solid": True,
        "coord_frame": "part_local",
        "volume_mm3": round(float(solid.Volume), 4),
        "area_mm2": round(float(solid.Area), 4),
        "centroid_mm": [
            round(float(cm.x), 4),
            round(float(cm.y), 4),
            round(float(cm.z), 4),
        ],
        "bounding_box_mm": bb_mm,
        "face_count": f_cnt,
        "edge_count": e_cnt,
    })

  faces_to_extract = matched_faces if comp_flt else total_faces
  want_faces = (
      req_detail != "summary"
      and not budget_degraded
      and faces_to_extract <= max_faces
  )
  detail_level_out = "faces" if want_faces else "summary"
  faces_capped = (req_detail != "summary") and (
      faces_to_extract > max_faces or budget_degraded
  )

  faces: list[dict[str, Any]] = []
  if want_faces:
    f_global = 0
    for b_idx, solid in enumerate(solids):
      if b_idx not in matched_indices:
        continue
      if (time.monotonic() - t_start) >= soft_budget_s:
        budget_degraded = True
        faces_capped = True
        break
      bid = f"step_solid_{b_idx}"
      for fi, fc in enumerate(solid.Faces):
        if (fi & 31) == 0 and (time.monotonic() - t_start) >= soft_budget_s:
          budget_degraded = True
          faces_capped = True
          break
        row: dict[str, Any] = {
            "face_id": f"step_face_{f_global}",
            "body_id": bid,
            "coord_frame": "part_local",
            "area_mm2": round(float(fc.Area), 4),
            "bounding_box_mm": _bb_list(fc),
        }
        surf = fc.Surface
        tid = str(getattr(surf, "TypeId", "") or "")
        def _pt7(p: Any) -> list[float]:
          return [
              round(float(p.x), 7),
              round(float(p.y), 7),
              round(float(p.z), 7),
          ]

        def _dir8(d: Any) -> list[float]:
          return [
              round(float(d.x), 8),
              round(float(d.y), 8),
              round(float(d.z), 8),
          ]

        if "GeomPlane" in tid:
          row.update({
              "surf_type": "plane",
              "origin_mm": _pt7(surf.Position),
              "axis": _dir8(surf.Axis),
          })
        elif "GeomCylinder" in tid:
          r = float(surf.Radius)
          row.update({
              "surf_type": "cylinder",
              "origin_mm": _pt7(surf.Center),
              "axis": _dir8(surf.Axis),
              "radius_mm": round(r, 4),
              "diameter_mm": round(2.0 * r, 4),
          })
        elif "GeomCone" in tid:
          cone_upd: dict[str, Any] = {
              "surf_type": "cone",
              "origin_mm": _pt7(surf.Center),
              "axis": _dir8(surf.Axis),
              "radius_mm": round(float(surf.Radius), 4),
          }
          semi_ang = getattr(surf, "SemiAngle", None)
          if semi_ang is not None:
            cone_upd["half_angle_rad"] = round(float(semi_ang), 6)
          row.update(cone_upd)
        elif "GeomSphere" in tid:
          r = float(surf.Radius)
          row.update({
              "surf_type": "sphere",
              "origin_mm": _pt7(surf.Center),
              "radius_mm": round(r, 4),
              "diameter_mm": round(2.0 * r, 4),
          })
        elif "GeomToroid" in tid:
          tor_upd: dict[str, Any] = {
              "surf_type": "torus",
              "origin_mm": _pt7(surf.Center),
              "axis": _dir8(surf.Axis),
              "radius_mm": round(float(surf.MinorRadius), 4),
          }
          maj_r = getattr(surf, "MajorRadius", None)
          if maj_r is not None:
            tor_upd["major_radius_mm"] = round(float(maj_r), 4)
          row.update(tor_upd)
        elif "GeomBSplineSurface" in tid:
          row["surf_type"] = "bspline"
        else:
          row["surf_type"] = "other"
        faces.append(row)
        f_global += 1

  st = os.stat(step_file)
  with open(out_json, "w", encoding="utf-8") as wf:
    json.dump(
        {
            "doc_path": step_file,
            "doc_type": "step",
            "domain": "mcad",
            "units": "mm",
            "coord_frame": "part_local",
            "source_fingerprint": f"{st.st_size}:{int(st.st_mtime_ns)}",
            "detail_level": detail_level_out,
            "bodies": bodies,
            "faces": faces,
            "native_metadata": {
                "source": "freecad_step_extractor",
                "total_faces": total_faces,
                "faces_capped": faces_capped,
                "budget_degraded": budget_degraded,
                "fast_mode": False,
                "component_filter": comp_flt,
            },
        },
        wf,
    )
