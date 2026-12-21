"""Keysight ADS 2027 Circuit (`hpeesofsim`) & Momentum (`MomEngine`) Solver Setup & Execution.

Verified against Keysight ADS 2027 (hpeesofsim / MomEngine_64 2027.00.303)
(ledger keys `ADS_TRAN_VTPULSE_VTSINE_AELE_FS_ARCHIVE`,
`ADS_SWEEPPLAN_MULTI_SEGMENT_AND_DEC`,
`ADS_LC_ELEMENTS_AND_CALCZ_COLUMNS`,
`ADS_TERM_NON50_AND_36_SEQ_RUNS`,
`ADS_SNP_TOUCHSTONE_NETLIST_BLOCK`,
`MOM_DE_LAYOUT_SUBSTRATE_AND_BATCH_SOLVE`,
`MOM_MESH_DENSITY_EDGEMESH_AND_AFS_902`):
- Transient voltage sources (`VtPulse`, `VtSine`) MUST netlist as `V_Source`
  instances using built-in time expressions
  `pulse(time, Low, High, Delay, Rise, Fall, Width, Period)` and
  `damped_sin(time, Offset, Amplitude, Freq, Delay, Damping, Phase)`.
- In `pulse()`, `Width` is the 100% flat-top high duration, so for a desired
  50%-amplitude FWHM pulse width `tau50`, set
  `Width = tau50 - 0.5 * (t_rise + t_fall)`.
- `aele <var>=fs(v_node, f_min, f_max, n_freqs, 1, 0, t_start, t_stop);`
  computes complex Fourier series coefficients during `Tran`, storing each
  equation in dataset block `aele_<k>.<TranName>` and transient waveforms in
  `<TranName>.TRAN`.
- Momentum batch solver:
  1. Write `proj.{cfg,opt,prt,pin,ltd,sub,sti,geo,msk,map}` in `<sim_dir>`.
  2. Run `MomEngine.exe -O -3D proj proj` (generates `proj.afs`, `proj.cti`,
     `proj.stm`, `proj.sta`).
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import Dict, Mapping, Optional, Tuple


def build_vtpulse_vsource_card(
    inst_name: str,
    node_plus: str,
    node_minus: str = "0",
    v_low: float = 0.0,
    v_high: float = 1.0,
    delay_ns: float = 1.0,
    t_rise_ns: float = 0.1,
    t_fall_ns: float = 0.1,
    tau50_fwhm_ns: float = 2.0,
    period_ns: float = 10.0,
) -> str:
  """Build a verified `V_Source` card for `VtPulse` with exact 50%-amplitude FWHM `tau50_fwhm_ns`."""
  flat_width_ns = tau50_fwhm_ns - 0.5 * (t_rise_ns + t_fall_ns)
  return (
      f'V_Source:{inst_name} {node_plus} {node_minus} Type="VtPulse"'
      f" V_Tran=pulse(time, {v_low} V, {v_high} V, {delay_ns} nsec, {t_rise_ns}"
      f" nsec, {t_fall_ns} nsec, {flat_width_ns:.6g} nsec, {period_ns} nsec)"
      " SaveCurrent=1"
  )


def build_vtsine_vsource_card(
    inst_name: str,
    node_plus: str,
    node_minus: str = "0",
    v_offset: float = 0.0,
    v_amp: float = 1.0,
    freq_mhz: float = 100.0,
) -> str:
  """Build a verified `V_Source` card for `VtSine` using `damped_sin()`."""
  return (
      f'V_Source:{inst_name} {node_plus} {node_minus} Type="VtSine"'
      f" Vdc={v_offset} V V_Tran=damped_sin(time, {v_offset} V, {v_amp} V,"
      f" {freq_mhz} MHz, 0 nsec, 0, 0) SaveCurrent=1"
  )


def build_tran_and_fs_cards(
    tran_name: str = "Tran1",
    stop_time_ns: float = 100.0,
    max_time_step_ps: float = 5.0,
    fs_specs: Optional[
        list[Tuple[str, str, float, float, int, float, float]]
    ] = None,
) -> str:
  """Build `Tran:<tran_name>`, `OutputPlan`, and optional `aele <var>=fs(...);` lines (`ADS_TRAN_VTPULSE_VTSINE_AELE_FS_ARCHIVE`).

  Args:
      tran_name: Transient controller instance name.
      stop_time_ns: Stop time in nanoseconds.
      max_time_step_ps: Maximum time step in picoseconds.
      fs_specs: Optional list of `(var_name, signal_expr, f_min_hz, f_max_hz,
        n_freqs, t_start_ns, t_stop_ns)`. The 5th argument to `fs()` is the
        literal `1` and the 6th is `0` (Rectangle window).

  Returns:
      Multi-line netlist string.
  """
  out_plan = f"{tran_name}_Output"
  lines = [
      f"Tran:{tran_name} StartTime=0.0 nsec StopTime={stop_time_ns} nsec"
      f" MaxTimeStep={max_time_step_ps * 1e-3:g} nsec LimitStepForTL=yes"
      f' TimeStepControl=2 OutputAllPoints=yes OutputPlan="{out_plan}"',
      (
          f'OutputPlan:{out_plan} Type="Output" UseNodeNestLevel=yes'
          " NodeNestLevel=2 UseEquationNestLevel=yes EquationNestLevel=2"
          " UseSavedEquationNestLevel=yes SavedEquationNestLevel=2"
      ),
  ]
  if fs_specs:
    for (
        var_name,
        sig_expr,
        f_min,
        f_max,
        n_freqs,
        t_start_ns,
        t_stop_ns,
    ) in fs_specs:
      lines.append(
          f"aele {var_name}=fs({sig_expr}, {f_min} Hz, {f_max} Hz, {n_freqs}, "
          f"1, 0, {t_start_ns} nsec, {t_stop_ns} nsec);"
      )
  return "\n".join(lines)


def build_momentum_opt_and_sti(
    cells_per_wavelength: int = 20,
    edgemesh_enable: bool = True,
    mesh_reduction: bool = True,
    three_d_cur: bool = True,
    solver_type: int = 0,
    mesh_seed: int = 0,
    f_start_ghz: float = 0.05,
    f_stop_ghz: float = 20.0,
    f_step_ghz: float = 4.0,
    max_afs_samples: int = 50,
) -> Tuple[str, str]:
  """Generate `proj.opt` and `proj.sti` files for `MomEngine` (`MOM_MESH_DENSITY_EDGEMESH_AND_AFS_902`)."""
  edge_flag = 1 if edgemesh_enable else 0
  red_flag = 1 if mesh_reduction else 0
  cur_flag = 1 if three_d_cur else 0
  opt_txt = (
      f"SOLVER_TYPE {solver_type};\n"
      f"MESH_REDUCTION {red_flag};\n"
      f"CELLS_PER_WAVELENGTH {cells_per_wavelength};\n"
      f"EDGEMESH_ENABLE {edge_flag};\n"
      f"MESH_SEED {mesh_seed};\n"
      f"THREE_D_CUR {cur_flag};\n"
  )
  sti_txt = (
      f"START {f_start_ghz:.6f} STOP {f_stop_ghz:.6f} STEP {f_step_ghz:.6f},\n"
      f"AFS S_50 MAXSAMPLES {max_afs_samples} SAMPLING ALL NORMAL;\n"
  )
  return opt_txt, sti_txt


def run_momentum_batch(
    sim_dir: str,
    proj_files: Mapping[str, str],
    hpeesof_dir: Optional[str] = None,
    timeout_s: int = 900,
) -> Dict[str, object]:
  """Write `proj.{cfg,opt,prt,pin,ltd,sub,sti,geo,msk,map}` and run `MomEngine.exe -O -3D proj proj` (`MOM_DE_LAYOUT_SUBSTRATE_AND_BATCH_SOLVE`)."""
  ads_root = hpeesof_dir or os.environ.get("HPEESOF_DIR", "")
  if not ads_root:
    raise ValueError("HPEESOF_DIR must be provided or set in the environment.")
  bin_dir = os.path.join(ads_root, "bin")
  mom_exe = os.path.join(bin_dir, "MomEngine.exe")
  if not os.path.exists(mom_exe):
    mom_exe = os.path.join(bin_dir, "MomEngine")

  os.makedirs(sim_dir, exist_ok=True)
  for fname, content in proj_files.items():
    with open(os.path.join(sim_dir, fname), "w", encoding="utf-8") as f:
      f.write(content)

  env = os.environ.copy()
  env["HPEESOF_DIR"] = ads_root
  env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")

  t0 = time.time()
  cmd = [mom_exe, "-O", "-3D", "proj", "proj"]
  proc = subprocess.run(
      cmd,
      cwd=sim_dir,
      env=env,
      capture_output=True,
      text=True,
      timeout=timeout_s,
  )
  if proc.returncode != 0:
    raise RuntimeError(
        f"Command {cmd} failed (rc={proc.returncode}):\n"
        f"{proc.stdout}\n{proc.stderr}"
    )

  afs_path = os.path.join(sim_dir, "proj.afs")
  if not os.path.exists(afs_path):
    raise RuntimeError(f"Momentum solve did not produce {afs_path}")
  return {
      "sim_dir": sim_dir,
      "afs_path": afs_path,
      "cti_path": os.path.join(sim_dir, "proj.cti"),
      "stm_path": os.path.join(sim_dir, "proj.stm"),
      "sta_path": os.path.join(sim_dir, "proj.sta"),
      "elapsed_s": round(time.time() - t0, 3),
  }
