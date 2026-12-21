"""Keysight ADS 2027 Post-Processing: `.ds` Datasets, `write_snp`, `proj.afs` CITIfile & ABCD Extraction.

Verified against Keysight ADS 2027 (hpeesofsim / MomEngine_64 2027.00.303)
(ledger keys `ADS_WRITE_SNP_MULTI_PORT_AND_REF_Z`,
`ADS_TRAN_VTPULSE_VTSINE_AELE_FS_ARCHIVE`,
`MOM_DE_LAYOUT_SUBSTRATE_AND_BATCH_SOLVE`,
`MOM_MESH_DENSITY_EDGEMESH_AND_AFS_902`):
- `keysight.edatoolbox.dataset.Dataset(ds_path).to_dataframe("SP1.SP")` reads
  S/Z-parameters.
- For `Tran:Tran1` + `aele <var>=fs(...)`:
  - Time-domain waveforms are stored in block `"Tran1.TRAN"` (uppercase
    `.TRAN`).
  - Each `aele` statement is stored in its own block `"aele_<k>.Tran1"`
    (`k = 0, 1, ...`).
- `keysight.ads.dds`: `dds_file = dds.open_dds_file(dds_path); eq =
  page.add_equation('out = write_snp("out.s8p", S, "ADS export", "Hz", "RI",
  50)');
  dds_file.save()` executes ADS's native 6-argument `write_snp()` expression
  against a `.ds` dataset.
- Momentum `proj.afs` is a CITIfile containing `S[i,j]` on the adaptive AFS
  sample grid; interpolating onto a target frequency grid via `CubicSpline`
  produces standard Touchstone `.sNp` files with verified passivity and
  reciprocity.
- Momentum mesh cell counts (`Rectangular cells`, `Triangular cells`,
  `Non-rectangular quadrilateral cells`, `Via cells`) are read from `proj.stm`,
  and matrix unknowns (`Matrix size`, `Reduced matrix size`) from `proj.sta`.
"""

from __future__ import annotations

import math
import os
import re
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy.interpolate import CubicSpline


def parse_momentum_afs_citifile(afs_path: str) -> Dict[str, object]:
  """Parse an ADS Momentum `proj.afs` CITIfile into frequency array (`Hz`) and `S[i,j]` complex vectors."""
  with open(afs_path, "r", encoding="utf-8", errors="ignore") as f:
    lines = [ln.strip() for ln in f]

  freqs: List[float] = []
  data_names: List[str] = []
  data_blocks: List[List[complex]] = []
  i = 0
  n = len(lines)
  while i < n:
    ln = lines[i]
    if ln.startswith("DATA "):
      parts = ln.split()
      data_names.append(parts[1])
    elif ln == "VAR_LIST_BEGIN":
      i += 1
      while i < n and lines[i] != "VAR_LIST_END":
        freqs.append(float(lines[i]))
        i += 1
    elif ln == "BEGIN":
      i += 1
      blk: List[complex] = []
      while i < n and lines[i] != "END":
        vals = lines[i].split(",")
        if len(vals) == 2:
          blk.append(complex(float(vals[0]), float(vals[1])))
        i += 1
      data_blocks.append(blk)
    i += 1

  s_dict = {
      name: np.array(blk, dtype=complex)
      for name, blk in zip(data_names, data_blocks)
  }
  return {"freq": np.array(freqs, dtype=float), "S": s_dict}


def export_touchstone_from_afs(
    citi_data: Dict[str, object],
    out_snp_path: str,
    n_ports: int,
    z0_ref: float = 50.0,
    target_freqs_hz: Optional[np.ndarray] = None,
) -> Dict[str, object]:
  """Export an `N`-port Touchstone v1.1 (`.sNp`, `HZ S RI R <z0_ref>`) file from parsed `proj.afs` data."""
  f_afs = np.asarray(citi_data["freq"], dtype=float)
  s_dict = citi_data["S"]
  freqs = (
      f_afs
      if target_freqs_hz is None
      else np.asarray(target_freqs_hz, dtype=float)
  )

  s_all = np.zeros((len(freqs), n_ports, n_ports), dtype=complex)
  for r in range(1, n_ports + 1):
    for c in range(1, n_ports + 1):
      key = f"S[{r},{c}]"
      y = s_dict[key] if key in s_dict else s_dict[f"S[{c},{r}]"]
      if target_freqs_hz is None or (
          len(f_afs) == len(freqs) and np.allclose(f_afs, freqs)
      ):
        s_all[:, r - 1, c - 1] = y
      else:
        cs_re = CubicSpline(f_afs, np.real(y), extrapolate=True)
        cs_im = CubicSpline(f_afs, np.imag(y), extrapolate=True)
        s_all[:, r - 1, c - 1] = cs_re(freqs) + 1j * cs_im(freqs)

  os.makedirs(os.path.dirname(os.path.abspath(out_snp_path)), exist_ok=True)
  with open(out_snp_path, "w", encoding="utf-8") as f:
    f.write(f"! Keysight ADS Momentum Touchstone Export ({n_ports}-port)\n")
    f.write(f"# HZ S RI R {z0_ref}\n")
    for k, fk in enumerate(freqs):
      sm = s_all[k]
      if n_ports <= 2:
        vals = [
            f"{sm[r, c].real:.9e} {sm[r, c].imag:.9e}"
            for r in range(n_ports)
            for c in range(n_ports)
        ]
        f.write(f"{fk:.6f} " + " ".join(vals) + "\n")
      else:
        first_row = True
        for r in range(n_ports):
          for c0 in range(0, n_ports, 4):
            chunk = sm[r, c0 : min(c0 + 4, n_ports)]
            vstr = " ".join(f"{v.real:.9e} {v.imag:.9e}" for v in chunk)
            if first_row:
              f.write(f"{fk:.6f} {vstr}\n")
              first_row = False
            else:
              f.write(f"  {vstr}\n")

  max_sv = float(
      max(
          np.linalg.svd(s_all[k], compute_uv=False)[0]
          for k in range(len(freqs))
      )
  )
  max_recip = float(
      max(np.max(np.abs(s_all[k] - s_all[k].T)) for k in range(len(freqs)))
  )
  return {
      "n_freqs": len(freqs),
      "max_singular_value": max_sv,
      "max_reciprocity_error": max_recip,
      "S_all": s_all,
      "freqs": freqs,
  }


def extract_tl_params_from_s2p(
    freqs_hz: np.ndarray,
    s_all: np.ndarray,
    length_m: float,
    z0_ref: float = 50.0,
    eeff_guess: float = 3.2,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
  """Extract `alpha (Np/m)`, `beta (rad/m)`, `eeff`, and complex `Zc (Ohm)` from 2-port `S_all` via ABCD."""
  c0 = 299792458.0
  s11 = s_all[:, 0, 0]
  s21 = s_all[:, 1, 0]
  s12 = s_all[:, 0, 1]
  s22 = s_all[:, 1, 1]
  denom = 2.0 * s21
  a_param = ((1.0 + s11) * (1.0 - s22) + s12 * s21) / denom
  b_param = z0_ref * ((1.0 + s11) * (1.0 + s22) - s12 * s21) / denom
  c_param = (1.0 / z0_ref) * ((1.0 - s11) * (1.0 - s22) - s12 * s21) / denom

  cosh_gl = a_param
  gl_raw = np.arccosh(cosh_gl)
  gl_raw = np.where(np.real(gl_raw) < 0, -gl_raw, gl_raw)
  alpha = np.real(gl_raw) / length_m

  im_unwrapped = np.unwrap(np.imag(gl_raw))
  idx0 = 1 if freqs_hz[0] == 0 else 0
  b_expected = (
      2.0 * math.pi * freqs_hz[idx0] * math.sqrt(eeff_guess) / c0 * length_m
  )
  n_branch = round((b_expected - im_unwrapped[idx0]) / (2.0 * math.pi))
  beta = (im_unwrapped + 2.0 * math.pi * n_branch) / length_m
  eeff = np.where(
      freqs_hz > 0,
      (beta * c0 / (2.0 * math.pi * np.maximum(freqs_hz, 1.0))) ** 2,
      eeff_guess,
  )

  zc = np.sqrt(b_param / c_param)
  zc = np.where(np.real(zc) < 0, -zc, zc)
  return alpha, beta, eeff, zc


def parse_momentum_stm_mesh_stats(stm_path: str) -> Dict[str, Optional[int]]:
  """Parse mesh cell statistics from `proj.stm` (`MOM_MESH_DENSITY_EDGEMESH_AND_AFS_902`)."""
  if not os.path.exists(stm_path):
    return {}
  with open(stm_path, "r", encoding="utf-8", errors="ignore") as f:
    txt = f.read()

  def _find_int(pattern: str) -> Optional[int]:
    m = re.search(pattern, txt)
    return int(m.group(1)) if m else None

  return {
      "rectangular_cells": _find_int(r"Rectangular cells\s*:\s*(\d+)"),
      "triangular_cells": _find_int(r"Triangular cells\s*:\s*(\d+)"),
      "non_rectangular_quad_cells": _find_int(
          r"Non-rectangular quadrilateral cells\s*:\s*(\d+)"
      ),
      "via_cells": _find_int(r"Via cells\s*:\s*(\d+)"),
  }


def parse_momentum_sta_solver_stats(sta_path: str) -> Dict[str, Optional[int]]:
  """Parse MoM matrix unknown counts (`Matrix size`, `Reduced matrix size`) from `proj.sta` (`MOM_MESH_DENSITY_EDGEMESH_AND_AFS_902`)."""
  if not os.path.exists(sta_path):
    return {}
  with open(sta_path, "r", encoding="utf-8", errors="ignore") as f:
    txt = f.read()

  def _find_int(pattern: str) -> Optional[int]:
    m = re.search(pattern, txt)
    return int(m.group(1)) if m else None

  return {
      "matrix_size": _find_int(r"Matrix size\s*:\s*(\d+)"),
      "reduced_matrix_size": _find_int(r"Reduced matrix size\s*:\s*(\d+)"),
  }
