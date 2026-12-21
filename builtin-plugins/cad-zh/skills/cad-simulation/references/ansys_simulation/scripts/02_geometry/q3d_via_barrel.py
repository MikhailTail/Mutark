"""Via barrel for AEDT 3D designs (Q3D/HFSS), drawn from the cross-tool spec.

Status: verified in the via barrel DCR benchmark (Q3D Extractor DC-RL, AEDT
2026 R1, PyAEDT 1.5).

Reads via_barrel.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here.
Coordinates follow the spec: via axis on z at
x = y = 0, z = 0 at the top of the bottom-layer copper, z = h at the bottom of
the top-layer copper.

A 3D solver needs real terminal faces, while layout tools (PowerDC) put pins on
lumped via nodes at the layer mid-planes. `draw` therefore offers three
terminal-plane variants of the same barrel and pads:

  midplane     barrel (0..h) + pad copper up to each layer mid-plane
               (h..h+t/2 and -t/2..0); terminals = whole faces at z = h + t/2
               and
               z = -t/2. Copper beyond an ideal equipotential terminal carries
               no
               current, so the outer pad halves are left out. Maps to PowerDC.
  pad_surface  barrel + full pads; terminals on the outer pad surfaces
               (z = h + t, z = -t).
  barrel_only  barrel only; terminals on the annulus end faces (z = h, z = 0).
               Must reproduce R = rho*h/(pi*(ro^2 - ri^2)).

`as_drawn` reads the drawn radii and length back for geometry_check.py.
"""

import json
import math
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
SPEC = SPEC_DIR / "via_barrel.json"
VARIANTS = ("midplane", "pad_surface", "barrel_only")


def load_spec(path=SPEC):
  return json.loads(pathlib.Path(path).read_text())


def design_variables(spec=None):
  """Returns canonical AEDT design variables (mm) for the via barrel."""
  spec = spec or load_spec()
  p = spec["params"]
  return {
      "d_drill": f"{p['drill_diameter']}mm",
      "r_out": "d_drill/2",
      "t_plate": f"{p['plating_thickness']}mm",
      "r_in": "r_out - t_plate",
      "h_sub": f"{p['h_dielectric']}mm",
      "t_cu": f"{p['layer_thickness']}mm",
      "d_pad": f"{p['pad_diameter']}mm",
      "r_pad": "d_pad/2",
  }


def _annulus(
    app, r_out_var, r_in_var, z0_var, height_var, name, material, readback
):
  """True-surface annular cylinder on the z axis using AEDT design variables."""
  outer = app.modeler.create_cylinder(
      "Z",
      ["0mm", "0mm", z0_var],
      r_out_var,
      height_var,
      num_sides=0,
      name=name,
      material=material,
  )
  inner = app.modeler.create_cylinder(
      "Z",
      ["0mm", "0mm", z0_var],
      r_in_var,
      height_var,
      num_sides=0,
      name=name + "_hole",
  )
  bo, bi = outer.bounding_box, inner.bounding_box
  readback[name] = {
      "r_out": (bo[3] - bo[0]) / 2,
      "r_in": (bi[3] - bi[0]) / 2,
      "z0": bo[2],
      "z1": bo[5],
  }
  app.modeler.subtract(outer, [inner], keep_originals=False)
  return outer


def draw(app, material, variant="midplane", spec=None, name="via"):
  """Registers design variables and draws one variant; returns (body, z_source, z_sink, readback)."""
  if variant not in VARIANTS:
    raise ValueError(f"variant must be one of {VARIANTS}")
  spec = spec or load_spec()
  p = spec["params"]
  for var_name, expr in design_variables(spec).items():
    app[var_name] = expr
  h, t = p["h_dielectric"], p["layer_thickness"]
  rb = {}
  body = _annulus(app, "r_out", "r_in", "0mm", "h_sub", name, material, rb)
  if variant == "barrel_only":
    return body, h, 0.0, rb
  tp = t / 2 if variant == "midplane" else t
  tp_var = "t_cu/2" if variant == "midplane" else "t_cu"
  top = _annulus(
      app, "r_pad", "r_in", "h_sub", tp_var, name + "_pad_top", material, rb
  )
  bot = _annulus(
      app,
      "r_pad",
      "r_in",
      f"-({tp_var})",
      tp_var,
      name + "_pad_bot",
      material,
      rb,
  )
  app.modeler.unite([body, top, bot])
  return body, h + tp, -tp, rb


def assign_axial_terminals(app, body, z_src, z_snk, net="SIG"):
  """Net plus source/sink on the planar end faces at z_src / z_snk."""
  f_src = max(body.faces, key=lambda f: f.center[2])
  f_snk = min(body.faces, key=lambda f: f.center[2])
  assert abs(f_src.center[2] - z_src) < 1e-9, (f_src.center, z_src)
  assert abs(f_snk.center[2] - z_snk) < 1e-9, (f_snk.center, z_snk)
  app.assign_net(body.name, net_name=net, net_type="Signal")
  app.source(f_src.id, name="SRC", net_name=net)
  app.sink(f_snk.id, name="SNK", net_name=net)
  return f"DCR({net}:SRC,{net}:SRC)"


def as_drawn(readback, body, z_src, z_snk, variant, spec=None, name="via"):
  """As-drawn record for geometry_check.py (via keys: ro, ri, length)."""
  spec = spec or load_spec()
  b = readback[name]
  out = {
      "tool": "ansys",
      "struct": spec["name"],
      "variant": variant,
      "design_variables": design_variables(spec),
      "barrel_ro_mm": b["r_out"],
      "barrel_ri_mm": b["r_in"],
      "barrel_length_mm": b["z1"] - b["z0"],
      "terminal_z_mm": [z_src, z_snk],
      "terminal_span_mm": z_src - z_snk,
      "conductor_volume_mm3": float(body.volume),
  }
  for k, v in readback.items():
    if k != name:
      out[k] = v
  # Informational only: inner radius implied by the solid volume of the barrel.
  if variant == "barrel_only":
    out["ri_from_volume_mm"] = math.sqrt(
        b["r_out"] ** 2
        - out["conductor_volume_mm3"] / (math.pi * (b["z1"] - b["z0"]))
    )
  return out
