# Verified: Ansys Electronics Desktop 2026 R1 HFSS 3D Layout + SIwave in 3D Layout, PyAEDT 1.7.0, PyEDB 0.84.2,
# non-graphical desktop on Windows, L2 API verification 2026-10-21.
"""Import an EDB into HFSS 3D Layout, configure extents, nested adaptive setup keys, sweeps, and SIwave setups, solve & export.

Usage:
  python hfss3dlayout_import_setup_sweeps.py <cfg.json>
cfg:
  {"aedb": "<dir>/board_edb.aedb", "out_dir": "<dir>", "version": "2026.1"}

Verified traps & working forms (AEDT 2026 R1, PyAEDT 1.7.0):
  1. Importing an .aedb into HFSS 3D Layout:
     - Hfss3dLayout.import_edb(aedb_path) calls
     oimport_export.ImportEDB("<aedb>/edb.def"), which opens a NEW project
       in Desktop named after the .aedb stem (e.g. "board_edb"), and then calls
       self.__init__(project=project_name,
       design=design_name) WITHOUT port=desk.port (which detaches/corrupts
       grpc_plugin if another AEDT session is
       running on the host, or collides if the initial host project already has
       the same stem as the .aedb).
     - Safe pattern: give the initial host project a distinct stem (or call
     oimport_export.ImportEDB("<aedb>/edb.def")
       directly) and then bind `h = Hfss3dLayout(project=edb_stem, version=VER,
       non_graphical=True, new_desktop=False,
       port=desk.port)`.
  2. Reading imported port properties in Hfss3dLayout:
     - `Hfss3dLayout.excitation_objects` does NOT exist in PyAEDT 1.7.0 (raises
     AttributeError).
     - Use `h.port_list` for port names and `h.oeditor.GetProperties("EM
     Design", f"Excitations:{p}")` +
       `h.oeditor.GetPropertyValue("EM Design", f"Excitations:{p}", prop)` to
       read port properties (Impedance='50',
       HFSS Type='Gap', Reference='GND:GND:rect__0', Orientation='Vertical').
  3. HFSS 3D Layout setup keys are NESTED (flat HFSS 3D keys
  MaxDeltaS/MaxPasses/MinConvergedPasses return None):
     - `afd =
     s.props["AdaptiveSettings"]["SingleFrequencyDataList"]["AdaptiveFrequencyData"]`
       `afd["AdaptiveFrequency"] = "10GHz"; afd["MaxDelta"] = "0.02";
       afd["MaxPasses"] = 8`
     - `s.props["AdaptiveSettings"]["MinPasses"] = 2`
       `s.props["AdaptiveSettings"]["MinConvergedPasses"] = 2`
       `s.props["AdaptiveSettings"]["MaxRefinePerPass"] = 30`
     - `s.update()` (confirmed in exported .conv: Maximum 8, Target 0.02,
     Converged in 6 passes at 0.015758).
  4. Sweeps in HFSS 3D Layout:
     - `h.create_linear_count_sweep(setup="H1", unit="GHz", start_frequency=0,
     stop_frequency=20, num_of_freq_points=201,
       name="IS", sweep_type="Interpolating", interpolation_tol_percent=0.1,
       interpolation_max_solutions=250)`
       sets `FreqSweepType='kInterpolating'`, `SAbsError=0.001` (from 0.1%),
       `EnforcePassivity=True`,
       `PassivityTolerance=0.0001`, `MaxSolutions=250`, `Sweeps.Data='LINC 0GHz
       20GHz 201'`.
  5. SIwave setups in HFSS 3D Layout:
     - `h.create_setup("SIWAC", setup_type="SiwaveAC3DLayout")`
     (`SolveSetupType='SIwave'`) +
       `h.create_linear_count_sweep(setup="SIWAC", ...)` +
       `h.analyze_setup("SIWAC", cores=4)` +
       `h.export_touchstone(setup="SIWAC", sweep="SW1", output_file=...)`.
     - `h.create_setup("SIWDC", setup_type="SiwaveDC3DLayout")`
     (`SolveSetupType='SIwaveDCIR'`).
"""

import json
import os
import sys

from ansys.aedt.core import Desktop, Hfss3dLayout


def run_h3dl(aedb_path, out_dir, version="2026.1", cores=4):
  aedb_path = os.path.normpath(aedb_path)
  out_dir = os.path.normpath(out_dir)
  os.makedirs(out_dir, exist_ok=True)
  edb_stem = os.path.splitext(os.path.basename(aedb_path))[0]
  host_proj = os.path.join(out_dir, "_host_loader.aedt")
  for p in (host_proj, host_proj + ".lock"):
    if os.path.exists(p):
      os.remove(p)

  desk = Desktop(
      version=version, non_graphical=True, new_desktop=True, close_on_exit=True
  )
  try:
    h0 = Hfss3dLayout(
        project=host_proj,
        version=version,
        non_graphical=True,
        new_desktop=False,
        port=desk.port,
    )
    h0.oimport_export.ImportEDB(os.path.join(aedb_path, "edb.def"))
    h = Hfss3dLayout(
        project=edb_stem,
        version=version,
        non_graphical=True,
        new_desktop=False,
        port=desk.port,
    )

    port_props = {
        p: {
            k: h.oeditor.GetPropertyValue("EM Design", f"Excitations:{p}", k)
            for k in h.oeditor.GetProperties("EM Design", f"Excitations:{p}")
        }
        for p in h.port_list
    }
    h.edit_hfss_extents(
        diel_extent_type="BboxExtent",
        diel_extent_horizontal_padding="0",
        air_extent_type="BboxExtent",
        air_truncate_model_at_ground_layer=False,
        air_vertical_positive_padding="3mm",
        air_vertical_negative_padding="1mm",
        air_horizontal_padding="3.8mm",
        airbox_values_as_dim=True,
    )
    s = h.create_setup("H1")
    afd = s.props["AdaptiveSettings"]["SingleFrequencyDataList"][
        "AdaptiveFrequencyData"
    ]
    afd["AdaptiveFrequency"] = "10GHz"
    afd["MaxDelta"] = "0.02"
    afd["MaxPasses"] = 8
    s.props["AdaptiveSettings"]["MinPasses"] = 2
    s.props["AdaptiveSettings"]["MinConvergedPasses"] = 2
    s.props["AdaptiveSettings"]["MaxRefinePerPass"] = 30
    s.update()

    h.create_linear_count_sweep(
        setup="H1",
        unit="GHz",
        start_frequency=0,
        stop_frequency=20,
        num_of_freq_points=201,
        name="IS",
        sweep_type="Interpolating",
        interpolation_tol_percent=0.1,
        interpolation_max_solutions=250,
    )
    h.create_linear_count_sweep(
        setup="H1",
        unit="GHz",
        start_frequency=1,
        stop_frequency=20,
        num_of_freq_points=5,
        name="DS",
        sweep_type="Discrete",
    )

    h.create_setup("SIWAC", setup_type="SiwaveAC3DLayout")
    h.create_setup("SIWDC", setup_type="SiwaveDC3DLayout")
    h.create_linear_count_sweep(
        setup="SIWAC",
        unit="GHz",
        start_frequency=0.01,
        stop_frequency=5,
        num_of_freq_points=50,
        name="SW1",
        sweep_type="Interpolating",
    )

    h.save_project()
    ok_h1 = h.analyze_setup("H1", cores=cores)
    ts_is = h.export_touchstone(
        setup="H1", sweep="IS", output_file=os.path.join(out_dir, "h3dl_IS.s2p")
    )
    ts_ds = h.export_touchstone(
        setup="H1", sweep="DS", output_file=os.path.join(out_dir, "h3dl_DS.s2p")
    )
    conv = h.export_convergence(
        "H1", output_file=os.path.join(out_dir, "h3dl_H1.conv")
    )
    mstat = h.export_mesh_stats(
        "H1", output_file=os.path.join(out_dir, "h3dl_H1.mstat")
    )
    prof = h.export_profile(
        "H1", output_file=os.path.join(out_dir, "h3dl_H1.prof")
    )

    ok_siw = h.analyze_setup("SIWAC", cores=cores)
    ts_siw = h.export_touchstone(
        setup="SIWAC",
        sweep="SW1",
        output_file=os.path.join(out_dir, "h3dl_siwave.s2p"),
    )
    h.save_project()
    return {
        "designs": h.design_list,
        "ports": h.port_list,
        "port_props": port_props,
        "ok_h1": ok_h1,
        "ts_is": ts_is,
        "ts_ds": ts_ds,
        "conv": conv,
        "mstat": mstat,
        "prof": prof,
        "ok_siw": ok_siw,
        "ts_siw": ts_siw,
    }
  finally:
    desk.release_desktop(close_projects=True, close_on_exit=True)


def main():
  cfg = json.load(open(sys.argv[1]))
  print(
      json.dumps(
          run_h3dl(cfg["aedb"], cfg["out_dir"], cfg.get("version", "2026.1")),
          indent=1,
          default=str,
      )
  )


if __name__ == "__main__":
  main()
