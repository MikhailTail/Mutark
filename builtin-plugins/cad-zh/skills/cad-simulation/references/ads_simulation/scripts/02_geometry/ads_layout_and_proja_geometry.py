"""Keysight ADS 2027 Layout Geometry (`keysight.ads.de.db_uu`), Circuit Bends & Momentum `proj.geo` Helpers.

Verified against Keysight ADS 2027 (hpeesofsim / MomEngine_64 2027.00.303)
(ledger keys `MOM_DE_LAYOUT_SUBSTRATE_AND_BATCH_SOLVE`,
`MOM_VIAS_FENCES_AND_SIGNAL_ANTIPAD`, `ADS_BENDS_CORNERS_CURVES`):
- `design.create_layer_id("cond")` takes a layer name `str` (for numeric
  layer/purpose IDs, use `db_uu.LayerId(1, 0)`).
- `design.add_pin(term, dot_shape, angle=0.0)` takes a `Term` object returned
  by `term = design.add_term(net, pin_name)`, NOT a `Net` object
  (`design.find_or_add_net()`).
- Bounding box is the property `design.bbox` (not `get_bounding_box()`).
- Circuit microstrip corner/bend/curve primitives (`MCORN`, `MBEND2`, `MBEND3`,
  `MBEND` with `M=0.5`, `MCURVE`, `MCURVE2`) parse and solve in `hpeesofsim`.
- Momentum batch geometry files (`proj.geo` + `proj.msk`) represent traces,
  90-degree bends (`straight`, `square`, `miter58`, `curve_r3w`), and
  polygonal/octagonal drill vias on their respective mask numbers.
"""

from __future__ import annotations

import math
from typing import List, Tuple


def create_microstrip_layout_cell(
    de_module,
    db_uu_module,
    lib_name: str,
    cell_name: str,
    length_um: float = 5000.0,
    width_um: float = 180.0,
    layer_name: str = "cond",
) -> dict:
  """Create a parametric microstrip layout cell with two pins using `keysight.ads.de.db_uu`.

  Args:
      de_module: Imported `keysight.ads.de` module.
      db_uu_module: Imported `keysight.ads.de.db_uu` module.
      lib_name: Open workspace library name.
      cell_name: Target cell name.
      length_um: Trace length in microns.
      width_um: Trace width in microns.
      layer_name: Conductor layer name (e.g., `"cond"`).

  Returns:
      Dictionary of created cell metadata (bounding box, pin count).
  """
  lib = de_module.Library.get(lib_name)
  try:
    lib.setup_schematic_tech()
  except Exception:
    pass
  try:
    lib.create_layout_tech_std_ads("mil", 10000, False)
  except Exception:
    pass

  design = db_uu_module.create_layout(f"{lib_name}:{cell_name}:layout")
  cond_lid = design.create_layer_id(layer_name)

  half_w = width_um / 2.0
  design.add_rectangle(cond_lid, (0.0, -half_w), (length_um, half_w))

  net1 = design.find_or_add_net("P1")
  term1 = design.add_term(net1, "P1")
  dot1 = design.add_dot(cond_lid, (0.0, 0.0))
  design.add_pin(term1, dot1, angle=0.0)

  net2 = design.find_or_add_net("P2")
  term2 = design.add_term(net2, "P2")
  dot2 = design.add_dot(cond_lid, (length_um, 0.0))
  design.add_pin(term2, dot2, angle=0.0)

  design.save_design()
  return {
      "cell": f"{lib_name}:{cell_name}:layout",
      "bbox": str(design.bbox),
      "n_pins": 2,
  }


def octagon_points_um(
    cx_um: float, cy_um: float, radius_um: float, n_sides: int = 8
) -> List[Tuple[float, float]]:
  """Return regular N-gon vertex coordinates in microns for Momentum `proj.geo` via/pad shapes."""
  pts: List[Tuple[float, float]] = []
  for k in range(n_sides):
    ang = 2.0 * math.pi * k / n_sides
    pts.append(
        (cx_um + radius_um * math.cos(ang), cy_um + radius_um * math.sin(ang))
    )
  return pts


def build_microstrip_bend_cards(
    subst_name: str = "Sub_MS",
    w_mm: float = 0.35,
    miter_fraction: float = 0.5,
    curve_angle_deg: float = 90.0,
    curve_radius_mm: float = 1.05,
) -> str:
  """Return verified `hpeesofsim` microstrip corner/bend/curve netlist cards (`ADS_BENDS_CORNERS_CURVES`)."""
  return "\n".join([
      f'MCORN:B1 n1 n2 Subst="{subst_name}" W={w_mm} mm',
      f'MBEND2:B2 n3 n4 Subst="{subst_name}" W={w_mm} mm',
      f'MBEND3:B3 n5 n6 Subst="{subst_name}" W={w_mm} mm',
      f'MBEND:B4 n7 n8 Subst="{subst_name}" W={w_mm} mm M={miter_fraction}',
      (
          f'MCURVE:B5 n9 n10 Subst="{subst_name}" W={w_mm} mm'
          f" Angle={curve_angle_deg} Radius={curve_radius_mm} mm"
      ),
      (
          f'MCURVE2:B6 n11 n12 Subst="{subst_name}" W={w_mm} mm'
          f" Angle={curve_angle_deg} Radius={curve_radius_mm} mm"
      ),
  ])


def build_bend_polygon_um(
    kind: str = "miter58",
    total_ref_length_um: float = 4000.0,
    width_um: float = 180.0,
    miter_fraction: float = 0.58,
    curve_radius_multiple: float = 3.0,
) -> Tuple[List[Tuple[float, float]], Tuple[float, float], Tuple[float, float]]:
  """Construct path-length-matched 90-degree bend polygon coordinates (`straight`, `square`, `miter58`, `curve_r3w`) for `proj.geo`.

  Returns:
      `(polygon_points_um, port1_xy_um, port2_xy_um)`
  """
  hw = width_um / 2.0
  half_len = total_ref_length_um / 2.0
  if kind == "straight":
    pts = [
        (0.0, -hw),
        (total_ref_length_um, -hw),
        (total_ref_length_um, hw),
        (0.0, hw),
    ]
    return pts, (0.0, 0.0), (total_ref_length_um, 0.0)
  if kind == "square":
    pts = [
        (-half_len, -hw),
        (hw, -hw),
        (hw, half_len),
        (-hw, half_len),
        (-hw, hw),
        (-half_len, hw),
    ]
    return pts, (-half_len, 0.0), (0.0, half_len)
  if kind == "miter58":
    c_cut = 2.0 * miter_fraction * width_um
    pts = [
        (-half_len, -hw),
        (hw - c_cut, -hw),
        (hw, -hw + c_cut),
        (hw, half_len),
        (-hw, half_len),
        (-hw, hw),
        (-half_len, hw),
    ]
    return pts, (-half_len, 0.0), (0.0, half_len)
  if kind == "curve_r3w":
    radius = curve_radius_multiple * width_um
    arc_len = 0.5 * math.pi * radius
    leg_len = 0.5 * (total_ref_length_um - arc_len)
    n_seg = 16
    outer_arc = []
    inner_arc = []
    for k in range(n_seg + 1):
      ang = -0.5 * math.pi + (0.5 * math.pi) * (k / n_seg)
      outer_arc.append((
          (radius + hw) * math.cos(ang),
          radius + (radius + hw) * math.sin(ang),
      ))
      inner_arc.append((
          (radius - hw) * math.cos(ang),
          radius + (radius - hw) * math.sin(ang),
      ))
    pts = (
        [(-leg_len, -hw)]
        + outer_arc
        + [(radius + hw, radius + leg_len), (radius - hw, radius + leg_len)]
        + list(reversed(inner_arc))
        + [(-leg_len, hw)]
    )
    return pts, (-leg_len, 0.0), (radius, radius + leg_len)
  raise ValueError(f"Unsupported bend kind: {kind!r}")
