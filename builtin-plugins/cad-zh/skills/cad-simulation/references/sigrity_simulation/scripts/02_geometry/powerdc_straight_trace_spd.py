"""Straight trace as a minimal Sigrity .spd, drawn from the cross-tool spec.

Status: verified in the straight trace DCR benchmark on the Windows execution
host (Cadence Sigrity PowerDC, IR-drop method; equivalence with the RM
workflow confirmed in the via barrel DCR benchmark): 49.923 mOhm vs
49.2571 mOhm from the formula
(+1.35%, explained by pad-centred pin nodes); geometry_check.py PASS on the
as-drawn record. Pad inner edges sit at x=0 and x=length (cross-tool
convention).
Reads straight_trace.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here.

Layout (one copper layer):
  SIG: strip from x=-a to x=length+a, width W; square pads (a x W) occupy
       [-a, 0] and [length, length+a], so the copper between the pad inner
       edges is exactly `length`.
  GND: separate wide strip used only as the return net.
  U1 (source side) pins 1=SIG, 2=GND; U2 (sink side) pins 1=SIG, 2=GND.

Gotchas:
  * Every ".X" setup block needs its ".EndX" (".PowerDC" ... ".EndPowerDC")
    and the file ends with ".End".
  * Padstack sizes in this format are radii.
  * The metal conductivity is a temperature table; give one row at the
    reference temperature and set the solver temperature to match.

Usage:
  python powerdc_straight_trace_spd.py OUT.spd [--variant poly|trace]
  (also writes OUT.as_drawn.json for geometry_check.py)
"""

import argparse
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


def _mm(v):
  return f"{v:.6e}mm"


def _poly(name, net, pts):
  coords = " ".join(f"{_mm(x)} {_mm(y)}" for x, y in pts)
  return f"{name}::{net}+ {coords}" if net else f"{name}+ {coords}"


def design_variables(spec_data):
  """Returns canonical design variables for the straight trace."""
  p = spec_data["params"]
  return {
      "l_trace": f"{p['length']}mm",
      "w_trace": f"{p['width']}mm",
      "t_cu": f"{p['thickness']}mm",
      "a_pad": f"{p['pad_length']}mm",
  }


def make_vars_tcl(spec_data):
  """Returns TCL parameter definitions corresponding to design_variables."""
  lines = ["# Parametric geometry variables (from straight_trace.json)"]
  for k, v in design_variables(spec_data).items():
    lines.append(f"set {k} {{{v}}}")
  return "\n".join(lines) + "\n"


def make_spd(spec, variant="poly"):
  p, m = spec["params"], spec["material"]
  dvars = design_variables(spec)
  var_comments = "\n".join(f"* @param {k} = {v}" for k, v in dvars.items())
  length, width, a = p["length"], p["width"], p["pad_length"]
  t_um = p["thickness"] * 1000
  hw = width / 2
  x0, x1 = -a, length + a
  p1x, p2x = -a / 2, length + a / 2  # pad centres; inner edges at 0 and length
  gy0, gy1 = p["return_strip_y_min"], p["return_strip_y_max"]
  gcy = (gy0 + gy1) / 2
  sig = [(x0, -hw), (x1, -hw), (x1, hw), (x0, hw)]
  gnd = [(x0, gy0), (x1, gy0), (x1, gy1), (x0, gy1)]
  outline = [(x0 - 1, -1), (x1 + 1, -1), (x1 + 1, gy1 + 1), (x0 - 1, gy1 + 1)]
  shapes = [_poly("Polygon2", "GND", gnd)]
  traces = []
  if variant == "poly":
    shapes.insert(0, _poly("Polygon1", "SIG", sig))
  else:
    traces.append(
        "Trace1::SIG StartingNode = Node1!!1::SIG "
        f"EndingNode = Node3!!1::SIG Width = {_mm(width)}"
    )
  nl = "\n"
  return f"""Title WorkflowKey = 0x1000000067 - LayoutWorkbench file
* {spec["name"]} (cross_tool.geometry/v1)
{var_comments}

.Package $Package

.Shape OutlineShape NoShapeProcessing NotForLayers
{_poly("Polygon0", "", outline)}
.EndShape

.Shape Signal$TOPpkgshape
{nl.join(shapes)}
.EndShape

Signal$TOP Thickness = {t_um:.6e}u Material = COPPER Permittivity = 4.000000e+00 LossTangent = 0.000000e+00 Width = {width*1000:.6e}u
PatchSignal$TOP Shape = Signal$TOPpkgshape Layer = Signal$TOP
Medium$1 Thickness = 1.000000e+02u Material = FR-4

Node1!!1::SIG X = {_mm(p1x)} Y = {_mm(0)} Layer = Signal$TOP PadStack = PADSQ
Node2!!2::GND X = {_mm(p1x)} Y = {_mm(gcy)} Layer = Signal$TOP PadStack = PADSQ
Node3!!1::SIG X = {_mm(p2x)} Y = {_mm(0)} Layer = Signal$TOP PadStack = PADSQ
Node4!!2::GND X = {_mm(p2x)} Y = {_mm(gcy)} Layer = Signal$TOP PadStack = PADSQ

{nl.join(traces)}

.PadStackDef ~DefaultPadStack 2.000000e-01mm
.EndPadStackDef

.PadStackDef PADSQ {_mm(min(a, width) / 2)} Material = COPPER
.PadDef Signal$TOP
Regular Box {_mm(a)} {_mm(width)}
.EndPadDef
.EndPadStackDef

.Material
.MetalModel COPPER
*Temperature(C) Conductivity(S/m)
{m["temperature_C"]:.6e} {m["sigma_S_per_m"]:.6e}
.EndMetalModel

.DielectricModel FR-4
*Frequency(MHz) Permittivity LossTangent
1.000000e+03 4.000000e+00 0.000000e+00
.EndDielectricModel
.EndMaterial

.Outline Shape = OutlineShape
.EndPackage

.PartialCkt TESTPT2 ExtNode =  1 2
.EndPartialCkt

.Connect U1 TESTPT2
1 $Package.Node1!!1::SIG
2 $Package.Node2!!2::GND
.EndC

.Connect U2 TESTPT2
1 $Package.Node3!!1::SIG
2 $Package.Node4!!2::GND
.EndC

.Part TESTPT2 Height = 1.000000e-01mm W3DCktWidth = 0.000000e+00mm

.PowerDC SimulationType = 1
.TreatPadAsShape Type = 2 ConnectObject = 1 CheckIgnorePinSize = 1 NodeGapForPad = 5.08e-05 MinNodeNumForPad = 6
.EndPowerDC

.End
"""


def as_drawn(spec):
  """Geometry between the pad inner edges, as written to the .spd."""
  p = spec["params"]
  hw = p["width"] / 2
  return {
      "tool": "cadence",
      "struct": spec["name"],
      "design_variables": design_variables(spec),
      "conductor_bbox_between_terminals": [
          [0.0, -hw, 0.0],
          [p["length"], hw, p["thickness"]],
      ],
      "conductor_top_area_between_terminals_mm2": p["length"] * p["width"],
      "terminal_x": [0.0, p["length"]],
  }


if __name__ == "__main__":
  ap = argparse.ArgumentParser()
  ap.add_argument("out", type=pathlib.Path)
  ap.add_argument("--spec", type=pathlib.Path, default=SPEC)
  ap.add_argument("--variant", choices=["poly", "trace"], default="poly")
  args = ap.parse_args()
  spec = json.loads(args.spec.read_text())
  args.out.write_text(make_spd(spec, args.variant))
  args.out.with_suffix(".vars.tcl").write_text(make_vars_tcl(spec))
  args.out.with_suffix(".as_drawn.json").write_text(
      json.dumps(as_drawn(spec), indent=2)
  )
  print("wrote", args.out)
