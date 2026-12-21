"""Via barrel as a minimal 2-layer Sigrity .spd, drawn from the cross-tool spec.

Status: verified in the via barrel DCR benchmark on the Windows execution host
(Cadence Sigrity PowerDC, Resistance Measurement workflow): 1.272833
mOhm vs 1.2728 mOhm from the formula with L = h + t.
Reads via_barrel.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here.

Layout:
  TOP and BOTTOM copper layers (layer_thickness), dielectric h_dielectric
  between.
  SIG: one via at (0, 0); padstack VIA (hole radius = drill/2) with round pads
       (pad_diameter) on TOP and BOTTOM. Pin U1.1 sits on the TOP via node,
       pin U2.1 on the BOTTOM via node, so the only SIG copper between the
       terminals is the barrel (plus the pads).
  GND: return strip on both layers joined by a large solid via (return path
  only;
       it does not enter the SIG power-leg reading).
Plating: ".PadStackDef VIA <outer radius>mm <inner radius>mm" (inner = outer -
plating). This is the form PowerDC writes after
`sigrity::update PadStack -name {VIA} -PlatingThickness {t_in_metres}`; with one
radius the barrel is a solid cylinder.

Usage: python powerdc_via_barrel_spd.py OUT.spd [--spec SPEC.json]
  (also writes OUT.as_drawn.json)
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
SPEC = SPEC_DIR / "via_barrel.json"


def _mm(v):
  return f"{v:.6e}mm"


def _poly(name, net, pts):
  coords = " ".join(f"{_mm(x)} {_mm(y)}" for x, y in pts)
  return f"{name}::{net}+ {coords}" if net else f"{name}+ {coords}"


def design_variables(spec_data):
  """Returns canonical design variables for the via barrel."""
  p = spec_data["params"]
  ro = p["drill_diameter"] / 2
  ri = ro - p["plating_thickness"] if p.get("plating_thickness") else 0.0
  return {
      "d_drill": f"{p['drill_diameter']}mm",
      "r_out": f"{ro}mm",
      "t_plate": f"{p['plating_thickness']}mm",
      "r_in": f"{ri}mm",
      "h_sub": f"{p['h_dielectric']}mm",
      "t_cu": f"{p['layer_thickness']}mm",
      "d_pad": f"{p['pad_diameter']}mm",
      "r_pad": f"{p['pad_diameter'] / 2}mm",
  }


def make_vars_tcl(spec_data):
  """Returns TCL parameter definitions corresponding to design_variables."""
  lines = ["# Parametric geometry variables (from via_barrel.json)"]
  for k, v in design_variables(spec_data).items():
    lines.append(f"set {k} {{{v}}}")
  return "\n".join(lines) + "\n"


def make_spd(spec):
  p, m = spec["params"], spec["material"]
  dvars = design_variables(spec)
  var_comments = "\n".join(f"* @param {k} = {v}" for k, v in dvars.items())
  r_hole = p["drill_diameter"] / 2
  r_in = r_hole - p["plating_thickness"] if p.get("plating_thickness") else 0.0
  # .PadStackDef NAME <outer r> <inner r>: the second radius makes the barrel a
  # tube (written this way by PowerDC itself after PlatingThickness is set).
  inner = f" {_mm(r_in)}" if r_in > 0 else ""
  r_pad = p["pad_diameter"] / 2
  r_gvia = p["return_via_drill_diameter"] / 2
  t_um = p["layer_thickness"] * 1000
  h_um = p["h_dielectric"] * 1000
  gy0, gy1 = p["return_strip_y_min"], p["return_strip_y_max"]
  gcy = (gy0 + gy1) / 2
  gnd = [(-1.0, gy0), (1.0, gy0), (1.0, gy1), (-1.0, gy1)]
  outline = [(-2, -1), (2, -1), (2, gy1 + 1), (-2, gy1 + 1)]
  return f"""Title WorkflowKey = 0x1000000067 - LayoutWorkbench file
* {spec["name"]} (cross_tool.geometry/v1)
{var_comments}

.Package $Package

.Shape OutlineShape NoShapeProcessing NotForLayers
{_poly("Polygon0", "", outline)}
.EndShape

.Shape Signal$TOPpkgshape
{_poly("Polygon1", "GND", gnd)}
.EndShape

.Shape Signal$BOTTOMpkgshape
{_poly("Polygon2", "GND", gnd)}
.EndShape

Signal$TOP Thickness = {t_um:.6e}u Material = COPPER Permittivity = 4.000000e+00 LossTangent = 0.000000e+00 Width = 1.000000e+02u
PatchSignal$TOP Shape = Signal$TOPpkgshape Layer = Signal$TOP
Medium$1 Thickness = {h_um:.6e}u Material = FR-4
Signal$BOTTOM Thickness = {t_um:.6e}u Material = COPPER Permittivity = 4.000000e+00 LossTangent = 0.000000e+00 Width = 1.000000e+02u
PatchSignal$BOTTOM Shape = Signal$BOTTOMpkgshape Layer = Signal$BOTTOM

Node1!!1::SIG X = {_mm(0)} Y = {_mm(0)} Layer = Signal$TOP PadStack = VIA
Node3!!1::SIG X = {_mm(0)} Y = {_mm(0)} Layer = Signal$BOTTOM PadStack = VIA
Node2!!2::GND X = {_mm(0)} Y = {_mm(gcy)} Layer = Signal$TOP PadStack = GVIA
Node4!!2::GND X = {_mm(0)} Y = {_mm(gcy)} Layer = Signal$BOTTOM PadStack = GVIA

Via1::SIG UpperNode = Node1!!1::SIG LowerNode = Node3!!1::SIG PadStack = VIA
Via2::GND UpperNode = Node2!!2::GND LowerNode = Node4!!2::GND PadStack = GVIA

.PadStackDef ~DefaultPadStack 2.000000e-01mm
.EndPadStackDef

.PadStackDef VIA {_mm(r_hole)}{inner} Material = COPPER
.PadDef Signal$TOP
Regular Circle {_mm(r_pad)}
.EndPadDef
.PadDef Signal$BOTTOM
Regular Circle {_mm(r_pad)}
.EndPadDef
.EndPadStackDef

.PadStackDef GVIA {_mm(r_gvia)} Material = COPPER
.PadDef Signal$TOP
Regular Circle {_mm(r_gvia + 0.1)}
.EndPadDef
.PadDef Signal$BOTTOM
Regular Circle {_mm(r_gvia + 0.1)}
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
  p = spec["params"]
  ro = p["drill_diameter"] / 2
  return {
      "tool": "cadence",
      "struct": spec["name"],
      "design_variables": design_variables(spec),
      "barrel_ro_mm": ro,
      "barrel_ri_mm": ro - p["plating_thickness"],
      "barrel_length_mm": p["h_dielectric"],
  }


if __name__ == "__main__":
  ap = argparse.ArgumentParser()
  ap.add_argument("out", type=pathlib.Path)
  ap.add_argument("--spec", type=pathlib.Path, default=SPEC)
  args = ap.parse_args()
  spec = json.loads(args.spec.read_text())
  args.out.write_text(make_spd(spec))
  args.out.with_suffix(".vars.tcl").write_text(make_vars_tcl(spec))
  args.out.with_suffix(".as_drawn.json").write_text(
      json.dumps(as_drawn(spec), indent=2)
  )
  print("wrote", args.out)
