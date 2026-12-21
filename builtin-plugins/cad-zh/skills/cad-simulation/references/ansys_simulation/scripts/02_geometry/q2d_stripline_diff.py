"""Edge-coupled stripline for AEDT 2D Extractor (Q2D), drawn from the cross-tool spec.

Status: verified in the stripline differential Zdiff benchmark (AEDT 2026 R1,
PyAEDT 1.5).
Reads stripline_diff.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here. x =
0 midway between the traces; y = 0 at the top of the lower
plane.
"""

import json
import os
import pathlib

SPEC_DIR = pathlib.Path(
    os.environ.get("CROSS_TOOL_SPEC_DIR")
    or pathlib.Path(__file__).resolve().parents[3]
    / "em_tool_router"
    / "scripts"
    / "02_geometry"
    / "cross_tool_geometry_spec"
)
SPEC = SPEC_DIR / "stripline_diff.json"


def load_spec(path=SPEC):
  return json.loads(pathlib.Path(path).read_text())


def add_materials(app, spec):
  m = spec["material"]
  if not app.materials.exists_material(m["conductor"]):
    c = app.materials.add_material(m["conductor"])
    c.conductivity = m["sigma_S_per_m"]
    c.permeability = 1.0
  if not app.materials.exists_material(m["dielectric"]):
    d = app.materials.add_material(m["dielectric"])
    d.permittivity = m["er"]
    d.dielectric_loss_tangent = m["tan_delta"]
    d.conductivity = 0
  return m["conductor"], m["dielectric"]


def design_variables(spec=None):
  """Returns canonical AEDT design variables (mm) for the edge-coupled stripline."""
  spec = spec or load_spec()
  p = spec["params"]
  return {
      "w_trace": f"{p['trace_width']}mm",
      "s_pair": f"{p['trace_spacing']}mm",
      "t_cu": f"{p['trace_thickness']}mm",
      "h_below": f"{p['h_below']}mm",
      "h_above": f"{p['h_above']}mm",
      "b_sub": "h_below + t_cu + h_above",
      "w_plane": f"{p['plane_width']}mm",
      "t_plane": f"{p['plane_thickness']}mm",
      "w_diel": f"{p['dielectric_width']}mm",
  }


def draw(app, spec=None):
  """Registers design variables and draws symmetric edge-coupled stripline."""
  spec = spec or load_spec()
  for var_name, expr in design_variables(spec).items():
    app[var_name] = expr
  cu, diel = add_materials(app, spec)
  gb = app.modeler.create_rectangle(
      ["-w_plane/2", "-t_plane"],
      ["w_plane", "t_plane"],
      name="gnd_bot",
      material=cu,
  )
  gt = app.modeler.create_rectangle(
      ["-w_plane/2", "b_sub"],
      ["w_plane", "t_plane"],
      name="gnd_top",
      material=cu,
  )
  sub = app.modeler.create_rectangle(
      ["-w_diel/2", "0mm"],
      ["w_diel", "b_sub"],
      name="dielectric",
      material=diel,
  )
  tp = app.modeler.create_rectangle(
      ["-s_pair/2 - w_trace", "h_below"],
      ["w_trace", "t_cu"],
      name="trace_p",
      material=cu,
  )
  tn = app.modeler.create_rectangle(
      ["s_pair/2", "h_below"],
      ["w_trace", "t_cu"],
      name="trace_n",
      material=cu,
  )
  app.modeler.subtract(sub, [tp, tn], keep_originals=True)
  app.assign_single_conductor(
      assignment=[tp],
      name="P",
      conductor_type="SignalLine",
      solve_option="SolveInside",
  )
  app.assign_single_conductor(
      assignment=[tn],
      name="N",
      conductor_type="SignalLine",
      solve_option="SolveInside",
  )
  app.assign_single_conductor(
      assignment=[gb, gt],
      name="GND",
      conductor_type="ReferenceGround",
      solve_option="SolveInside",
  )
  return {
      "gnd_bot": gb,
      "gnd_top": gt,
      "dielectric": sub,
      "trace_p": tp,
      "trace_n": tn,
  }


def as_drawn(app, objs, spec=None):
  spec = spec or load_spec()
  p_, n_ = objs["trace_p"].bounding_box, objs["trace_n"].bounding_box
  gb, gt = objs["gnd_bot"].bounding_box, objs["gnd_top"].bounding_box
  er = float(app.materials[spec["material"]["dielectric"]].permittivity.value)
  return {
      "tool": "ansys",
      "struct": spec["name"],
      "design_variables": design_variables(spec),
      "trace_width_mm": p_[3] - p_[0],
      "trace_spacing_mm": n_[0] - p_[3],
      "trace_thickness_mm": p_[4] - p_[1],
      "b_dielectric_mm": gt[1] - gb[4],
      "er": er,
      "trace_p_bbox": p_,
      "trace_n_bbox": n_,
  }
