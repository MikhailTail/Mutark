"""Write the edge-coupled stripline as a Sigrity .spd for PowerSI TraceCheck.

Status: verified in the stripline differential Zdiff benchmark (Cadence Sigrity
PowerSI TraceCheck: Zdiff = 100.55 ohm from TraceCKResult XML coupled
2x2 L/C matrices).
Reads stripline_diff.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here. Two
10 mm traces (nets D_P, D_N) on Signal$S1 between two GND
planes (Plane$TOP / Plane$BOT).
Usage: python powersi_stripline_diff_spd.py [SPEC.json] OUT.spd
"""

import json
import os
import pathlib
import sys

SPEC_DIR = pathlib.Path(
    os.environ.get("CROSS_TOOL_SPEC_DIR")
    or pathlib.Path(__file__).resolve().parents[3]
    / "em_tool_router"
    / "scripts"
    / "02_geometry"
    / "cross_tool_geometry_spec"
)
SPEC = SPEC_DIR / "stripline_diff.json"


def design_variables(spec, length_mm=10.0):
  """Returns canonical design variables for the edge-coupled stripline."""
  p = spec["params"]
  return {
      "w_trace": f"{p['trace_width']}mm",
      "s_pair": f"{p['trace_spacing']}mm",
      "t_cu": f"{p['trace_thickness']}mm",
      "h_below": f"{p['h_below']}mm",
      "h_above": f"{p['h_above']}mm",
      "b_sub": f"{p['b_dielectric']}mm",
      "l_trace": f"{length_mm}mm",
      "t_plane": f"{p['plane_thickness']}mm",
      "er_sub": str(p["er"]),
      "tand_sub": str(p["tan_delta"]),
  }


def make_vars_tcl(spec, length_mm=10.0):
  """Returns TCL parameter definitions corresponding to design_variables(spec)."""
  lines = ["# Parametric geometry variables (from stripline_diff.json)"]
  for k, v in design_variables(spec, length_mm).items():
    lines.append(f"set {k} {{{v}}}")
  return "\n".join(lines) + "\n"


def generate(spec_path, out_spd):
  spec = json.loads(pathlib.Path(spec_path).read_text())
  p = spec["params"]
  sig = spec["material"]["sigma_S_per_m"]
  er = p["er"]
  w, s, t = p["trace_width"], p["trace_spacing"], p["trace_thickness"]
  length_mm = 10.0
  dvars = design_variables(spec, length_mm)
  var_comments = "\n".join(f"* @param {k} = {v}" for k, v in dvars.items())
  yc = (s + w) / 2
  x0, x1, y0, y1 = -length_mm / 2 - 1, length_mm / 2 + 1, -3.0, 3.0
  um = lambda mm: f"{mm * 1000:.6e}u"
  txt = f"""Title - SPEED2000 file
* stripline_diff (cross_tool.geometry/v1)
{var_comments}

.Package Package1 Trace_Combine = Yes

.Shape OutlineShape NoShapeProcessing NotForLayers
Polygon0+ {x0:.6e}mm {y0:.6e}mm {x1:.6e}mm {y0:.6e}mm {x1:.6e}mm {y1:.6e}mm {x0:.6e}mm {y1:.6e}mm
.EndShape

.Shape PlaneShapeTop
Box1::GND+ {x0:.6e}mm {y0:.6e}mm {x1 - x0:.6e}mm {y1 - y0:.6e}mm
.EndShape

.Shape PlaneShapeBot
Box2::GND+ {x0:.6e}mm {y0:.6e}mm {x1 - x0:.6e}mm {y1 - y0:.6e}mm
.EndShape

Plane$TOP Thickness = {um(p["plane_thickness"])} Conductivity = {sig:.6e} Shape = PlaneShapeTop Permittivity = {er} LossTangent = {p["tan_delta"]}
Medium$1 Thickness = {um(p["h_above"])} Conductivity = 0.000000e+00 Permittivity = {er} LossTangent = {p["tan_delta"]}
Signal$S1 Thickness = {um(t)} Conductivity = {sig:.6e} Width = {um(w)} Permittivity = {er} LossTangent = {p["tan_delta"]}
Medium$2 Thickness = {um(p["h_below"])} Conductivity = 0.000000e+00 Permittivity = {er} LossTangent = {p["tan_delta"]}
Plane$BOT Thickness = {um(p["plane_thickness"])} Conductivity = {sig:.6e} Shape = PlaneShapeBot Permittivity = {er} LossTangent = {p["tan_delta"]}

Node1::D_P X = {-length_mm / 2:.6e}mm Y = {yc:.6e}mm Layer = Signal$S1
Node2::D_P X = {length_mm / 2:.6e}mm Y = {yc:.6e}mm Layer = Signal$S1
Trace1::D_P StartingNode = Node1::D_P EndingNode = Node2::D_P Width = {w:.6e}mm
+            UpperRef = Plane$TOP
+            LowerRef = Plane$BOT
Node3::D_N X = {-length_mm / 2:.6e}mm Y = {-yc:.6e}mm Layer = Signal$S1
Node4::D_N X = {length_mm / 2:.6e}mm Y = {-yc:.6e}mm Layer = Signal$S1
Trace2::D_N StartingNode = Node3::D_N EndingNode = Node4::D_N Width = {w:.6e}mm
+            UpperRef = Plane$TOP
+            LowerRef = Plane$BOT
Node5::GND X = {-length_mm / 2:.6e}mm Y = 0.000000e+00mm Layer = Plane$TOP
Node6::GND X = {-length_mm / 2:.6e}mm Y = 0.000000e+00mm Layer = Plane$BOT

.PadStackDef ~DefaultPadStack 2.000000e-01mm
.EndPadStackDef

.Material
.MetalModel COPPER
*Temperature(C) Conductivity(S/m)
2.000000e+01 {sig:.6e}
.EndMetalModel
.EndMaterial

.Outline Shape = OutlineShape
.EndPackage


.End
"""
  out_path = pathlib.Path(out_spd)
  out_path.write_text(txt)
  out_path.with_suffix(".vars.tcl").write_text(make_vars_tcl(spec, length_mm))
  asd = {
      "tool": "cadence",
      "struct": spec["name"],
      "design_variables": dvars,
      "trace_width_mm": w,
      "trace_spacing_mm": 2 * yc - w,
      "trace_thickness_mm": t,
      "b_dielectric_mm": p["h_above"] + t + p["h_below"],
      "er": er,
  }
  out_path.with_suffix(".as_drawn.json").write_text(json.dumps(asd, indent=2))
  return out_path


if __name__ == "__main__":
  if len(sys.argv) == 2:
    print(generate(SPEC, sys.argv[1]))
  else:
    print(generate(sys.argv[1], sys.argv[2]))
