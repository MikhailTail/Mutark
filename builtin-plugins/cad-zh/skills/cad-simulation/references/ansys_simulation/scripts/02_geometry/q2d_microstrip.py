"""Surface microstrip for AEDT 2D Extractor (Q2D), drawn from the cross-tool spec.

Status: verified in the microstrip Z0 benchmark (AEDT 2026 R1, PyAEDT 1.5).
Reads microstrip.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here. x =
0 at the trace centre, y = 0 at the top of the
reference plane.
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
SPEC = SPEC_DIR / "microstrip.json"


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
  """Returns canonical AEDT design variables (mm) for the surface microstrip."""
  spec = spec or load_spec()
  p = spec["params"]
  return {
      "w_trace": f"{p['trace_width']}mm",
      "t_cu": f"{p['trace_thickness']}mm",
      "h_sub": f"{p['h_dielectric']}mm",
      "w_plane": f"{p['plane_width']}mm",
      "t_plane": f"{p['plane_thickness']}mm",
      "w_diel": f"{p['dielectric_width']}mm",
  }


def draw(app, spec=None):
  """Registers design variables and draws plane, dielectric, and trace."""
  spec = spec or load_spec()
  for var_name, expr in design_variables(spec).items():
    app[var_name] = expr
  cu, diel = add_materials(app, spec)
  gnd = app.modeler.create_rectangle(
      ["-w_plane/2", "-t_plane"],
      ["w_plane", "t_plane"],
      name="gnd",
      material=cu,
  )
  sub = app.modeler.create_rectangle(
      ["-w_diel/2", "0mm"],
      ["w_diel", "h_sub"],
      name="substrate",
      material=diel,
  )
  sig = app.modeler.create_rectangle(
      ["-w_trace/2", "h_sub"],
      ["w_trace", "t_cu"],
      name="trace",
      material=cu,
  )
  app.assign_single_conductor(
      assignment=[sig],
      name="Signal",
      conductor_type="SignalLine",
      solve_option="SolveInside",
  )
  app.assign_single_conductor(
      assignment=[gnd],
      name="Ground",
      conductor_type="ReferenceGround",
      solve_option="SolveInside",
  )
  return {"gnd": gnd, "substrate": sub, "trace": sig}


def as_drawn(app, objs, spec=None):
  spec = spec or load_spec()
  t, s = objs["trace"].bounding_box, objs["substrate"].bounding_box
  er = float(app.materials[spec["material"]["dielectric"]].permittivity.value)
  return {
      "tool": "ansys",
      "struct": spec["name"],
      "design_variables": design_variables(spec),
      "trace_width_mm": t[3] - t[0],
      "trace_thickness_mm": t[4] - t[1],
      "h_dielectric_mm": s[4] - s[1],
      "er": er,
      "trace_bbox": t,
      "substrate_bbox": s,
      "gnd_bbox": objs["gnd"].bounding_box,
  }
