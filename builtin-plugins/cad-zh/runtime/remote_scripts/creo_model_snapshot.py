"""Single-pass PTC Creo `pfcls` COM snapshot extractor for `model_db`."""

# pylint: disable=broad-exception-caught

from __future__ import annotations

from typing import Any


def main(host_globals: dict[str, Any]) -> None:
  """Extracts mass, outline bbox, features, params, and dimensions."""
  active_model = host_globals.get("active_model")
  if active_model is None:
    host_globals["result"] = {
        "no_active_doc": True,
        "error_code": "no_active_document",
        "error": "No active Creo model for model DB snapshot.",
    }
    return

  mp = None
  mass_property_warning = ""
  try:
    mp = active_model.GetMassProperty(None)
  except Exception as mp_exc:
    mass_property_warning = (
        f"GetMassProperty unavailable for active model: {mp_exc}"
    )

  outline = None
  outline_warning = ""
  try:
    outline = active_model.GeomOutline
    if callable(outline):
      outline = outline()
  except Exception:
    outline = None
  if outline is None:
    try:
      outline = active_model.EvalOutline(None, None)
    except Exception:
      try:
        outline = active_model.EvalOutline()
      except Exception as ol_exc:
        outline = None
        outline_warning = f"EvalOutline unavailable for active model: {ol_exc}"

  bbox: list[list[float]] = []
  if outline is not None:
    try:
      p1, p2 = outline.Item(0), outline.Item(1)
      bbox = [
          [float(p1.Item(0)), float(p1.Item(1)), float(p1.Item(2))],
          [float(p2.Item(0)), float(p2.Item(1)), float(p2.Item(2))],
      ]
    except Exception as bb_exc:
      outline_warning = (
          outline_warning or f"EvalOutline coordinates unavailable: {bb_exc}"
      )

  feats: list[dict[str, Any]] = []
  raw_feats: Any = None
  try:
    raw_feats = active_model.ListItems(0)
  except Exception:
    raw_feats = None
  if raw_feats is not None:
    for i in range(min(1000, raw_feats.Count)):
      f = raw_feats.Item(i)
      feats.append({
          "id": int(f.Id),
          "type": (
              str(getattr(f, "FeatTypeName", ""))
              if hasattr(f, "FeatTypeName")
              else ""
          ),
          "status": int(getattr(f, "Status", 0)) if hasattr(f, "Status") else 0,
      })

  params_out: dict[str, Any] = {}
  try:
    p_list = active_model.ListParams()
    for i in range(min(1000, p_list.Count if p_list else 0)):
      pr = p_list.Item(i)
      pname = str(getattr(pr, "Name", "") or "")
      if pname:
        pv = pr.Value
        params_out[pname] = getattr(
            pv, "DoubleValue", getattr(pv, "StringValue", str(pv))
        )
  except Exception:
    pass

  dims_out: dict[str, float] = {}
  try:
    d_list = active_model.ListItems(1)
    for i in range(min(1000, d_list.Count if d_list else 0)):
      dm = d_list.Item(i)
      dname = str(
          getattr(dm, "Symbol", "") or getattr(dm, "Name", "") or f"d{i}"
      )
      dims_out[dname] = float(getattr(dm, "DimValue", 0.0))
  except Exception:
    pass

  gf_snap = getattr(active_model, "GetFileName", None)
  res: dict[str, Any] = {
      "file_name": str(
          gf_snap()
          if callable(gf_snap)
          else getattr(active_model, "FileName", "")
      ),
      "mass": float(mp.Mass) if mp is not None else None,
      "volume": float(mp.Volume) if mp is not None else None,
      "surface_area": float(mp.SurfaceArea) if mp is not None else None,
      "bounding_box": bbox,
      "feature_count": int(raw_feats.Count if raw_feats else 0),
      "features": feats,
      "parameters": params_out,
      "dimensions": dims_out,
  }
  if mass_property_warning:
    res["mass_property_warning"] = mass_property_warning
  if outline_warning:
    res["outline_warning"] = outline_warning
  host_globals["result"] = res
