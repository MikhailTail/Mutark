# Verified: Ansys Electronics Desktop / SIwave 2026 R1 + PyEDB 0.83.0 / 0.84.2 (gRPC),
# batch solve on Windows, L2 API verification 2026-10-21.
"""Parametric PyEDB + SIwave DCIR and SYZ batch workflow.

Usage:
  python pyedb_siwave_dcir_syz_workflow.py <cfg.json>
cfg:
  {
    "out_dir": "<dir>",
    "stem": "pdn_hsio_board",
    "version": "2026.1",
    "siwave_ng_exe": "<optional path to siwave_ng.exe; defaults to
    $ANSYSEM_ROOT261/siwave_ng.exe>",
    "bus_width_mm": 2.0,
    "bus_length_mm": 10.0,
    "sink_current_a": 2.0
  }

Verified API traps & working forms (PyEDB 0.83.0 / 0.84.2 gRPC + SIwave 2026
R1):
  1. Stackup surface roughness (copper Huray/Groisse roughness cases):
     - `layer.roughness_enabled = True` is mandatory before calling
       `layer.assign_roughness_model(model_type="huray"|"groisse", ...)`.
  2. Vertical gap edge ports (microstrip and PCB trace S-parameter cases):
     - `edb.hfss.create_edge_port_vertical` does not exist in PyEDB gRPC; call
       `edb.source_excitation.create_edge_port_vertical(prim_id, point_on_edge,
       port_name=...,
       impedance=50.0, reference_layer="GND", hfss_type="Gap")`.
  3. Pin groups & DC/PDN excitations (PDN impedance and DC plane-with-vias
  cases):
     - `edb.siwave.create_pin_group(...)` returns `(group_name_str, PinGroup)`.
     - `create_voltage_source_on_pin_group`,
     `create_current_source_on_pin_group`,
       `create_voltage_probe_on_pin_group`, and
       `create_circuit_port_on_pin_group(..., impedance=0.1)`
       accept the pin-group names directly.
  4. SIwave DCIR setup settings hierarchy (DC plane-with-vias case):
     - Legacy `.NET` `dc_setup.dc_settings` and `dc_setup.dc_advanced_settings`
     are replaced in gRPC by
       `dc_setup.settings.dc` (`use_dc_custom_settings`, `plot_jv`,
       `compute_inductance`) and
       `dc_setup.settings.core.dc_advanced` (`perform_adaptive_refinement`,
       `max_num_passes`, `mesh_vias`,
       `refine_vias`, and integer `percent_local_refinement`).
  5. SIwave SYZ exact DC point & sweep (wideband PDN impedance extraction):
     - `syz_setup.add_sweep(name=..., frequency_set=[["linear count", ...],
     ["log scale", ...]])` adds
       linear/log segments; `ScrSIwaveSyzComputeExactDcPoint 1` in `.exec` (or
       `pi_slider_position=1`)
       computes the exact DC point in SIwave SYZ.
  6. Bounding cutout (high-speed signal trace ROI cutout case):
     - `edb.cutout(signal_list=["SIG1"], reference_list=["GND"],
     extent_type="Bounding", ...)` must be
       called before `export_siwave_dc_results` (which closes `Edb`).
  7. Headless batch solve & native ASCII DCIR tables (DC plane-with-vias and
  PDN SYZ cases):
     - `siwave_ng.exe <edb_or_siw> <script.exec> -formatOutput` solves both SYZ
     (`ExecSyzSim`) and DCIR
       (`ExecDcSim`) headlessly in Session 0 and writes native ASCII result
       tables directly under
       `<stem>.siwaveresults/000X/000X.siwaveresults/0000/0000.{ced,comp,dcinfo,el,loopres,pathres,pwrtree,vcd,vias}`.
     - If invoking `siwave.exe -RunScriptAndExit` via
     `edb.export_siwave_dc_results`, pass `hidden=False`
       in interactive desktop sessions (because `hidden=True` passes
       `-embedding`, causing
       `siwave.exe` to exit immediately
       after COM registration without running the script) and copy `0000.siw`
       one level up next to
       `000X.siwaveresults`.
"""

import json
import os
import subprocess
import sys
import zipfile

from pyedb import Edb


def run_pyedb_siwave_workflow(cfg: dict) -> dict:
  """Builds a parametric EDB board, runs cutout, solves SIwave DCIR & SYZ, and archives .siwz."""
  out_dir = os.path.normpath(cfg["out_dir"])
  os.makedirs(out_dir, exist_ok=True)
  stem = cfg.get("stem", "pdn_hsio_board")
  edb_version = cfg.get("version", "2026.1")
  ansys_root = os.environ.get("ANSYSEM_ROOT261", "")
  siwave_ng_exe = cfg.get("siwave_ng_exe") or os.path.join(
      ansys_root, "siwave_ng.exe"
  )
  bus_width_mm = float(cfg.get("bus_width_mm", 2.0))
  bus_length_mm = float(cfg.get("bus_length_mm", 10.0))
  sink_current_a = float(cfg.get("sink_current_a", 2.0))

  edb_path = os.path.join(out_dir, f"{stem}.aedb")

  edb = Edb(edbpath=edb_path, edbversion=edb_version)
  try:
    # 1. Materials
    edb.materials.add_conductor_material(name="copper_sim", conductivity=5.8e7)
    edb.materials.add_dielectric_material(
        name="fr4_sim", permittivity=4.2, dielectric_loss_tangent=0.02
    )

    # 2. Stackup + Surface Roughness
    edb.stackup.add_layer(
        layer_name="GND",
        layer_type="signal",
        material="copper_sim",
        thickness="0.035mm",
        fillMaterial="fr4_sim",
    )
    edb.stackup.add_layer(
        layer_name="SUB1",
        base_layer="GND",
        method="add_on_top",
        layer_type="dielectric",
        material="fr4_sim",
        thickness="0.1mm",
    )
    edb.stackup.add_layer(
        layer_name="TOP",
        base_layer="SUB1",
        method="add_on_top",
        layer_type="signal",
        material="copper_sim",
        thickness="0.035mm",
        fillMaterial="fr4_sim",
    )
    top_layer = edb.stackup.layers["TOP"]
    top_layer.roughness_enabled = True
    top_layer.assign_roughness_model(
        model_type="huray",
        huray_radius="0.5um",
        huray_surface_ratio="2.9",
        apply_on_surface="all",
    )

    # 3. Design variables & parametric rectangles
    edb.add_design_variable("W_bus", f"{bus_width_mm}mm")
    edb.add_design_variable("L_bus", f"{bus_length_mm}mm")
    edb.modeler.create_rectangle(
        layer_name="TOP",
        net_name="VDD",
        lower_left_point=["0mm", "0mm"],
        upper_right_point=["L_bus", "W_bus"],
    )
    edb.modeler.create_rectangle(
        layer_name="GND",
        net_name="GND",
        lower_left_point=["-1mm", "-1mm"],
        upper_right_point=["12mm", "6mm"],
    )

    # 4. Signal trace + vertical gap edge ports
    trace_sig = edb.modeler.create_trace(
        path_list=[["0mm", "4mm"], ["10mm", "4mm"]],
        layer_name="TOP",
        width="0.18mm",
        net_name="SIG1",
        start_cap_style="Flat",
        end_cap_style="Flat",
    )
    edb.source_excitation.create_edge_port_vertical(
        trace_sig.id,
        ["0mm", "4mm"],
        port_name="P_SIG_NEAR",
        impedance=50.0,
        reference_layer="GND",
        hfss_type="Gap",
    )
    edb.source_excitation.create_edge_port_vertical(
        trace_sig.id,
        ["10mm", "4mm"],
        port_name="P_SIG_FAR",
        impedance=50.0,
        reference_layer="GND",
        hfss_type="Gap",
    )

    # 5. Padstacks, components, pin groups, DCIR excitations, and 0.1-Ohm PDN port
    edb.padstacks.create(
        padstackname="VIA_PAD",
        holediam="0.2mm",
        paddiam="0.4mm",
        antipaddiam="0.6mm",
        start_layer="TOP",
        stop_layer="GND",
    )
    v_vrm_p = edb.padstacks.place(
        ["1mm", "1mm"],
        "VIA_PAD",
        net_name="VDD",
        via_name="P_VRM_1",
        from_layer="TOP",
        to_layer="TOP",
        is_pin=True,
    )
    v_vrm_n = edb.padstacks.place(
        ["1mm", "1.5mm"],
        "VIA_PAD",
        net_name="GND",
        via_name="P_VRM_2",
        from_layer="TOP",
        to_layer="GND",
        is_pin=True,
    )
    v_snk_p = edb.padstacks.place(
        ["9mm", "1mm"],
        "VIA_PAD",
        net_name="VDD",
        via_name="P_SNK_1",
        from_layer="TOP",
        to_layer="TOP",
        is_pin=True,
    )
    v_snk_n = edb.padstacks.place(
        ["9mm", "1.5mm"],
        "VIA_PAD",
        net_name="GND",
        via_name="P_SNK_2",
        from_layer="TOP",
        to_layer="GND",
        is_pin=True,
    )
    edb.components.create(
        [v_vrm_p, v_vrm_n], component_name="U_VRM", placement_layer="TOP"
    )
    edb.components.create(
        [v_snk_p, v_snk_n], component_name="U_SINK", placement_layer="TOP"
    )

    edb.siwave.create_pin_group("U_VRM", ["P_VRM_1"], group_name="PG_VRM_POS")
    edb.siwave.create_pin_group("U_VRM", ["P_VRM_2"], group_name="PG_VRM_NEG")
    edb.siwave.create_pin_group("U_SINK", ["P_SNK_1"], group_name="PG_SNK_POS")
    edb.siwave.create_pin_group("U_SINK", ["P_SNK_2"], group_name="PG_SNK_NEG")

    edb.siwave.create_voltage_source_on_pin_group(
        "PG_VRM_POS",
        "PG_VRM_NEG",
        magnitude=1.0,
        name="VSRC_VRM",
        impedance=1e-6,
    )
    edb.siwave.create_current_source_on_pin_group(
        "PG_SNK_POS",
        "PG_SNK_NEG",
        magnitude=sink_current_a,
        name="ISRC_SINK",
    )
    edb.siwave.create_voltage_probe_on_pin_group(
        "VPROBE_SINK", "PG_SNK_POS", "PG_SNK_NEG"
    )
    edb.siwave.create_circuit_port_on_pin_group(
        "PG_SNK_POS", "PG_SNK_NEG", impedance=0.1, name="PORT_PDN_0P1"
    )

    # 6. SIwave DCIR setup (gRPC settings hierarchy)
    dc_setup = edb.create_siwave_dc_setup(name="SIwave_DC_1")
    dc_setup.settings.dc.use_dc_custom_settings = True
    dc_setup.settings.dc.plot_jv = True
    dc_setup.settings.dc.compute_inductance = False
    adv_dc = dc_setup.settings.core.dc_advanced
    adv_dc.perform_adaptive_refinement = True
    adv_dc.max_num_passes = 8
    adv_dc.min_num_passes = 2
    adv_dc.percent_local_refinement = 25
    adv_dc.energy_error = 1.0
    adv_dc.mesh_vias = True
    adv_dc.num_via_sides = 8
    adv_dc.refine_vias = True

    # 7. SIwave SYZ setup + frequency_set sweep
    syz_setup = edb.create_siwave_syz_setup(name="SIwave_SYZ_1")
    syz_setup.add_sweep(
        name="SYZ_Sweep1",
        frequency_set=[
            ["linear count", "1MHz", "10MHz", 5],
            ["log scale", "10MHz", "1GHz", 10],
        ],
    )

    edb.save_edb()
  finally:
    edb.close_edb()

  # 8. Cutout on a separate reopened Edb instance BEFORE export_siwave_dc_results
  edb_cut = Edb(edbpath=edb_path, edbversion=edb_version)
  cutout_path = os.path.join(out_dir, f"{stem}_sig1_cutout.aedb")
  edb_cut.cutout(
      signal_list=["SIG1"],
      reference_list=["GND"],
      extent_type="Bounding",
      expansion_size=0.001,
      use_round_corner=False,
      output_aedb_path=cutout_path,
      open_cutout_at_end=False,
  )
  edb_cut.close_edb()

  # 9. Headless batch solve via siwave_ng.exe
  exec_path = os.path.join(out_dir, "run_siwave.exec")
  with open(exec_path, "w", encoding="utf-8") as f:
    f.write("SetNumCpus 4\n")
    f.write("ScrSIwaveSyzComputeExactDcPoint 1\n")
    f.write("ExecSyzSim\n")
    f.write("ExecDcSim\n")
    f.write("SaveSiw\n")

  proc = subprocess.run(
      [siwave_ng_exe, edb_path, exec_path, "-formatOutput"],
      cwd=out_dir,
      capture_output=True,
      text=True,
      timeout=300,
      check=True,
  )

  # 10. Package .siw + .siwaveresults into .siwz archive
  siw_path = os.path.join(out_dir, f"{stem}.siw")
  siw_res_dir = os.path.join(out_dir, f"{stem}.siwaveresults")
  siwz_path = os.path.join(out_dir, f"{stem}.siwz")
  with zipfile.ZipFile(siwz_path, "w", zipfile.ZIP_DEFLATED) as zf:
    if os.path.exists(siw_path):
      zf.write(siw_path, os.path.basename(siw_path))
    if os.path.exists(siw_res_dir):
      for root, _, files in os.walk(siw_res_dir):
        for file in files:
          full_p = os.path.join(root, file)
          zf.write(full_p, os.path.relpath(full_p, out_dir))

  return {
      "returncode": proc.returncode,
      "edb_path": edb_path,
      "cutout_path": cutout_path,
      "siw_path": siw_path,
      "siwz_path": siwz_path,
  }


def main():
  with open(sys.argv[1], "r", encoding="utf-8") as f:
    cfg = json.load(f)
  res = run_pyedb_siwave_workflow(cfg)
  print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
  main()
