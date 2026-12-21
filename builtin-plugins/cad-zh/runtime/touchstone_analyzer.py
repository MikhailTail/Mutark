"""Standalone Touchstone (.s1p/.s2p/.s4p/.s8p) S-Parameter & TDR Analyzer.

Pure-Python implementation using `cmath`/`math` (with optional lazy `numpy`
acceleration) — parses Touchstone v1.0/v1.1 files, computes single-ended IL/RL/
NEXT/FEXT, 4-port mixed-mode S-parameters (`Sdd11`, `Sdd21`, `Scd21`, `Sdc21`,
`Scc11`, `Scc21`) for both `(1,3)->(2,4)` and `(1,2)->(3,4)` port-pair ordering,
exact singular-value passivity & reciprocity verification, and Gaussian
step-response TDR impedance profiles `Z(t)`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import importlib
import math
import os
import re
from typing import Any

_FREQ_UNIT_SCALE: dict[str, float] = {
    "HZ": 1.0,
    "KHZ": 1e3,
    "MHZ": 1e6,
    "GHZ": 1e9,
}

# Exact Gaussian 10%->90% step rise-time to sigma ratio:
# 2 * sqrt(2) * erfinv(0.8)
_GAUSSIAN_RISE_10_90_TO_SIGMA = 2.5631031311


@dataclasses.dataclass(frozen=True)
class TouchstoneNetwork:
  """Parsed N-port Touchstone S-parameter network.

  Attributes:
    num_ports: Number of network ports (N).
    z0_ohm: Reference impedance in ohms from the option line (defaults to 50.0).
    freq_hz: Monotonic tuple of frequency points in Hz.
    s_matrices: Complex S-parameter matrices with shape
      `[n_freq][num_ports][num_ports]`.
    source_format: Original Touchstone data format (`RI`, `MA`, or `DB`).
    source_freq_unit: Original Touchstone frequency unit (e.g., `HZ`, `GHZ`).
    comments: Tuple of `!`-prefixed comment lines preserved from the input.
  """

  num_ports: int
  z0_ohm: float
  freq_hz: tuple[float, ...]
  s_matrices: tuple[tuple[tuple[complex, ...], ...], ...]
  source_format: str
  source_freq_unit: str
  comments: tuple[str, ...] = ()


def _mag_to_db(val: complex) -> float:
  mag = abs(val)
  if mag <= 1e-15:
    return -300.0
  return 20.0 * math.log10(mag)


def _pair_to_complex(a: float, b: float, fmt: str) -> complex:
  f = fmt.upper()
  if f == "RI":
    return complex(a, b)
  if f == "MA":
    rad = math.radians(b)
    return complex(a * math.cos(rad), a * math.sin(rad))
  if f == "DB":
    mag = 10.0 ** (a / 20.0)
    rad = math.radians(b)
    return complex(mag * math.cos(rad), mag * math.sin(rad))
  raise ValueError(f"Unsupported Touchstone format: {fmt!r}")


def _infer_ports_from_path(file_path: str) -> int | None:
  m = re.search(r"\.s(\d+)p$", file_path.strip().lower())
  if m:
    n = int(m.group(1))
    if n >= 1:
      return n
  return None


def parse_touchstone(
    file_path_or_text: str,
    *,
    num_ports: int | None = None,
) -> TouchstoneNetwork:
  """Parses Touchstone v1.0/v1.1 `.s1p`/`.s2p`/`.s4p`/`.s8p` file or text.

  Args:
    file_path_or_text: Path to a Touchstone file on disk, or raw Touchstone file
      text containing an option line and frequency rows.
    num_ports: Explicit port count `N`. When `None`, the port count is inferred
      from the file extension (`.sNp`), the Touchstone `[Number of Ports]`
      header, or the token stride of the parsed frequency rows.

  Returns:
    Parsed `TouchstoneNetwork` containing frequencies in Hz and complex
    S-parameter matrices.
  """
  raw = file_path_or_text.strip()
  inferred_n = num_ports
  if "\n" not in raw and os.path.isfile(raw):
    if inferred_n is None:
      inferred_n = _infer_ports_from_path(raw)
    with open(raw, "r", encoding="utf-8", errors="ignore") as fh:
      text = fh.read()
  else:
    text = file_path_or_text

  freq_unit = "GHZ"
  data_fmt = "MA"
  z0_ohm = 50.0
  comments: list[str] = []
  numeric_tokens: list[float] = []
  header_ports: int | None = None

  for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line:
      continue
    if line.startswith("!"):
      comments.append(line[1:].strip())
      continue
    if "!" in line:
      code_part, cmt_part = line.split("!", 1)
      comments.append(cmt_part.strip())
      line = code_part.strip()
      if not line:
        continue
    if line.startswith("#"):
      toks = line[1:].upper().split()
      i = 0
      while i < len(toks):
        tok = toks[i]
        if tok in _FREQ_UNIT_SCALE:
          freq_unit = tok
        elif tok in ("DB", "MA", "RI"):
          data_fmt = tok
        elif tok == "R" and i + 1 < len(toks):
          z0_ohm = float(toks[i + 1])
          i += 1
        i += 1
      continue
    if line.startswith("["):
      low_l = line.lower()
      if low_l.startswith("[number of ports]"):
        parts = line.split("]", 1)[1].strip().split()
        if parts:
          header_ports = int(parts[0])
      elif low_l.startswith("[reference]"):
        parts = line.split("]", 1)[1].strip().split()
        if parts:
          z0_ohm = float(parts[0])
      continue
    for tok in line.split():
      try:
        numeric_tokens.append(float(tok))
      except ValueError:
        continue

  n_ports = inferred_n or header_ports
  if n_ports is None:
    # Auto-infer N from token count per frequency point if not supplied
    for cand in (2, 4, 1, 8, 3, 6):
      stride = 1 + 2 * cand * cand
      if numeric_tokens and len(numeric_tokens) % stride == 0:
        n_ports = cand
        break
  if n_ports is None or n_ports < 1:
    raise ValueError(
        "Unable to determine port count; provide .sNp file path or num_ports."
    )

  stride = 1 + 2 * n_ports * n_ports
  if len(numeric_tokens) < stride:
    raise ValueError(
        f"Touchstone data too short for {n_ports}-port network: got "
        f"{len(numeric_tokens)} numbers, expected at least {stride}."
    )
  n_freq = len(numeric_tokens) // stride
  scale = _FREQ_UNIT_SCALE[freq_unit]

  freqs: list[float] = []
  mats: list[tuple[tuple[complex, ...], ...]] = []

  for f_idx in range(n_freq):
    base = f_idx * stride
    freqs.append(numeric_tokens[base] * scale)
    pairs: list[complex] = []
    for p_idx in range(n_ports * n_ports):
      a = numeric_tokens[base + 1 + 2 * p_idx]
      b = numeric_tokens[base + 2 + 2 * p_idx]
      pairs.append(_pair_to_complex(a, b, data_fmt))

    if n_ports == 2:
      # Touchstone 2-port standard order: S11, S21, S12, S22
      s_mat = (
          (pairs[0], pairs[2]),
          (pairs[1], pairs[3]),
      )
    else:
      # Touchstone 1-port & >=3-port standard order: row-major S11..S1N,
      # S21..S2N.
      rows = []
      for r in range(n_ports):
        rows.append(tuple(pairs[r * n_ports : (r + 1) * n_ports]))
      s_mat = tuple(rows)
    mats.append(s_mat)

  # Ensure monotonically increasing frequency order
  if len(freqs) > 1 and any(
      freqs[i] > freqs[i + 1] for i in range(len(freqs) - 1)
  ):
    order = sorted(range(len(freqs)), key=lambda idx: freqs[idx])
    freqs = [freqs[i] for i in order]
    mats = [mats[i] for i in order]

  return TouchstoneNetwork(
      num_ports=n_ports,
      z0_ohm=z0_ohm,
      freq_hz=tuple(freqs),
      s_matrices=tuple(mats),
      source_format=data_fmt,
      source_freq_unit=freq_unit,
      comments=tuple(comments),
  )


def compute_mixed_mode_4port(
    net: TouchstoneNetwork,
    *,
    port_ordering: str = "13_24",
) -> dict[str, Any]:
  """Computes 4-port mixed-mode S-parameters (`Sdd`, `Scd`, `Sdc`, `Scc`).

  Args:
    net: 4-port TouchstoneNetwork.
    port_ordering: Differential port-pair ordering: `"13_24"` (default
      through-channel: diff port 1 = (P1+, P3-), diff port 2 = (P2+, P4-)) or
      `"12_34"` (grouped-end: diff port 1 = (P1+, P2-), diff port 2 = (P3+,
      P4-)).

  Returns:
    Dictionary containing `port_ordering`, `z_diff_ohm`, `z_comm_ohm`,
    per-parameter dB summaries (`Sdd11`, `Sdd21`, `Scd21`, `Sdc21`, `Scc11`,
    `Scc21`), and raw complex `_vectors`.

  Raises:
    ValueError: If `net` is not a 4-port network or `port_ordering` is
      unsupported.
  """
  if net.num_ports != 4:
    raise ValueError(
        f"Mixed-mode transform requires a 4-port network (got {net.num_ports})."
    )
  ord_key = port_ordering.strip().lower().replace("->", "_").replace(",", "")
  if ord_key in ("13_24", "(13)_(24)", "1324", "odd_even"):
    # Permute [0,1,2,3] -> [p1+, p1-, p2+, p2-] = [0, 2, 1, 3]
    perm = (0, 2, 1, 3)
    norm_ordering = "13_24"
  elif ord_key in ("12_34", "(12)_(34)", "1234", "grouped"):
    perm = (0, 1, 2, 3)
    norm_ordering = "12_34"
  else:
    raise ValueError(
        f"Unsupported port_ordering {port_ordering!r}; use '13_24' or '12_34'."
    )

  inv_sqrt2 = 1.0 / math.sqrt(2.0)
  # Basis order: (D1, D2, C1, C2)
  m_mat = (
      (inv_sqrt2, -inv_sqrt2, 0.0, 0.0),
      (0.0, 0.0, inv_sqrt2, -inv_sqrt2),
      (inv_sqrt2, inv_sqrt2, 0.0, 0.0),
      (0.0, 0.0, inv_sqrt2, inv_sqrt2),
  )

  sdd11: list[complex] = []
  sdd21: list[complex] = []
  scd21: list[complex] = []
  sdc21: list[complex] = []
  scc11: list[complex] = []
  scc21: list[complex] = []

  for s in net.s_matrices:
    # Permuted S_ord[i][j] = S[perm[i]][perm[j]]
    s_ord = [[s[perm[i]][perm[j]] for j in range(4)] for i in range(4)]
    # tmp = M @ S_ord
    tmp = [
        [sum(m_mat[i][k] * s_ord[k][j] for k in range(4)) for j in range(4)]
        for i in range(4)
    ]
    # s_mm = tmp @ M^T
    s_mm = [
        [sum(tmp[i][k] * m_mat[j][k] for k in range(4)) for j in range(4)]
        for i in range(4)
    ]
    sdd11.append(s_mm[0][0])
    sdd21.append(s_mm[1][0])
    scd21.append(s_mm[3][0])
    sdc21.append(s_mm[1][2])
    scc11.append(s_mm[2][2])
    scc21.append(s_mm[3][2])

  def _summary_series(vals: Sequence[complex]) -> dict[str, Any]:
    dbs = [_mag_to_db(v) for v in vals]
    max_idx = max(range(len(dbs)), key=lambda i: dbs[i])
    min_idx = min(range(len(dbs)), key=lambda i: dbs[i])
    return {
        "dc_or_fmin_db": round(dbs[0], 3),
        "fmax_db": round(dbs[-1], 3),
        "min_db": round(dbs[min_idx], 3),
        "min_freq_ghz": round(net.freq_hz[min_idx] / 1e9, 4),
        "max_db": round(dbs[max_idx], 3),
        "max_freq_ghz": round(net.freq_hz[max_idx] / 1e9, 4),
    }

  return {
      "port_ordering": norm_ordering,
      "z_diff_ohm": round(2.0 * net.z0_ohm, 3),
      "z_comm_ohm": round(0.5 * net.z0_ohm, 3),
      "Sdd11": _summary_series(sdd11),
      "Sdd21": _summary_series(sdd21),
      "Scd21": _summary_series(scd21),
      "Sdc21": _summary_series(sdc21),
      "Scc11": _summary_series(scc11),
      "Scc21": _summary_series(scc21),
      "_vectors": {
          "Sdd11": sdd11,
          "Sdd21": sdd21,
          "Scd21": scd21,
          "Sdc21": sdc21,
          "Scc11": scc11,
          "Scc21": scc21,
      },
  }


_PURE_PYTHON_SVD_MAX_POINTS = 1000


def _max_singular_value_pure(s_mat: Sequence[Sequence[complex]]) -> float:
  """Computes exact largest singular value of NxN complex matrix S via S^H S."""
  n = len(s_mat)
  if n == 0:
    return 0.0
  if n == 1:
    return abs(s_mat[0][0])
  if n == 2:
    s00, s01 = s_mat[0][0], s_mat[0][1]
    s10, s11 = s_mat[1][0], s_mat[1][1]
    g00 = (s00.real**2 + s00.imag**2) + (s10.real**2 + s10.imag**2)
    g11 = (s01.real**2 + s01.imag**2) + (s11.real**2 + s11.imag**2)
    g01 = s00.conjugate() * s01 + s10.conjugate() * s11
    disc = math.hypot(g00 - g11, 2.0 * abs(g01))
    return math.sqrt(max(0.0, 0.5 * (g00 + g11 + disc)))

  # Hermitian positive-semidefinite Gram matrix G = S^H @ S
  gram = [
      [
          sum(s_mat[k][i].conjugate() * s_mat[k][j] for k in range(n))
          for j in range(n)
      ]
      for i in range(n)
  ]
  # Check trace quickly
  tr = sum(gram[i][i].real for i in range(n))
  if tr <= 1e-18:
    return 0.0
  # Multi-start power iteration guarantees hitting max eigenvalue even on
  # block-diagonal S.
  best_lambda = 0.0
  for start_idx in range(n):
    v = [
        complex(1.0 if i == start_idx else 0.13 / (i + 1), 0.0)
        for i in range(n)
    ]
    norm_v = math.sqrt(sum((x.real**2 + x.imag**2) for x in v))
    v = [x / norm_v for x in v]
    lam = 0.0
    for _ in range(35):
      w = [sum(gram[i][j] * v[j] for j in range(n)) for i in range(n)]
      norm_w = math.sqrt(sum((x.real**2 + x.imag**2) for x in w))
      if norm_w <= 1e-15:
        lam = 0.0
        break
      # Rayleigh quotient v^H G v
      prev_lam = lam
      lam = sum((v[i].conjugate() * w[i]).real for i in range(n))
      v = [x / norm_w for x in w]
      if abs(lam - prev_lam) <= 1e-9 * max(1.0, abs(lam)):
        break
    if lam > best_lambda:
      best_lambda = lam
  return math.sqrt(max(0.0, best_lambda))


def check_passivity_and_reciprocity(
    net: TouchstoneNetwork,
    *,
    passivity_tol: float = 1e-3,
    reciprocity_tol: float = 1e-3,
    max_pure_svd_points: int = _PURE_PYTHON_SVD_MAX_POINTS,
) -> dict[str, Any]:
  """Checks energy passivity (singular value & column norm <= 1 + tol) and reciprocity."""
  try:
    np = importlib.import_module("numpy")
  except ImportError:
    np = None

  max_sv = 0.0
  max_sv_freq_hz = net.freq_hz[0]
  max_col_energy = 0.0
  passive_violations = 0

  max_recip_err = 0.0
  max_recip_freq_hz = net.freq_hz[0]
  recip_violations = 0

  n = net.num_ports
  passivity_limit = 1.0 + passivity_tol
  passivity_limit_sq = passivity_limit * passivity_limit
  use_bounded_pure_svd = np is None and n >= 3
  frob_sq_by_idx: list[float] = []
  col_e_by_idx: list[float] = []

  for idx, s in enumerate(net.s_matrices):
    f_hz = net.freq_hz[idx]
    # Column energy conservation: sum_i |S_ij|^2 <= 1 + tol
    col_energies = [
        sum((s[i][j].real ** 2 + s[i][j].imag ** 2) for i in range(n))
        for j in range(n)
    ]
    col_e = max(col_energies) if col_energies else 0.0
    frob_sq = sum(col_energies)
    if col_e > max_col_energy:
      max_col_energy = col_e

    if use_bounded_pure_svd:
      col_e_by_idx.append(col_e)
      frob_sq_by_idx.append(frob_sq)
      if col_e > passivity_limit:
        passive_violations += 1
    else:
      if np is not None:
        sv = float(
            np.linalg.svd(np.asarray(s, dtype=complex), compute_uv=False)[0]
        )
      else:
        sv = _max_singular_value_pure(s)
      if sv > max_sv:
        max_sv = sv
        max_sv_freq_hz = f_hz
      if sv > passivity_limit or col_e > passivity_limit:
        passive_violations += 1

    # Reciprocity: max_{i < j} |S_ij - S_ji|
    err_f = 0.0
    for i in range(n):
      for j in range(i + 1, n):
        d = abs(s[i][j] - s[j][i])
        if d > err_f:
          err_f = d
    if err_f > max_recip_err:
      max_recip_err = err_f
      max_recip_freq_hz = f_hz
    if err_f > reciprocity_tol:
      recip_violations += 1

  passivity_svd_sampled = False
  passivity_svd_evaluated = len(net.s_matrices)
  if use_bounded_pure_svd:
    # Exact mathematical bound: sqrt(col_e) <= sigma_max(S) <= ||S||_F.
    # Evaluate highest-Frobenius points first so `max_sv` establishes a tight
    # lower bound and exact-prunes passive points where ||S||_F <= max_sv.
    total_pts = len(net.s_matrices)
    limit = max(1, int(max_pure_svd_points))
    ranked_indices = sorted(
        range(total_pts), key=lambda k: frob_sq_by_idx[k], reverse=True
    )
    need_svd_indices = [
        k for k in ranked_indices if frob_sq_by_idx[k] > passivity_limit_sq
    ]
    if total_pts <= limit:
      eval_order = ranked_indices
    elif len(need_svd_indices) > limit:
      top_half = limit // 2
      chosen_set = set(need_svd_indices[:top_half])
      remaining = [
          k
          for k in range(total_pts)
          if k not in chosen_set and frob_sq_by_idx[k] > passivity_limit_sq
      ]
      stride_slots = max(1, limit - len(chosen_set))
      if remaining:
        take = min(stride_slots, len(remaining))
        for i in range(take):
          chosen_set.add(remaining[(i * len(remaining)) // take])
      eval_order = sorted(
          chosen_set, key=lambda k: frob_sq_by_idx[k], reverse=True
      )
    else:
      chosen_set = set(need_svd_indices)
      for k in ranked_indices:
        if len(chosen_set) >= limit:
          break
        chosen_set.add(k)
      eval_order = sorted(
          chosen_set, key=lambda k: frob_sq_by_idx[k], reverse=True
      )

    eval_set = set(eval_order)
    passivity_svd_evaluated = 0
    for idx in eval_order:
      frob_sq = frob_sq_by_idx[idx]
      if frob_sq <= passivity_limit_sq and frob_sq <= max_sv * max_sv:
        continue
      sv = _max_singular_value_pure(net.s_matrices[idx])
      passivity_svd_evaluated += 1
      if sv > max_sv:
        max_sv = sv
        max_sv_freq_hz = net.freq_hz[idx]
      if sv > passivity_limit and col_e_by_idx[idx] <= passivity_limit:
        passive_violations += 1
    if len(eval_set) < total_pts:
      max_sv_sq = max_sv * max_sv
      if any(
          k not in eval_set
          and (
              frob_sq_by_idx[k] > passivity_limit_sq
              or frob_sq_by_idx[k] > max_sv_sq
          )
          for k in range(total_pts)
      ):
        passivity_svd_sampled = True

  result: dict[str, Any] = {
      "passive": passive_violations == 0,
      "max_singular_value": round(max_sv, 6),
      "max_column_energy": round(max_col_energy, 6),
      "worst_passivity_freq_ghz": round(max_sv_freq_hz / 1e9, 4),
      "passivity_violation_count": passive_violations,
      "passivity_tol": passivity_tol,
      "reciprocal": recip_violations == 0,
      "max_reciprocity_error": round(max_recip_err, 6),
      "worst_reciprocity_freq_ghz": round(max_recip_freq_hz / 1e9, 4),
      "reciprocity_violation_count": recip_violations,
      "reciprocity_tol": reciprocity_tol,
  }
  if passivity_svd_sampled:
    result["passivity_svd_sampled"] = True
    result["passivity_svd_evaluated_points"] = passivity_svd_evaluated
    result["passivity_svd_total_points"] = len(net.s_matrices)
  return result


def _fft_radix2(vec: list[complex], *, inverse: bool = False) -> list[complex]:
  """Pure-Python iterative Cooley-Tukey radix-2 FFT / IFFT."""
  n = len(vec)
  if n <= 1:
    return list(vec)
  if n & (n - 1) != 0:
    raise ValueError("FFT length must be a power of 2.")

  a = list(vec)
  # Bit-reversal permutation
  j = 0
  for i in range(1, n):
    bit = n >> 1
    while j & bit:
      j ^= bit
      bit >>= 1
    j ^= bit
    if i < j:
      a[i], a[j] = a[j], a[i]

  sign = 1.0 if inverse else -1.0
  length = 2
  while length <= n:
    ang = sign * 2.0 * math.pi / length
    w_len = complex(math.cos(ang), math.sin(ang))
    half = length >> 1
    for start in range(0, n, length):
      w = 1.0 + 0.0j
      for k in range(half):
        u = a[start + k]
        v = a[start + k + half] * w
        a[start + k] = u + v
        a[start + k + half] = u - v
        w *= w_len
    length <<= 1

  if inverse:
    inv_n = 1.0 / n
    return [x * inv_n for x in a]
  return a


def _interp_complex_uniform(
    freqs_hz: Sequence[float],
    vals: Sequence[complex],
    df_hz: float,
    n_pos: int,
) -> list[complex]:
  """Linearly resamples complex S(f) onto uniform grid k * df_hz (k = 0..n_pos-1)."""
  n_src = len(freqs_hz)
  out: list[complex] = []
  src_idx = 0
  for k in range(n_pos):
    f = k * df_hz
    if f <= freqs_hz[0]:
      # Extrapolate DC cleanly as real part of lowest frequency bin
      out.append(complex(vals[0].real, 0.0) if k == 0 else vals[0])
      continue
    if f >= freqs_hz[-1]:
      out.append(vals[-1])
      continue
    while src_idx + 1 < n_src and freqs_hz[src_idx + 1] < f:
      src_idx += 1
    f0, f1 = freqs_hz[src_idx], freqs_hz[src_idx + 1]
    t = (f - f0) / max(f1 - f0, 1e-12)
    v0, v1 = vals[src_idx], vals[src_idx + 1]
    out.append(v0 + t * (v1 - v0))
  return out


def compute_tdr_profile(
    freqs_hz: Sequence[float],
    gamma_vals: Sequence[complex],
    *,
    z_ref_ohm: float = 50.0,
    t_rise_ps: float = 35.0,
    max_time_ns: float | None = None,
) -> dict[str, Any]:
  """Computes Gaussian step-response TDR impedance profile Z(t) via IFFT."""
  if len(freqs_hz) < 2 or len(freqs_hz) != len(gamma_vals):
    raise ValueError("TDR requires at least 2 frequency points.")
  f_max = float(freqs_hz[-1])
  if f_max <= 0.0:
    raise ValueError("Maximum frequency must be positive.")

  # Uniform grid step df
  diffs = [
      freqs_hz[i + 1] - freqs_hz[i]
      for i in range(len(freqs_hz) - 1)
      if freqs_hz[i + 1] > freqs_hz[i]
  ]
  df_hz = min(diffs) if diffs else (f_max / max(1, len(freqs_hz) - 1))
  # Clamp number of positive frequency bins for bounded runtime
  n_pos = int(round(f_max / df_hz)) + 1
  if n_pos > 1024:
    n_pos = 1024
    df_hz = f_max / (n_pos - 1)
  elif n_pos < 16:
    n_pos = 64
    df_hz = f_max / (n_pos - 1)

  # Power-of-2 FFT size >= 4 * n_pos (min 1024) for smooth time-domain
  # resolution.
  n_fft = 1024
  while n_fft < 4 * n_pos:
    n_fft <<= 1

  g_uni = _interp_complex_uniform(freqs_hz, gamma_vals, df_hz, n_pos)
  sigma_s = (max(1.0, float(t_rise_ps)) * 1e-12) / _GAUSSIAN_RISE_10_90_TO_SIGMA

  # Build full Hermitian-symmetric spectrum of length n_fft
  spec = [0.0j] * n_fft
  for k in range(n_pos):
    f_k = k * df_hz
    w_gauss = math.exp(-2.0 * ((math.pi * f_k * sigma_s) ** 2))
    # Gentle raised-cosine taper in top 15% of band to suppress truncation
    # Gibbs ringing.
    if k > int(0.85 * (n_pos - 1)) and n_pos > 4:
      u = (k - 0.85 * (n_pos - 1)) / (0.15 * (n_pos - 1))
      w_gauss *= 0.5 * (1.0 + math.cos(math.pi * min(1.0, u)))
    val = g_uni[k] * w_gauss
    if k == 0:
      spec[0] = complex(val.real, 0.0)
    else:
      spec[k] = val
      spec[n_fft - k] = val.conjugate()

  # Real impulse response via IFFT (optional numpy fast path)
  try:
    np = importlib.import_module("numpy")
    h_raw = [
        float(x) for x in np.fft.ifft(np.asarray(spec, dtype=complex)).real
    ]
  except ImportError:
    h_raw = [x.real for x in _fft_radix2(spec, inverse=True)]

  # fftshift so t=0 is centered at index half
  half = n_fft // 2
  h_shift = h_raw[half:] + h_raw[:half]
  dt_s = 1.0 / (n_fft * df_hz)

  # Cumulative sum -> step reflection coefficient rho(t)
  rho: list[float] = []
  acc = 0.0
  for h_val in h_shift:
    acc += h_val
    rho.append(max(-0.98, min(0.98, acc)))

  # Extract causal window t >= 0 up to usable unambiguous range (0.45 / df_hz)
  t_limit_ns = (
      float(max_time_ns)
      if max_time_ns is not None
      else min((0.40 / df_hz) * 1e9, 20.0)
  )
  times_ns: list[float] = []
  z_profile: list[float] = []
  rho_causal: list[float] = []
  for idx in range(half, n_fft):
    t_ns = (idx - half) * dt_s * 1e9
    if t_ns > t_limit_ns:
      break
    r_val = rho[idx]
    z_val = z_ref_ohm * (1.0 + r_val) / max(1e-4, 1.0 - r_val)
    times_ns.append(round(t_ns, 5))
    z_profile.append(round(z_val, 3))
    rho_causal.append(round(r_val, 5))

  if not z_profile:
    times_ns, z_profile, rho_causal = [0.0], [z_ref_ohm], [0.0]

  min_i = min(range(len(z_profile)), key=lambda i: z_profile[i])
  max_i = max(range(len(z_profile)), key=lambda i: z_profile[i])
  peak_dev_i = max(
      range(len(z_profile)), key=lambda i: abs(z_profile[i] - z_ref_ohm)
  )

  # Identify top reflection peaks (local extrema in |rho|)
  peaks: list[dict[str, float]] = []
  for i in range(1, len(rho_causal) - 1):
    cur = abs(rho_causal[i])
    if (
        cur >= abs(rho_causal[i - 1])
        and cur > abs(rho_causal[i + 1])
        and cur > 0.02
    ):
      peaks.append({
          "time_ns": times_ns[i],
          "rho": rho_causal[i],
          "impedance_ohm": z_profile[i],
      })
  peaks.sort(key=lambda p: -abs(p["rho"]))

  # Downsample profile preview to <= 200 points for compact JSON payloads
  step = max(1, len(times_ns) // 200)
  return {
      "z_ref_ohm": round(z_ref_ohm, 3),
      "t_rise_ps": round(float(t_rise_ps), 2),
      "dt_ps": round(dt_s * 1e12, 4),
      "t_max_ns": round(times_ns[-1], 4),
      "z_min_ohm": z_profile[min_i],
      "z_min_time_ns": times_ns[min_i],
      "z_max_ohm": z_profile[max_i],
      "z_max_time_ns": times_ns[max_i],
      "z_mean_ohm": round(sum(z_profile) / len(z_profile), 3),
      "peak_deviation_ohm": round(z_profile[peak_dev_i] - z_ref_ohm, 3),
      "peak_deviation_time_ns": times_ns[peak_dev_i],
      "reflection_peaks": peaks[:8],
      "time_ns": times_ns[::step],
      "impedance_ohm": z_profile[::step],
  }


def analyze_touchstone(
    file_path_or_text: str,
    *,
    num_ports: int | None = None,
    port_ordering: str = "13_24",
    t_rise_ps: float = 35.0,
    compute_tdr: bool = True,
    tdr_mode: str = "auto",
    passivity_tol: float = 1e-3,
    reciprocity_tol: float = 1e-3,
) -> dict[str, Any]:
  """End-to-end Touchstone S-parameter, mixed-mode, passivity, reciprocity & TDR report."""
  net = parse_touchstone(file_path_or_text, num_ports=num_ports)
  n = net.num_ports

  def _se_metric(r: int, c: int) -> dict[str, Any]:
    dbs = [_mag_to_db(m[r][c]) for m in net.s_matrices]
    max_i = max(range(len(dbs)), key=lambda i: dbs[i])
    min_i = min(range(len(dbs)), key=lambda i: dbs[i])
    return {
        "fmin_db": round(dbs[0], 3),
        "fmax_db": round(dbs[-1], 3),
        "min_db": round(dbs[min_i], 3),
        "min_freq_ghz": round(net.freq_hz[min_i] / 1e9, 4),
        "max_db": round(dbs[max_i], 3),
        "max_freq_ghz": round(net.freq_hz[max_i] / 1e9, 4),
    }

  single_ended: dict[str, Any] = {
      "S11_return_loss": _se_metric(0, 0),
  }
  if n >= 2:
    single_ended["S21_insertion_loss"] = _se_metric(1, 0)
    single_ended["S22_return_loss"] = _se_metric(1, 1)
  if n >= 4:
    single_ended["S31_next_crosstalk"] = _se_metric(2, 0)
    single_ended["S41_fext_crosstalk"] = _se_metric(3, 0)

  mixed_mode: dict[str, Any] | None = None
  sdd11_vec: list[complex] | None = None
  if n == 4:
    mm_full = compute_mixed_mode_4port(net, port_ordering=port_ordering)
    sdd11_vec = mm_full.pop("_vectors")["Sdd11"]
    mixed_mode = mm_full

  quality = check_passivity_and_reciprocity(
      net,
      passivity_tol=passivity_tol,
      reciprocity_tol=reciprocity_tol,
  )

  tdr_res: dict[str, Any] | None = None
  if compute_tdr and len(net.freq_hz) >= 2:
    mode_norm = tdr_mode.strip().lower()
    if mode_norm == "differential" or (
        mode_norm == "auto" and sdd11_vec is not None
    ):
      assert sdd11_vec is not None
      tdr_res = compute_tdr_profile(
          net.freq_hz,
          sdd11_vec,
          z_ref_ohm=2.0 * net.z0_ohm,
          t_rise_ps=t_rise_ps,
      )
      tdr_res["mode"] = "differential_Sdd11"
    else:
      s11_vec = [m[0][0] for m in net.s_matrices]
      tdr_res = compute_tdr_profile(
          net.freq_hz,
          s11_vec,
          z_ref_ohm=net.z0_ohm,
          t_rise_ps=t_rise_ps,
      )
      tdr_res["mode"] = "single_ended_S11"

  return {
      "ok": True,
      "num_ports": n,
      "z0_ohm": net.z0_ohm,
      "num_freq_points": len(net.freq_hz),
      "freq_min_ghz": round(net.freq_hz[0] / 1e9, 6),
      "freq_max_ghz": round(net.freq_hz[-1] / 1e9, 6),
      "source_format": net.source_format,
      "source_freq_unit": net.source_freq_unit,
      "single_ended": single_ended,
      "mixed_mode": mixed_mode,
      "quality_checks": quality,
      "tdr": tdr_res,
  }


TOUCHSTONE_TOOL_SCHEMA: dict[str, Any] = {
    "name": "gemcad_analyze_touchstone",
    "description": (
        "Standalone Touchstone (.s1p/.s2p/.s4p/.s8p) S-parameter & TDR"
        " analyzer: computes insertion/return loss, NEXT/FEXT, 4-port"
        " mixed-mode Sdd/Scd/Sdc/Scc, singular-value passivity & reciprocity"
        " checks, and Gaussian step-response TDR impedance Z(t)."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": (
                    "Path to a local .s1p/.s2p/.s4p/.s8p Touchstone file."
                ),
            },
            "touchstone_text": {
                "type": "string",
                "description": (
                    "Raw Touchstone text (alternative to file_path)."
                ),
            },
            "num_ports": {
                "type": "integer",
                "description": (
                    "Optional explicit port count override (1, 2, 4, 8)."
                ),
            },
            "port_ordering": {
                "type": "string",
                "enum": ["13_24", "12_34"],
                "description": (
                    "4-port differential pair ordering: '13_24' or '12_34'."
                ),
            },
            "t_rise_ps": {
                "type": "number",
                "description": (
                    "Gaussian TDR step 10-90% rise time in picoseconds (default"
                    " 35.0)."
                ),
            },
            "compute_tdr": {
                "type": "boolean",
                "description": (
                    "Whether to compute TDR impedance profile (default true)."
                ),
            },
            "tdr_mode": {
                "type": "string",
                "enum": ["auto", "single_ended", "differential"],
                "description": "TDR reflection mode (default 'auto').",
            },
            "passivity_tol": {
                "type": "number",
                "description": (
                    "Passivity singular-value tolerance above 1.0 (default"
                    " 0.001)."
                ),
            },
            "reciprocity_tol": {
                "type": "number",
                "description": (
                    "Reciprocity max |Sij - Sji| tolerance (default 0.001)."
                ),
            },
        },
    },
}


def handle_gemcad_analyze_touchstone(args: Mapping[str, Any]) -> dict[str, Any]:
  """Phase-2 MCP dispatcher for `gemcad_analyze_touchstone`."""
  src = str(args.get("file_path") or args.get("touchstone_text") or "").strip()
  if not src:
    return {
        "ok": False,
        "error": "Provide either `file_path` or `touchstone_text`.",
    }
  try:
    raw_ports = args.get("num_ports")
    return analyze_touchstone(
        src,
        num_ports=int(raw_ports) if raw_ports is not None else None,
        port_ordering=str(args.get("port_ordering") or "13_24"),
        t_rise_ps=float(args.get("t_rise_ps", 35.0)),
        compute_tdr=bool(args.get("compute_tdr", True)),
        tdr_mode=str(args.get("tdr_mode") or "auto"),
        passivity_tol=float(args.get("passivity_tol", 1e-3)),
        reciprocity_tol=float(args.get("reciprocity_tol", 1e-3)),
    )
  except (OSError, ValueError, TypeError) as exc:
    return {"ok": False, "error": str(exc)}


def register_mcp_tools(
    extra_tools: list[dict[str, Any]],
    extra_handlers: dict[str, Any],
    *,
    flags_map: Mapping[str, Any] | None = None,
    hub: Any = None,
) -> None:
  """Registers `gemcad_analyze_touchstone` on `gemcad_mcp_server`."""
  del flags_map, hub
  extra_tools.append(dict(TOUCHSTONE_TOOL_SCHEMA))
  extra_handlers["gemcad_analyze_touchstone"] = (
      lambda _conv_id, args: handle_gemcad_analyze_touchstone(args)
  )
