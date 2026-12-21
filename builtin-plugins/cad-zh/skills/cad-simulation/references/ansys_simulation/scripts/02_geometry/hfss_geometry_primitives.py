# Verified: Ansys Electronics Desktop 2026 R1 HFSS 3D (Driven Terminal, Driven Modal, Eigenmode), PyAEDT 1.7.0,
# non-graphical desktop on Windows, L2 API verification 2026-10-21. Every call below ran on a
# small test design and was read back (props echo, saved .aedt text, solve log or exported result).
"""HFSS geometry primitives with the size-order, boolean, polyline-arc, sweep, and air-region read-backs.

Import into a build script (standard library + PyAEDT only) or run `python
hfss_geometry_primitives.py <cfg.json>`
to build the probe design and print the read-backs. cfg: {"project":
"<dir>/<name>.aedt", "version": "2026.1"}.

Read-backs (AEDT 2026 R1, PyAEDT 1.7.0):
  * create_rectangle(orientation, origin, sizes): XY -> sizes [dx, dy]; YZ ->
  [dy, dz]; XZ -> [dz, dx]
    (an XZ port sheet that spans x in [-wb/2, wb/2] and z in [-t, ha] is sizes
    ["ha+t", "wb"]).
  * create_cylinder(..., num_sides=0) is a true cylinder (3 faces, volume pi r^2
  h exact);
    num_sides=24 gives a 24-gon prism (26 faces).
  * modeler.subtract(blank_list, tool_list, keep_originals=True) (1.7.0 keyword
  names; the skill prose
    "blank_parts/tool_parts" is wrong). Air volume after subtracting three
    bodies matched the closed form exactly.
  * modeler.unite([a, b]) returns the surviving name (first object).
  * modeler.get_object_faces(name) works; Hfss.get_object_faces does NOT exist
  in 1.7.0.
  * create_polyline(..., segment_type=[PolylineSegment("Line"),
  PolylineSegment("AngularArc", arc_center=...,
    arc_angle="90deg", arc_plane="XY")], cover_surface=True, close_surface=True)
    builds a 90-deg sector with
    exact area pi/4 = 0.78539816 mm^2; thicken_sheet(sector, "0.1mm") produces
    volume 0.078539816 mm^3.
  * sweep_along_vector(sheet, [0, 0, 0.035]) sweeps a closed triangle (area 0.5
  mm^2) into a 3D prism with
    volume 0.0175 mm^3.
  * create_air_region(x_pos=1.0, y_pos=2.0, z_pos=3.0, x_neg=1.0, y_neg=2.0,
  z_neg=3.0, is_percentage=False)
    creates object "Region" with absolute mm padding (bbox [-1.0, -2.0, -3.0,
    4.0, 3.0, 3.1], +X_Padding='1mm').
  * validate_full_design() returns (messages, True/False); "Design validation
  check PASSED." is in the messages.
"""

import json
import os
import sys


def rect_port_sheet_xz(
    app, name, y, x_half="wb/2", z0="-t", height="ha+t", width="wb"
):
  """Port sheet in the XZ plane at y (sizes are [dz, dx] for XZ)."""
  return app.modeler.create_rectangle(
      "XZ", [f"-{x_half}", y, z0], [height, width], name=name
  )


def boxed_microstrip(app, inset="0mm", diel="diel36", er=3.6):
  """Substrate + PEC ground + copper strip + air box (air hollowed with keep_originals=True)."""
  m = app.modeler
  for k, v in {
      "w": "0.4mm",
      "h": "0.2mm",
      "t": "0.018mm",
      "L": "4mm",
      "wb": "3mm",
      "ha": "1.2mm",
      "ins": inset,
  }.items():
    if k not in app.variable_manager.variables:
      app[k] = v
  if diel not in app.materials.material_keys:
    app.materials.add_material(diel)
    app.materials[diel].permittivity = er
  sub = m.create_box(
      ["-wb/2", "0mm", "0mm"], ["wb", "L", "h"], name="SUB", material=diel
  )
  gnd = m.create_box(
      ["-wb/2", "0mm", "-t"], ["wb", "L", "t"], name="GND", material="pec"
  )
  strip = m.create_box(
      ["-w/2", "ins", "h"],
      ["w", "L-2*ins", "t"],
      name="STRIP",
      material="copper",
  )
  air = m.create_box(
      ["-wb/2", "0mm", "-t"], ["wb", "L", "ha+t"], name="AIR", material="vacuum"
  )
  m.subtract(air, [sub, gnd, strip], keep_originals=True)
  return {"air_mm3": air.volume, "sub_mm3": sub.volume}


def outer_faces(obj, skip_zmin=False):
  """Faces lying on the object's bounding-box planes (excludes the faces of subtracted holes)."""
  bb = obj.bounding_box
  out = []
  for f in obj.faces:
    c = f.center
    on = [
        abs(c[0] - bb[0]) < 1e-6,
        abs(c[0] - bb[3]) < 1e-6,
        abs(c[1] - bb[1]) < 1e-6,
        abs(c[1] - bb[4]) < 1e-6,
        abs(c[2] - bb[2]) < 1e-6,
        abs(c[2] - bb[5]) < 1e-6,
    ]
    if any(on) and not (skip_zmin and on[4]):
      out.append(f.id)
  return out


def main():
  from ansys.aedt.core import Desktop, Hfss  # pylint: disable=g-import-not-at-top
  from ansys.aedt.core.modeler.cad.polylines import PolylineSegment  # pylint: disable=g-import-not-at-top

  cfg = json.load(open(sys.argv[1]))
  ver = cfg.get("version", "2026.1")
  proj = os.path.normpath(cfg["project"])
  desk = Desktop(
      version=ver, non_graphical=True, new_desktop=True, close_on_exit=True
  )
  out = {}
  try:
    app = Hfss(
        project=proj,
        design="GEOM_PROBE",
        solution_type="Terminal",
        version=ver,
        non_graphical=True,
        new_desktop=False,
        port=desk.port,
    )
    m = app.modeler
    out["microstrip"] = boxed_microstrip(app)
    out["xz_bbox"] = rect_port_sheet_xz(app, "P1", "0mm").bounding_box
    cyl = m.create_cylinder(
        "Z",
        ["1mm", "2mm", "0mm"],
        "0.1mm",
        "h",
        num_sides=0,
        name="HOLE",
        material="vacuum",
    )
    cyl24 = m.create_cylinder(
        "Z",
        ["-1mm", "2mm", "0mm"],
        "0.1mm",
        "h",
        num_sides=24,
        name="CYL24",
        material="copper",
    )
    out["cyl_faces_volume"] = (len(cyl.faces), cyl.volume, len(cyl24.faces))
    m.subtract("SUB", ["HOLE"], keep_originals=False)
    sector = m.create_polyline(
        [[0, 6, 0], [1, 6, 0]],
        segment_type=[
            PolylineSegment("Line"),
            PolylineSegment(
                "AngularArc",
                arc_center=[0, 6, 0],
                arc_angle="90deg",
                arc_plane="XY",
            ),
        ],
        cover_surface=True,
        close_surface=True,
        name="SECTOR",
    )
    m.thicken_sheet(sector, "0.1mm")
    out["sector_volume"] = m["SECTOR"].volume
    tri = m.create_polyline(
        [[2, 6, 0], [3, 6, 0], [2, 7, 0]],
        cover_surface=True,
        close_surface=True,
        name="TRI",
    )
    m.sweep_along_vector(tri, [0, 0, 0.035])
    out["prism_volume"] = m["TRI"].volume
    reg = m.create_air_region(
        x_pos=1.0,
        y_pos=2.0,
        z_pos=3.0,
        x_neg=1.0,
        y_neg=2.0,
        z_neg=3.0,
        is_percentage=False,
    )
    out["region_bbox"] = reg.bounding_box
    out["faces_AIR"] = m.get_object_faces("AIR")
    out["validate"] = app.validate_full_design()[1]
  finally:
    desk.release_desktop(close_projects=True, close_on_exit=True)
  print(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
  main()
