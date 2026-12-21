#!/usr/bin/env python3
"""CST Studio Suite EDA PCB Layout Builder & LDB Auditor (02_geometry).

Constructs full-board multi-layer PCB layouts in CST Studio Suite using
`cst.eda.pcb_api` and `cst.eda.geometry2d`, enforces clockwise (`CW`,
`signed_area < 0`) winding on all negative copper voids to prevent
`pcbimport_AMD64` (`layoutdb::create_etch`) `Internal error` (`res=5`), and
audits reopened `.ldb` files via explicit `geo_items(...)` filters.
"""

import math
from typing import Any


def signed_area(segs: list[list[Any]]) -> float:
  """Computes shoelace signed area of a segment chain in Cartesian (x, -y) coords.

  Args:
    segs: List of segments starting with `["M", x0, y0]`, followed by `["L", x,
      y]` or `["A", cx, cy, r, start_ang, end_ang, flag]`.

  Returns:
    Signed area in (x, -y) coordinates. Positive (> 0) indicates CCW winding;
    negative (< 0) indicates CW winding required for CST negative holes/voids.
  """
  pts: list[tuple[float, float]] = []
  for s in segs:
    kind = s[0]
    if kind in ("M", "L"):
      pts.append((float(s[1]), -float(s[2])))
    elif kind == "A":
      cx, cy, r, a1, a2 = (
          float(s[1]),
          float(s[2]),
          float(s[3]),
          float(s[4]),
          float(s[5]),
      )
      for k in range(1, 9):
        ang = a1 + (a2 - a1) * (k / 8.0)
        pts.append((cx + r * math.cos(ang), -(cy - r * math.sin(ang))))
  if len(pts) < 3:
    return 0.0
  area = 0.0
  n = len(pts)
  for i in range(n):
    x1, y1 = pts[i]
    x2, y2 = pts[(i + 1) % n]
    area += x1 * y2 - x2 * y1
  return 0.5 * area


def reverse_segs(segs: list[list[Any]]) -> list[list[Any]]:
  """Reverses a segment sequence and flips arc direction flags (`1 - flag`)."""
  if not segs or segs[0][0] != "M":
    return list(segs)
  pts: list[tuple[float, float]] = [(float(segs[0][1]), float(segs[0][2]))]
  prims: list[tuple[Any, ...]] = []
  for s in segs[1:]:
    kind = s[0]
    if kind == "L":
      pts.append((float(s[1]), float(s[2])))
      prims.append(("L",))
    elif kind == "A":
      cx, cy, r, a1, a2, flag = (
          float(s[1]),
          float(s[2]),
          float(s[3]),
          float(s[4]),
          float(s[5]),
          int(s[6]),
      )
      pts.append((cx + r * math.cos(a2), cy - r * math.sin(a2)))
      prims.append(("A", cx, cy, r, a1, a2, flag))
  out: list[list[Any]] = [["M", pts[-1][0], pts[-1][1]]]
  for i in range(len(prims) - 1, -1, -1):
    p = prims[i]
    tx, ty = pts[i]
    if p[0] == "L":
      out.append(["L", tx, ty])
    else:
      _, cx, cy, r, a1, a2, flag = p
      out.append(["A", cx, cy, r, a2, a1, 1 - flag])
  return out


def ensure_cw_hole_segs(segs: list[list[Any]]) -> list[list[Any]]:
  """Ensures a negative void/hole segment chain has CW winding (`signed_area < 0`)."""
  if signed_area(segs) > 0.0:
    return reverse_segs(segs)
  return list(segs)


def segs_to_curve(segs: list[list[Any]], closed: bool = False) -> Any:
  """Converts a segment list into a `cst.eda.geometry2d` curve (`Circle` or `SegmentString`)."""
  import cst.eda.geometry2d as g2d  # pylint: disable=g-import-not-at-top

  if not segs or len(segs) < 2 or segs[0][0] != "M":
    return None

  if closed and len(segs) == 2 and segs[1][0] == "A":
    _, cx, cy, r, a1, a2, _ = segs[1]
    if float(r) > 1e-4 and abs(float(a2) - float(a1)) >= 2.0 * math.pi - 1e-2:
      return g2d.Circle((float(cx), -float(cy)), float(r))

  x0, y0 = float(segs[0][1]), -float(segs[0][2])
  ss = g2d.SegmentString((x0, y0))
  cx_cur, cy_cur = x0, y0
  added = 0
  has_arc = False

  for s in segs[1:]:
    kind = s[0]
    if kind == "L":
      x1, y1 = float(s[1]), -float(s[2])
      if math.hypot(x1 - cx_cur, y1 - cy_cur) > 1e-5:
        ss.append_line((x1, y1))
        cx_cur, cy_cur = x1, y1
        added += 1
    elif kind == "A":
      acx, acy, r, a1, a2, flag = (
          float(s[1]),
          float(s[2]),
          float(s[3]),
          float(s[4]),
          float(s[5]),
          int(s[6]),
      )
      x1 = acx + r * math.cos(a2)
      y1 = -(acy - r * math.sin(a2))
      arc_cy = -acy
      dist = math.hypot(x1 - cx_cur, y1 - cy_cur)
      sweep = abs(a2 - a1)
      if r > 1e-4 and sweep >= 2.0 * math.pi - 1e-3 and len(segs) == 2:
        return g2d.Circle((acx, arc_cy), r)
      if dist > 1e-4 and r > 1e-4:
        if sweep > 2.0 * math.pi - 0.05:
          mid_ang = 0.5 * (a1 + a2)
          xm = acx + r * math.cos(mid_ang)
          ym = -(acy - r * math.sin(mid_ang))
          ss.append_arc((xm, ym), (acx, arc_cy), bool(flag == 1))
          ss.append_arc((x1, y1), (acx, arc_cy), bool(flag == 1))
          cx_cur, cy_cur = x1, y1
          added += 2
          has_arc = True
        else:
          ss.append_arc((x1, y1), (acx, arc_cy), bool(flag == 1))
          cx_cur, cy_cur = x1, y1
          added += 1
          has_arc = True
      elif dist > 1e-5:
        ss.append_line((x1, y1))
        cx_cur, cy_cur = x1, y1
        added += 1

  if added == 0:
    return None
  if closed:
    if math.hypot(cx_cur - x0, cy_cur - y0) > 1e-5:
      ss.append_line((x0, y0))
    ss.make_closed()
  try:
    ss.heal()
    return ss
  except Exception:  # pylint: disable=broad-except
    if has_arc:
      poly = ss.approximate_polyline(0.15)
      if closed:
        poly.make_closed()
      poly.heal()
      return poly
    raise


class CstPcbLayoutBuilder:
  """High-level builder for `cst.eda.pcb_api.PCB` multi-layer board reconstruction."""

  def __init__(self) -> None:
    from cst.eda import pcb_api  # pylint: disable=g-import-not-at-top
    import cst.eda.geometry2d as g2d  # pylint: disable=g-import-not-at-top

    self._pcb_api = pcb_api
    self._g2d = g2d
    self.pcb = pcb_api.PCB(pcb_api.LengthUnit.millimeter)
    self.layers: dict[str, Any] = {}
    self.signal_layers: list[Any] = []
    self.nets: dict[str, Any] = {}
    self._circle_cache: dict[float, Any] = {}
    self._padstack_cache: dict[tuple[str, str, float], Any] = {}

  def get_circle_shape(self, r_mm: float) -> Any:
    key = round(max(0.02, float(r_mm)), 4)
    if key not in self._circle_cache:
      self._circle_cache[key] = self._g2d.Shape.create_circle((0.0, 0.0), key)
    return self._circle_cache[key]

  def add_stackup_layer(
      self,
      name: str,
      layer_type: str,
      thickness_mm: float,
      dk: float = 4.0,
      df: float = 0.015,
  ) -> Any:
    """Adds a SIGNAL, DIELECTRIC, or SOLDERMASK layer to the PCB stackup."""
    ltype_upper = layer_type.upper()
    if (
        "SIGNAL" in ltype_upper
        or "CONDUCTOR" in ltype_upper
        or "PLANE" in ltype_upper
    ):
      lyr = self.pcb.create_layer(name, self._pcb_api.LayerType.SIGNAL)
      lyr.thickness = max(0.001, float(thickness_mm))
      self.signal_layers.append(lyr)
    elif "MASK" in ltype_upper:
      mat = self.pcb.create_material(f"MAT_{name}")
      mat.permittivity = float(dk)
      mat.loss_tangent = float(df)
      lyr = self.pcb.create_layer(name, self._pcb_api.LayerType.SOLDERMASK)
      lyr.thickness = max(0.001, float(thickness_mm))
      lyr.material = mat
    else:
      mat = self.pcb.create_material(f"MAT_{name}")
      mat.permittivity = float(dk)
      mat.loss_tangent = float(df)
      lyr = self.pcb.create_layer(name, self._pcb_api.LayerType.DIELECTRIC)
      lyr.thickness = max(0.001, float(thickness_mm))
      lyr.material = mat
    self.layers[name] = lyr
    return lyr

  def add_net(self, net_name: str) -> Any:
    """Creates or retrieves a PCB net with automatic GROUND/POWER/SIGNAL classification."""
    if net_name in self.nets:
      return self.nets[net_name]
    n = self.pcb.create_net(net_name)
    upper = net_name.upper()
    if "GND" in upper or "VSS" in upper:
      n.type = self._pcb_api.NetType.GROUND
    elif any(k in upper for k in ("VDD", "VCC", "VPH", "PP", "PWR", "VBAT")):
      n.type = self._pcb_api.NetType.POWER
    else:
      n.type = self._pcb_api.NetType.SIGNAL
    self.nets[net_name] = n
    return n

  def set_board_outline(
      self,
      outer_segs: list[list[Any]],
      cutout_segs_list: list[list[list[Any]]] | None = None,
  ) -> None:
    """Sets the board outline shell and optional internal cutouts."""
    shell = segs_to_curve(outer_segs, closed=True)
    holes = []
    for h_segs in cutout_segs_list or []:
      cw_segs = ensure_cw_hole_segs(h_segs)
      hc = segs_to_curve(cw_segs, closed=True)
      if hc is not None:
        holes.append(hc)
    self.pcb.set_outline(self._g2d.Shape(shell, holes))

  def add_trace(
      self,
      layer_name: str,
      segs: list[list[Any]],
      width_mm: float,
      net_name: str | None = None,
  ) -> Any:
    """Creates a trace on `layer_name`."""
    crv = segs_to_curve(segs, closed=False)
    if crv is None:
      return None
    net_obj = self.add_net(net_name) if net_name else None
    return self.layers[layer_name].create_trace(
        crv, max(0.01, float(width_mm)), net_obj
    )

  def add_copper_shape(
      self,
      layer_name: str,
      outer_segs: list[list[Any]],
      void_segs_list: list[list[list[Any]]] | None = None,
      net_name: str | None = None,
  ) -> Any:
    """Creates a copper pour on `layer_name` with CW-enforced negative voids."""
    shell = segs_to_curve(outer_segs, closed=True)
    if shell is None:
      return None
    holes = []
    for v_segs in void_segs_list or []:
      cw_v = ensure_cw_hole_segs(v_segs)
      hc = segs_to_curve(cw_v, closed=True)
      if hc is not None:
        holes.append(hc)
    net_obj = self.add_net(net_name) if net_name else None
    sh = self._g2d.Shape(shell, holes)
    return self.layers[layer_name].create_shape(sh, net_obj)

  def add_via(
      self,
      x_mm: float,
      y_mm: float,
      r_mm: float,
      start_layer: str,
      stop_layer: str,
      net_name: str | None = None,
  ) -> Any:
    """Creates a padstack definition (cached) and instantiates a physical via."""
    r_key = round(max(0.025, float(r_mm)), 4)
    cache_key = (start_layer, stop_layer, r_key)
    if cache_key not in self._padstack_cache:
      ps_def = self.pcb.create_padstack(
          f"VIA_{start_layer}_{stop_layer}_{r_key:.4f}"
      )
      ps_def.set_drill_geometry(self.get_circle_shape(r_key * 0.6))
      l_start = self.layers[start_layer]
      l_stop = self.layers[stop_layer]
      idx1 = self.signal_layers.index(l_start)
      idx2 = self.signal_layers.index(l_stop)
      lo, hi = min(idx1, idx2), max(idx1, idx2)
      for sl in self.signal_layers[lo : hi + 1]:
        ps_def.set_pad_geometry(
            self.get_circle_shape(r_key), self._pcb_api.PadType.REGULAR, sl
        )
      self._padstack_cache[cache_key] = (
          ps_def,
          self.signal_layers[lo],
          self.signal_layers[hi],
      )
    ps_def, top_lyr, bot_lyr = self._padstack_cache[cache_key]
    net_obj = self.add_net(net_name) if net_name else None
    inst = ps_def.create_padstack((float(x_mm), -float(y_mm)), net_obj)
    inst.set_layer_span(top_lyr, bot_lyr)
    return inst

  def save_and_import(
      self, ldb_path: str, prj: Any, ldb_name: str = "BoardLayout"
  ) -> None:
    """Saves the `.ldb` file and imports it into a 3D MWS project."""
    self.pcb.save_as(ldb_path)
    self._pcb_api.import_pcb(self.pcb, prj, ldb_name=ldb_name)


def audit_ldb(ldb_path: str) -> dict[str, Any]:
  """Reopens a saved `.ldb` file and audits layers, traces, shapes, voids, and vias."""
  from cst.eda import pcb_api  # pylint: disable=g-import-not-at-top

  pcb = pcb_api.PCB.open(ldb_path)
  vias = pcb.geo_items(padstacks=True)
  via_spans: dict[str, int] = {}
  for v in vias:
    span = f"{v.top_layer.name}:{v.bottom_layer.name}"
    via_spans[span] = via_spans.get(span, 0) + 1

  per_layer: dict[str, dict[str, Any]] = {}
  for lyr in pcb.layers:
    if lyr.type == pcb_api.LayerType.SIGNAL:
      traces = lyr.geo_items(traces=True)
      shapes = lyr.geo_items(shapes=True)
      per_layer[lyr.name] = {
          "trace_count": len(traces),
          "trace_length_mm": round(
              sum(t.get_geometry().length for t in traces), 4
          ),
          "shape_count": len(shapes),
          "void_count": sum(len(s.get_geometry().holes) for s in shapes),
      }

  return {
      "layer_count": len(pcb.layers),
      "net_count": len(pcb.nets),
      "component_count": len(pcb.components),
      "via_count": len(vias),
      "via_spans": via_spans,
      "per_layer": per_layer,
  }
