"""Straight trace for AEDT 3D designs (Q3D/HFSS), drawn from the cross-tool spec.

Status: verified in the straight trace DCR benchmark (Q3D Extractor). The
centred-y origin (`[0, -w_trace/2, 0]`) was re-verified on headless AEDT Q3D
with `geometry_check.py` against `straight_trace.json` (`PASS`, bbox
`[0, -0.05, 0]` to `[10, 0.05, 0.035]` mm, top area `1.0` mm^2, `terminal_x`
`[0.0, 10.0]`).

Reads straight_trace.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here.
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
SPEC = SPEC_DIR / "straight_trace.json"


def load_spec(path=SPEC):
  return json.loads(pathlib.Path(path).read_text())


def design_variables(spec=None):
  """Returns canonical AEDT design variables (mm) for the straight trace."""
  spec = spec or load_spec()
  p = spec["params"]
  return {
      "l_trace": f"{p['length']}mm",
      "w_trace": f"{p['width']}mm",
      "t_cu": f"{p['thickness']}mm",
  }


def draw(app, material, spec=None, name="trace"):
  """Registers design variables and creates the parametric conductor box."""
  spec = spec or load_spec()
  for var_name, expr in design_variables(spec).items():
    app[var_name] = expr
  return app.modeler.create_box(
      ["0mm", "-w_trace/2", "0mm"],
      ["l_trace", "w_trace", "t_cu"],
      name=name,
      material=material,
  )


def as_drawn(body, spec=None):
  """Reads the model back for geometry_check.py."""
  spec = spec or load_spec()
  b = body.bounding_box  # [xmin, ymin, zmin, xmax, ymax, zmax]
  return {
      "tool": "ansys",
      "struct": spec["name"],
      "design_variables": design_variables(spec),
      "conductor_bbox_between_terminals": [b[:3], b[3:]],
      "conductor_top_area_between_terminals_mm2": (b[3] - b[0]) * (b[4] - b[1]),
      "terminal_x": [b[0], b[3]],
  }
