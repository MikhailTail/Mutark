#!/usr/bin/env python3
# Verified: solver-agnostic; Clarity 3D Workbench 2024.1 Touchstone 2.0 (RI, R 50,
# [Two-Port Data Order] 12_21) on the coax impedance benchmark (2026-10-18); a synthetic
# ideal line round-trips Z0 to 1e-9. The N-port `--audit` mode is covered by
# scripts/touchstone_z0_abcd_test.py (v1 wrapped rows, v2 Full/Lower/Upper).
"""Extract Z0 of a uniform 2-port line, or audit any N-port Touchstone file.

Usage:
  touchstone_z0_abcd.py <file.s2p> [--freqs 1e9,10e9] [--json out.json]
  touchstone_z0_abcd.py <file.sNp> --audit [--json out.json]

Default mode reads a 2-port Touchstone v1 or v2 file (any of MA/DB/RI, any
frequency unit, any reference resistance R), converts S -> ABCD with the file's
own reference impedance, and returns Z0 = sqrt(B/C) (principal root, Re > 0) at
the requested frequencies (exact sweep points; no interpolation). Also reports
sin(beta*l)-style conditioning (|C*Z0| = |sinh(gamma*l)|), passivity (max
singular value), and reciprocity (|S12 - S21|).

`--audit` accepts any port count N (for example the input and exported `.sNp`
of a CST IdEM macromodel flow). The port count comes from `[Number of Ports]`
(Touchstone v2) or the `.sNp` extension (v1). It reports the worst-case max
singular value of S over frequency (passive when <= 1 + --passivity_tol), the
worst |Sij - Sji| (reciprocity), and the frequency of each worst case. Z0
extraction is 2-port only.

Solver-agnostic: works for Clarity 3D, HFSS, PowerSI, ADS, or CST IdEM exports.
Stdlib only; numpy is used for the singular values when it is importable.
"""

import argparse
import cmath
import json
import math
import re
import sys

UNIT = {"hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9}


def _port_count_from_name(path):
  m = re.search(r"\.s(\d+)p$", path, re.IGNORECASE)
  return int(m.group(1)) if m else 0


def read_touchstone(path):
  """Reads an N-port Touchstone v1/v2 file.

  Args:
    path: `.sNp` file path.

  Returns:
    Dict with `n_ports`, `freqs_hz`, `matrices` (one N x N list of complex per
    frequency, `matrices[k][i][j]` = S(i+1)(j+1)), `ref_impedance_ohm`,
    `format` (`ma` / `db` / `ri`), and `parameter` (`s`, `y`, `z`, ...).

  Raises:
    ValueError: The port count is unknown or the data count does not match it.
  """
  unit, fmt, zr, param = 1e9, "ma", 50.0, "s"
  n_ports = 0
  order_12_21 = False  # Touchstone 2.0 "[Two-Port Data Order] 12_21"
  matrix_format = "full"
  nums = []
  with open(path, encoding="utf-8", errors="replace") as fh:
    for line in fh:
      line = line.split("!", 1)[0].strip()
      if not line:
        continue
      if line.startswith("["):
        key, _, value = line.partition("]")
        key = key[1:].strip().lower()
        value = value.strip().lower()
        if key == "number of ports":
          n_ports = int(value.split()[0])
        elif key == "two-port data order":
          order_12_21 = value == "12_21"
        elif key == "matrix format":
          matrix_format = value.split()[0] if value else "full"
        elif key == "end":
          break
        continue
      if line.startswith("#"):
        tok = line[1:].lower().split()
        for i, t in enumerate(tok):
          if t in UNIT:
            unit = UNIT[t]
          elif t in ("ma", "db", "ri"):
            fmt = t
          elif t in ("s", "y", "z", "h", "g"):
            param = t
          elif t == "r":
            zr = float(tok[i + 1])
        continue
      nums.extend(float(x) for x in line.split())

  n = n_ports or _port_count_from_name(path)
  if n < 1:
    raise ValueError(
        f"{path}: cannot infer the port count (use a .sNp extension or a"
        " Touchstone 2.0 [Number of Ports] line)"
    )
  if matrix_format == "full":
    cells = [(i, j) for i in range(n) for j in range(n)]
    if n == 2 and not order_12_21:
      # Touchstone v1 (and v2 21_12) 2-port order is S11 S21 S12 S22.
      cells = [(0, 0), (1, 0), (0, 1), (1, 1)]
  elif matrix_format == "lower":
    cells = [(i, j) for i in range(n) for j in range(i + 1)]
  elif matrix_format == "upper":
    cells = [(i, j) for i in range(n) for j in range(i, n)]
  else:
    raise ValueError(f"{path}: unsupported [Matrix Format] {matrix_format!r}")

  rec = 1 + 2 * len(cells)
  if not nums or len(nums) % rec:
    raise ValueError(
        f"{path}: data count {len(nums)} is not a multiple of {rec} (expected"
        f" a {n}-port {matrix_format} matrix per frequency)"
    )
  freqs, mats = [], []
  for k in range(0, len(nums), rec):
    r = nums[k : k + rec]
    m = [[0j] * n for _ in range(n)]
    for c, (i, j) in enumerate(cells):
      a, b = r[1 + 2 * c], r[2 + 2 * c]
      if fmt == "ri":
        v = complex(a, b)
      elif fmt == "ma":
        v = cmath.rect(a, math.radians(b))
      else:
        v = cmath.rect(10 ** (a / 20), math.radians(b))
      m[i][j] = v
      if matrix_format != "full":
        m[j][i] = v
    freqs.append(r[0] * unit)
    mats.append(m)
  return {
      "n_ports": n,
      "freqs_hz": freqs,
      "matrices": mats,
      "ref_impedance_ohm": zr,
      "format": fmt,
      "parameter": param,
  }


def read_s2p(path):
  """Reads a 2-port file as (f, S11, S21, S12, S22) tuples."""
  ts = read_touchstone(path)
  if ts["n_ports"] != 2:
    raise ValueError(
        f"{path}: {ts['n_ports']}-port file; Z0 extraction needs a 2-port file"
        " (use --audit for N-port passivity and reciprocity)"
    )
  out = [
      (f, m[0][0], m[1][0], m[0][1], m[1][1])
      for f, m in zip(ts["freqs_hz"], ts["matrices"])
  ]
  unit = 1.0  # read_touchstone already scales frequencies to Hz.
  return out, ts["ref_impedance_ohm"], ts["format"], unit


def z0_from_s(s11, s21, s12, s22, zr):
  den = 2 * s21
  a = ((1 + s11) * (1 - s22) + s12 * s21) / den
  b = zr * ((1 + s11) * (1 + s22) - s12 * s21) / den
  c = ((1 - s11) * (1 - s22) - s12 * s21) / (den * zr)
  z0 = cmath.sqrt(b / c)
  if z0.real < 0:
    z0 = -z0
  return z0, a, b, c


def max_sv(s11, s21, s12, s22):
  # singular values of a 2x2 complex matrix
  n = abs(s11) ** 2 + abs(s21) ** 2 + abs(s12) ** 2 + abs(s22) ** 2
  det = abs(s11 * s22 - s12 * s21) ** 2
  return math.sqrt((n + math.sqrt(max(n * n - 4 * det, 0.0))) / 2)


def max_sv_power(m, iters=2000, tol=1e-14):
  """Largest singular value of a square complex matrix (pure Python).

  Power iteration on the Hermitian PSD matrix A = M^H M.

  Args:
    m: N x N list of complex.
    iters: Iteration cap.
    tol: Relative convergence tolerance on the eigenvalue estimate.

  Returns:
    sigma_max(m).
  """
  n = len(m)
  a = [
      [sum(m[k][i].conjugate() * m[k][j] for k in range(n)) for j in range(n)]
      for i in range(n)
  ]
  # A fixed, non-symmetric start vector keeps the result deterministic.
  v = [complex(1.0 + 0.37 * i, 0.11 * i) for i in range(n)]
  norm0 = math.sqrt(sum(abs(x) ** 2 for x in v))
  v = [x / norm0 for x in v]
  lam = 0.0
  for _ in range(iters):
    w = [sum(a[i][j] * v[j] for j in range(n)) for i in range(n)]
    norm = math.sqrt(sum(abs(x) ** 2 for x in w))
    if norm == 0.0:
      return 0.0
    v = [x / norm for x in w]
    if abs(norm - lam) <= tol * norm:
      lam = norm
      break
    lam = norm
  return math.sqrt(lam)


def matrix_max_sv(m):
  """sigma_max of an N x N complex matrix (closed form for N <= 2)."""
  n = len(m)
  if n == 1:
    return abs(m[0][0])
  if n == 2:
    return max_sv(m[0][0], m[1][0], m[0][1], m[1][1])
  try:
    import numpy as np  # pylint: disable=g-import-not-at-top

    return float(np.linalg.norm(np.array(m, dtype=complex), 2))
  except ImportError:
    return max_sv_power(m)


def audit_touchstone(path, passivity_tol=1e-6):
  """Port count, passivity, and reciprocity summary of an N-port file."""
  ts = read_touchstone(path)
  n = ts["n_ports"]
  worst_sv, worst_sv_f = -1.0, 0.0
  worst_rec, worst_rec_f, worst_rec_ij = 0.0, ts["freqs_hz"][0], (1, 1)
  for f, m in zip(ts["freqs_hz"], ts["matrices"]):
    sv = matrix_max_sv(m)
    if sv > worst_sv:
      worst_sv, worst_sv_f = sv, f
    for i in range(n):
      for j in range(i + 1, n):
        d = abs(m[i][j] - m[j][i])
        if d > worst_rec:
          worst_rec, worst_rec_f, worst_rec_ij = d, f, (i + 1, j + 1)
  res = {
      "file": path,
      "mode": "audit",
      "n_ports": n,
      "parameter": ts["parameter"],
      "ref_impedance_ohm": ts["ref_impedance_ohm"],
      "format": ts["format"],
      "n_points": len(ts["freqs_hz"]),
      "f_start_hz": ts["freqs_hz"][0],
      "f_stop_hz": ts["freqs_hz"][-1],
      "max_singular_value": worst_sv,
      "max_singular_value_f_hz": worst_sv_f,
      "passive": worst_sv <= 1.0 + passivity_tol,
      "max_abs_Sij_minus_Sji": worst_rec,
      "max_abs_Sij_minus_Sji_f_hz": worst_rec_f,
      "max_abs_Sij_minus_Sji_ports": list(worst_rec_ij),
  }
  if ts["parameter"] != "s":
    res["warning"] = (
        f"parameter type {ts['parameter'].upper()} is not S; passivity is"
        " only meaningful for S-parameters"
    )
  return res


def z0_report(path, freqs, rel_tol):
  data, zr, fmt, _ = read_s2p(path)
  res = {
      "file": path,
      "ref_impedance_ohm": zr,
      "format": fmt,
      "n_points": len(data),
      "f_start_hz": data[0][0],
      "f_stop_hz": data[-1][0],
      "points": {},
  }
  worst_sv = max(max_sv(*d[1:]) for d in data)
  worst_rec = max(abs(d[2] - d[3]) for d in data)
  res["max_singular_value"] = worst_sv
  res["max_abs_S12_minus_S21"] = worst_rec
  for fs in freqs.split(","):
    f = float(fs)
    hit = [d for d in data if abs(d[0] - f) <= rel_tol * f]
    if not hit:
      near = min(data, key=lambda d: abs(d[0] - f))
      res["points"][fs] = {
          "error": f"no exact sweep point at {f} Hz (nearest {near[0]} Hz)"
      }
      continue
    fq, s11, s21, s12, s22 = hit[0]
    z0, _, _, c = z0_from_s(s11, s21, s12, s22, zr)
    res["points"][fs] = {
        "f_hz": fq,
        "Z0_re_ohm": z0.real,
        "Z0_im_ohm": z0.imag,
        "abs_sinh_gamma_l": abs(c * z0),
        "S11_dB": 20 * math.log10(max(abs(s11), 1e-300)),
        "S21_dB": 20 * math.log10(max(abs(s21), 1e-300)),
    }
  return res


def main(argv=None):
  ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
  ap.add_argument(
      "snp", help="Touchstone file (.s2p for Z0; any .sNp with --audit)"
  )
  ap.add_argument("--freqs", default="1e9,10e9")
  ap.add_argument("--json")
  ap.add_argument("--rel_tol", type=float, default=1e-6)
  ap.add_argument(
      "--audit",
      action="store_true",
      help="N-port passivity and reciprocity audit instead of 2-port Z0.",
  )
  ap.add_argument("--passivity_tol", type=float, default=1e-6)
  args = ap.parse_args(argv)
  try:
    if args.audit:
      res = audit_touchstone(args.snp, args.passivity_tol)
    else:
      res = z0_report(args.snp, args.freqs, args.rel_tol)
  except ValueError as e:
    print(f"error: {e}", file=sys.stderr)
    return 2
  txt = json.dumps(res, indent=2)
  print(txt)
  if args.json:
    with open(args.json, "w", encoding="utf-8") as fh:
      fh.write(txt + "\n")
  return 0


if __name__ == "__main__":
  sys.exit(main())
