# Verified: Ansys Electronics Desktop 2026 R1 (2D Extractor Q2D + Circuit Nexxim), PyAEDT 1.7.0,
# non-graphical desktop on Windows, L2 API verification 2026-10-21.
"""Q2D RLGC matrix/convergence/mesh-stats export and Circuit (Nexxim) DEC sweep with variable-valued L and C.

Usage:
  python q2d_matrix_and_circuit_dec_sweep.py <cfg.json>
cfg:
  {"out_dir": "<dir>", "stem": "q2d_cir_demo", "version": "2026.1"}

Verified traps & working forms (AEDT 2026 R1, PyAEDT 1.7.0):
  1. Q2d.assign_single_conductor(assignment=[sig_obj], ...):
     - In PyAEDT 1.7.0 (`q3d.py:2870`), `assign_single_conductor` accesses
     `i.name`, `t_obj.edges`, and `t_obj.faces[0].area`
       on `assignment`! Passing `assignment=["SIG"]` (list of strings) raises
       `AttributeError: 'str' object has no attribute 'name'`.
     - Pass the `Object3d` returned by `modeler.create_rectangle(...)` (e.g.
     `assignment=[sig_obj]`).
  2. Q2d.export_matrix_data(file_name, problem_type="CG, RL", setup="S",
  sweep="SW", freq=1000000000, precision=15):
     - CRITICAL PyAEDT 1.7.0 unit bug: `q.units.frequency` is `"GHz"`. Inside
     `q3d.py:export_matrix_data`,
       `if freq_unit != self.units.frequency:` skips unit conversion when
       `freq_unit="GHz"`, passing bare `"1"` to
       `odesign.ExportMatrixData` (which interprets bare numbers in **Hz** ->
       `1Hz`, producing empty matrix tables!).
       And when `freq=None`,
       `re.compile(r"(\\d+)\\s*(\\w+)").match("1GHz").groups()[0]` strips
       `"GHz"` and also passes `"1"` (`1Hz`)!
     - Working form: pass `freq` in **Hz** as an integer or string (e.g.
     `freq=1000000000` for 1 GHz) with `freq_unit=None`,
       and `problem_type="CG, RL"` (comma + space, because `q3d.py` splits on
       `", "`). Verified output:
       `Frequency: 1GHz`, `C = 1.073801652265740E+02 pF/m`, `L =
       2.903388671144864E+02 nH/m`, `R = 2.295615529026609E+01 ohm/m`.
  3. Q2d.export_convergence("S", output_file="<dir>/q2d_S.conv"):
     - Unlike HFSS 3D (which writes `<stem>.conv`), Q2D writes TWO files:
     `<stem>CG.conv` and `<stem>CGRL.conv`, and returns
       the path `<dir>/q2d_SCGRL.conv`.
  4. Circuit (Nexxim) DEC sweep + variable-valued inductor/capacitor:
     - `sch.create_inductor(name="L1", value="Lvar", location=...)` and
     `sch.create_capacitor(name="C1", value="Cvar", ...)`
       bind component parameters `L="Lvar"` and `C="Cvar"` to project/design
       variables `c["Lvar"] = "0.5nH"`, `c["Cvar"] = "100nF"`.
     - `su = c.create_setup("LNA"); su.props["SweepDefinition"]["Data"] = "DEC
     0.1MHz 1000MHz 2000"; su.update()`
       solves 4 decades x 2000 points/decade = 8,001 frequency points from
       `0.0001 GHz` to `1.0 GHz`.
"""

import json
import os
import sys

from ansys.aedt.core import Circuit, Desktop, Q2d


def run_q2d_and_circuit(out_dir, stem="q2d_cir_demo", version="2026.1"):
  out_dir = os.path.normpath(out_dir)
  os.makedirs(out_dir, exist_ok=True)
  proj = os.path.join(out_dir, f"{stem}.aedt")
  for p in (proj, proj + ".lock"):
    if os.path.exists(p):
      os.remove(p)

  desk = Desktop(
      version=version, non_graphical=True, new_desktop=True, close_on_exit=True
  )
  try:
    q = Q2d(
        project=proj,
        design="MS2D",
        version=version,
        non_graphical=True,
        new_desktop=False,
        port=desk.port,
    )
    q["w"] = "0.4mm"
    q["h"] = "0.2mm"
    q["t"] = "0.018mm"
    q.materials.add_material("diel36")
    q.materials["diel36"].permittivity = 3.6
    m = q.modeler
    m.create_rectangle([-2, 0, 0], [4, 0.2], name="SUB", material="diel36")
    gnd_obj = m.create_rectangle(
        [-2, -0.018, 0], [4, 0.018], name="GND", material="copper"
    )
    sig_obj = m.create_rectangle(
        ["-w/2", "h", 0], ["w", "t"], name="SIG", material="copper"
    )
    q.assign_single_conductor(
        assignment=[sig_obj],
        name="SIG",
        conductor_type="SignalLine",
        solve_option="SolveInside",
    )
    q.assign_single_conductor(
        assignment=[gnd_obj],
        name="GND",
        conductor_type="ReferenceGround",
        solve_option="SolveInside",
    )
    st = q.create_setup("S")
    st.props["AdaptiveFreq"] = "1GHz"
    st.update()
    st.create_frequency_sweep(
        unit="GHz",
        start_frequency=0.1,
        stop_frequency=10,
        num_of_freq_points=100,
        name="SW",
        sweep_type="Discrete",
    )
    q.analyze(cores=4)
    f_rlgc = os.path.join(out_dir, "q2d_matrix_rlgc_1e9Hz.txt")
    q.export_matrix_data(
        file_name=f_rlgc,
        problem_type="CG, RL",
        setup="S",
        sweep="SW",
        freq=1000000000,
        precision=15,
    )
    conv_ret = q.export_convergence(
        "S", output_file=os.path.join(out_dir, "q2d_S.conv")
    )
    mstat_ret = q.export_mesh_stats(
        "S", output_file=os.path.join(out_dir, "q2d_S.mstat")
    )

    c = Circuit(
        project=proj,
        design="DECAP",
        version=version,
        non_graphical=True,
        new_desktop=False,
        port=desk.port,
    )
    c["Lvar"] = "0.5nH"
    c["Cvar"] = "100nF"
    sch = c.modeler.schematic
    p1 = sch.create_interface_port("Port1", location=[0.0, 0.0])
    ind = sch.create_inductor(name="L1", value="Lvar", location=[0.01, 0.0])
    cap = sch.create_capacitor(name="C1", value="Cvar", location=[0.02, 0.0])
    gnd = sch.create_gnd(location=[0.03, -0.01])
    lp = sorted(ind.pins, key=lambda p: p.location[0])
    cp = sorted(cap.pins, key=lambda p: p.location[0])
    p1.pins[0].connect_to_component(lp[0], use_wire=True)
    lp[1].connect_to_component(cp[0], use_wire=True)
    cp[1].connect_to_component(gnd.pins[0], use_wire=True)
    su = c.create_setup("LNA")
    su.props["SweepDefinition"]["Data"] = "DEC 0.1MHz 1000MHz 2000"
    su.update()
    c.analyze_setup("LNA")
    c.post.create_report(
        expressions=["mag(Z(Port1,Port1))"],
        setup_sweep_name="LNA",
        domain="Sweep",
        plot_name="Z11",
    )
    z11_csv = c.post.export_report_to_csv(out_dir, "Z11")
    c.save_project()
    return {
        "q2d_matrix": f_rlgc,
        "q2d_conv": conv_ret,
        "q2d_mstat": mstat_ret,
        "circuit_z11_csv": z11_csv,
    }
  finally:
    desk.release_desktop(close_projects=True, close_on_exit=True)


def main():
  cfg = json.load(open(sys.argv[1]))
  print(
      json.dumps(
          run_q2d_and_circuit(
              cfg["out_dir"],
              cfg.get("stem", "q2d_cir_demo"),
              cfg.get("version", "2026.1"),
          ),
          indent=1,
          default=str,
      )
  )


if __name__ == "__main__":
  main()
