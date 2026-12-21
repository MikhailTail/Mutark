# Verified: PyEDB 0.84.2 (pyedb.grpc.edb) with Ansys Electronics Desktop 2026 R1 on Windows,
# L2 API verification 2026-10-21. Built a 3-layer stackup, 1-deg-faceted arc polygon, vertical Gap edge ports,
# HFSS bounding-box extents, and SIwave SYZ/DC setups, saved and reopened to confirm persistence.
"""Build a parametric EDB board with stackup, arc polygon, vertical Gap edge ports, HFSS extents, and SIwave setups.

Usage:
  python pyedb_stackup_ports_extents.py <cfg.json>
cfg:
  {"aedb": "<dir>/board_edb.aedb", "version": "2026.1"}

Verified notes (PyEDB 0.84.2 / pyedb.grpc.edb):
  * Edb(edbpath=..., version="2026.1") uses pyedb.grpc.edb by default in PyEDB
  0.84.2.
  * edb.modeler.create_polygon(points, layer_name, net_name=...) accepts a list
  of [x_m, y_m] points (e.g. 1-deg
    discretized inner/outer arcs for annular rings, 182 vertices -> area
    1.5707e-7 m^2).
  * edb.source_excitation.create_edge_port_vertical(primitive_id, [x_m, y_m],
  port_name=..., impedance=50,
    reference_layer="GND", hfss_type="Gap") creates an EdgeTerminal with
    hfss_type "Gap" and 50 Ohm impedance.
  * edb.hfss.hfss_extent_info configures dielectric and air-box extents via
  set_dielectric_extent(size, is_multiple),
    set_air_box_horizontal_extent(val, is_multiple),
    set_air_box_positive_vertical_extent(val, is_multiple),
    set_air_box_negative_vertical_extent(val, is_multiple),
    truncate_air_box_at_ground, use_open_region, and
    open_region_type="radiation".
  * edb.create_siwave_syz_setup(name) and edb.create_siwave_dc_setup(name)
  create SiwaveSimulationSetup and
    SIWaveDCIRSimulationSetup inside the EDB.
"""

import json
import math
import os
import shutil
import sys

from pyedb import Edb


def build_board(aedb_path, version="2026.1", er=3.6, w_m=0.4e-3, l_m=10e-3):
  aedb_path = os.path.normpath(aedb_path)
  if os.path.isdir(aedb_path):
    shutil.rmtree(aedb_path, ignore_errors=True)
  edb = Edb(edbpath=aedb_path, version=version)
  edb.materials.add_dielectric_material("diel36", er, 0.0)
  edb.stackup.add_layer(
      "GND", layer_type="signal", thickness="18um", material="copper"
  )
  edb.stackup.add_layer(
      "D1",
      base_layer="GND",
      layer_type="dielectric",
      thickness="0.2mm",
      material="diel36",
  )
  edb.stackup.add_layer(
      "TOP",
      base_layer="D1",
      layer_type="signal",
      thickness="18um",
      material="copper",
  )

  edb.modeler.create_rectangle(
      "GND",
      "GND",
      lower_left_point=["0mm", "-1.5mm"],
      upper_right_point=[f"{l_m*1e3}mm", "1.5mm"],
  )
  tr = edb.modeler.create_rectangle(
      "TOP",
      "SIG",
      lower_left_point=[0.0, -w_m / 2],
      upper_right_point=[l_m, w_m / 2],
  )

  pts = [
      [
          0.003 + 0.0006 * math.cos(math.radians(a)),
          0.0006 * math.sin(math.radians(a)),
      ]
      for a in range(0, 91)
  ]
  pts += [
      [
          0.003 + 0.0004 * math.cos(math.radians(a)),
          0.0004 * math.sin(math.radians(a)),
      ]
      for a in range(90, -1, -1)
  ]
  arc_poly = edb.modeler.create_polygon(pts, "TOP", net_name="ARC")

  edb.source_excitation.create_edge_port_vertical(
      tr.id,
      [0.0, 0.0],
      port_name="P1",
      impedance=50,
      reference_layer="GND",
      hfss_type="Gap",
  )
  edb.source_excitation.create_edge_port_vertical(
      tr.id,
      [l_m, 0.0],
      port_name="P2",
      impedance=50,
      reference_layer="GND",
      hfss_type="Gap",
  )

  hx = edb.hfss.hfss_extent_info
  hx.dielectric_extent_type = "bounding_box"
  hx.set_dielectric_extent(0.0, True)
  hx.extent_type = "bounding_box"
  hx.set_air_box_horizontal_extent(3.8e-3, False)
  hx.set_air_box_positive_vertical_extent(3.0e-3, False)
  hx.set_air_box_negative_vertical_extent(1.0e-3, False)
  hx.truncate_air_box_at_ground = False
  hx.use_open_region = True
  hx.open_region_type = "radiation"

  edb.create_siwave_syz_setup("SYZ_EDB")
  edb.create_siwave_dc_setup("DC_EDB")
  edb.save()
  out = {
      "module": type(edb).__module__,
      "arc_vertices": len(arc_poly.polygon_data.points),
      "arc_area_m2": arc_poly.area(),
      "ports": sorted(edb.ports.keys()),
      "extents": {
          "diel": hx.get_dielectric_extent(),
          "air_h": hx.get_air_box_horizontal_extent(),
          "air_pos": hx.get_air_box_positive_vertical_extent(),
          "air_neg": hx.get_air_box_negative_vertical_extent(),
          "trunc": hx.truncate_air_box_at_ground,
          "open": hx.use_open_region,
      },
      "setups": {k: type(v).__name__ for k, v in edb.setups.items()},
  }
  edb.close()
  return out


def main():
  cfg = json.load(open(sys.argv[1]))
  res = build_board(cfg["aedb"], cfg.get("version", "2026.1"))
  print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
  main()
