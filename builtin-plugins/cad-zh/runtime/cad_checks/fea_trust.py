"""Solver-agnostic FEA trust audit for Pro CAE and open-source solvers.

Evaluates physics sanity and numerical trust checks symmetrically across both
commercial solvers (SOLIDWORKS COSMOSWorks, Ansys MAPDL, SIMULIA Abaqus,
Simcenter Nastran) and zero-license CalculiX (`ccx`):
  - Force and moment reaction equilibrium (`<= 0.1%` force, `<= 1.0%` moment).
  - Multi-mesh h-refinement convergence (`<= 2.0%` displacement drift,
    `<= 5.0%` stress drift above the 1 kPa noise floor) and BC-singularity
    detection (stress diverges while displacement converges).
  - Structural safety-factor margin (flags physical yielding `SF < 1.0` by
    default, enforces explicit project `sf_yield_min` when provided, and
    supports optional anisotropic FDM Z-layer delamination `>= 3.0`).

Missing telemetry is reported explicitly as `not_measured` rather than falsely
passing or fabricating numbers.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
import re
from typing import Any

from cad_checks import checker_contract

SCHEMA = "gemcad.fea.trust/v1"

FORCE_EQUILIBRIUM_TOL_PCT = 0.1
MOMENT_EQUILIBRIUM_TOL_PCT = 1.0
DISP_CONVERGENCE_TOL_PCT = 2.0
STRESS_CONVERGENCE_TOL_PCT = 5.0
STRESS_NOISE_FLOOR_MPA = 1e-3
SINGULARITY_STRESS_DRIFT_PCT = 20.0
DEFAULT_SF_YIELD_MIN = 2.0
DEFAULT_SF_DELAM_MIN = 3.0


_opt_float = checker_contract.opt_float


def _first_opt_float(
    mapping: Mapping[str, Any], keys: Sequence[str]
) -> float | None:
  for key in keys:
    if key in mapping:
      val = _opt_float(mapping.get(key))
      if val is not None:
        return val
  return None


def _vec3_or_scalar_mag(
    val: Any,
) -> tuple[tuple[float, float, float] | None, float | None]:
  """Extracts optional 3-vector and Euclidean magnitude from a vector or scalar."""
  if val is None or isinstance(val, bool):
    return None, None
  if isinstance(val, str):
    stripped = val.strip()
    if not stripped:
      return None, None
    if stripped.startswith("[") or stripped.startswith("("):
      try:
        parsed = json.loads(stripped.replace("(", "[").replace(")", "]"))
        if isinstance(parsed, list):
          return _vec3_or_scalar_mag(parsed)
      except ValueError:
        pass
    elif "," in stripped:
      parts = [part.strip() for part in stripped.split(",")]
      if len(parts) >= 3:
        return _vec3_or_scalar_mag(parts)
  if isinstance(val, (list, tuple)) and len(val) >= 3:
    x = _opt_float(val[0])
    y = _opt_float(val[1])
    z = _opt_float(val[2])
    if x is not None and y is not None and z is not None:
      return (x, y, z), math.sqrt(x * x + y * y + z * z)
    return None, None
  scalar = _opt_float(val)
  return None, (abs(scalar) if scalar is not None else None)


def _equilibrium_error_pct(applied: Any, reaction: Any) -> float | None:
  """Computes force or moment equilibrium error in percent.

  Supports either 3D vectors (`||F_applied + F_reaction|| / ||F_applied||`,
  requiring opposite-sign static equilibrium `F_app + R = 0`) or scalar
  magnitudes (`|F_app - F_react| / F_app`). When applied load is effectively
  zero (`||F_applied|| <= 1e-9`) but a nonzero spurious reaction exists
  (`||R|| > 1e-6`), returns `100.0%` imbalance rather than skipping.

  Args:
    applied: Applied load vector `(fx, fy, fz)` or scalar magnitude.
    reaction: Reaction vector `(rx, ry, rz)` or scalar magnitude.

  Returns:
    Non-negative percentage error, or `None` when either side is unavailable or
    both applied load and reaction are effectively zero.
  """
  a_vec, a_mag = _vec3_or_scalar_mag(applied)
  r_vec, r_mag = _vec3_or_scalar_mag(reaction)
  if a_mag is None or r_mag is None:
    return None
  if a_mag <= 1e-9:
    return 100.0 if r_mag > 1e-6 else None
  if a_vec is not None and r_vec is not None:
    sum_mag = math.sqrt(
        (a_vec[0] + r_vec[0]) ** 2
        + (a_vec[1] + r_vec[1]) ** 2
        + (a_vec[2] + r_vec[2]) ** 2
    )
    return 100.0 * sum_mag / a_mag
  return 100.0 * abs(a_mag - r_mag) / a_mag


def evaluate_fea_trust(
    *,
    solver: str,
    applied_force_n: Any = None,
    reaction_force_n: Any = None,
    applied_moment_nmm: Any = None,
    reaction_moment_nmm: Any = None,
    mesh_levels: Sequence[Mapping[str, Any]] = (),
    disp_drift_pct: float | None = None,
    stress_drift_pct: float | None = None,
    max_von_mises_mpa: float | None = None,
    yield_strength_mpa: float | None = None,
    safety_factor_min: float | None = None,
    sf_yield_min: float | None = None,
    peak_z_stress_mpa: float | None = None,
    peak_shear_xz_mpa: float | None = None,
    z_allowable_mpa: float | None = None,
    xz_allowable_mpa: float | None = None,
    sf_delam_min: float = DEFAULT_SF_DELAM_MIN,
    force_equilibrium_tol_pct: float = FORCE_EQUILIBRIUM_TOL_PCT,
    moment_equilibrium_tol_pct: float = MOMENT_EQUILIBRIUM_TOL_PCT,
    disp_convergence_tol_pct: float = DISP_CONVERGENCE_TOL_PCT,
    stress_convergence_tol_pct: float = STRESS_CONVERGENCE_TOL_PCT,
    singularity_stress_drift_pct: float = SINGULARITY_STRESS_DRIFT_PCT,
    solver_completed: bool | None = None,
    solver_error_count: int = 0,
) -> dict[str, Any]:
  """Evaluates solver-agnostic FEA physics and numerical trust checks.

  Universal numerical physics checks (solver completion, reaction equilibrium,
  mesh h-refinement convergence, BC singularity detection) always apply.
  Domain-specific safety-factor cutoffs are NOT hardcoded to an arbitrary
  maker/robotics value (`2.0`) when `sf_yield_min` is omitted: in that case,
  `safety_factor` is reported factually and only actual yielding (`SF < 1.0`)
  triggers a warning, while passing an explicit `sf_yield_min` gates against
  the project's required margin (e.g. `1.25` aerospace, `1.5` consumer HW,
  `2.0` industrial).

  Args:
    solver: Canonical solver name (`solidworks_cosmos`, `ansys_mapdl`,
      `simulia_abaqus`, `simcenter_nastran`, `calculix_ccx`, etc.).
    applied_force_n: Applied force 3-vector or scalar magnitude in Newtons.
    reaction_force_n: Total reaction force 3-vector or scalar magnitude in N.
    applied_moment_nmm: Optional applied moment 3-vector or magnitude in N*mm.
    reaction_moment_nmm: Optional reaction moment 3-vector or magnitude in N*mm.
    mesh_levels: Optional sequence of mesh-ladder levels ordered coarse to fine
      (`{element_size_mm, max_disp_mm, max_stress_mpa}`).
    disp_drift_pct: Optional precomputed displacement drift (%) between the two
      finest meshes.
    stress_drift_pct: Optional precomputed stress drift (%) between the two
      finest meshes.
    max_von_mises_mpa: Peak von Mises stress in MPa.
    yield_strength_mpa: Material yield strength in MPa.
    safety_factor_min: Optional solver-reported minimum factor of safety.
    sf_yield_min: Optional project-required minimum yield safety factor. When
      `None`, only yield onset (`SF < 1.0`) is flagged.
    peak_z_stress_mpa: Optional peak Z-direction tensile stress for FDM parts.
    peak_shear_xz_mpa: Optional peak interlaminar shear stress for FDM parts.
    z_allowable_mpa: Optional FDM Z-layer tensile allowable in MPa.
    xz_allowable_mpa: Optional FDM interlaminar shear allowable in MPa.
    sf_delam_min: Minimum acceptable FDM delamination safety factor (default
      3.0; only evaluated when `peak_z_stress_mpa` & `z_allowable_mpa` are set).
    force_equilibrium_tol_pct: Force equilibrium tolerance (%).
    moment_equilibrium_tol_pct: Moment equilibrium tolerance (%).
    disp_convergence_tol_pct: Mesh displacement convergence tolerance (%).
    stress_convergence_tol_pct: Mesh stress convergence tolerance (%).
    singularity_stress_drift_pct: Stress drift (%) threshold above which
      converged displacement + diverging stress signals a BC singularity.
    solver_completed: Whether the solver reported clean completion.
    solver_error_count: Count of fatal solver errors in output logs.

  Returns:
    Structured `gemcad.fea.trust/v1` audit dictionary with `assumptions`,
    `failure_context`, and contextualized `findings`.
  """
  findings: list[dict[str, Any]] = []
  hard_fail = False
  has_warning = False
  measured_checks = 0

  force_tol_src = checker_contract.source_if_explicit(
      force_equilibrium_tol_pct != FORCE_EQUILIBRIUM_TOL_PCT
  )
  moment_tol_src = checker_contract.source_if_explicit(
      moment_equilibrium_tol_pct != MOMENT_EQUILIBRIUM_TOL_PCT
  )
  disp_tol_src = checker_contract.source_if_explicit(
      disp_convergence_tol_pct != DISP_CONVERGENCE_TOL_PCT
  )
  stress_tol_src = checker_contract.source_if_explicit(
      stress_convergence_tol_pct != STRESS_CONVERGENCE_TOL_PCT
  )

  # 1. Solver completion check.
  if (solver_completed is not None and not solver_completed) or int(
      solver_error_count or 0
  ) > 0:
    measured_checks += 1
    hard_fail = True
    findings.append(
        checker_contract.contextualize_finding(
            {
                "code": "FEA-SOLVER-INCOMPLETE",
                "severity": "error",
                "message": (
                    f"Solver {solver!r} did not complete cleanly"
                    f" (completed={solver_completed},"
                    f" errors={solver_error_count})."
                ),
            },
            failure_class=checker_contract.FAILURE_BLATANT,
            measured=float(solver_error_count or 0),
            threshold=0.0,
            direction="invariant",
            unit="count",
            assumption_source=checker_contract.SOURCE_INVARIANT,
            interpretation_hint=(
                "Solver did not finish cleanly; inspect solver stderr/log for"
                " unconstrained rigid-body modes, contact divergence, or bad"
                " mesh elements before trusting any output field."
            ),
        )
    )
  elif solver_completed:
    measured_checks += 1

  # 2. Force and moment equilibrium.
  force_err_pct = _equilibrium_error_pct(applied_force_n, reaction_force_n)
  moment_err_pct = _equilibrium_error_pct(
      applied_moment_nmm, reaction_moment_nmm
  )
  eq_status = "not_measured"
  if force_err_pct is not None or moment_err_pct is not None:
    measured_checks += 1
    eq_ok = True
    if force_err_pct is not None and force_err_pct > force_equilibrium_tol_pct:
      eq_ok = False
      hard_fail = True
      findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "code": "FEA-FORCE-IMBALANCE",
                  "severity": "error",
                  "message": (
                      f"Reaction force imbalance {force_err_pct:.3f}% exceeds"
                      f" {force_equilibrium_tol_pct:.1f}% equilibrium bound."
                  ),
              },
              measured=force_err_pct,
              threshold=force_equilibrium_tol_pct,
              direction="max",
              unit="pct",
              borderline_pct=0.50,
              blatant_factor=10.0,
              is_physical_invariant=force_err_pct >= 2.0,
              measured_round=4,
              assumption_key="force_tol_pct",
              assumption_source=force_tol_src,
              interpretation_hint=(
                  "Large imbalance (>2%) signals missing/dropped loads, broken"
                  " contact ties, or rigid-body drift; slight exceedance"
                  " (<0.5%) on nonlinear contact may be numerical residual."
              ),
          )
      )
    if (
        moment_err_pct is not None
        and moment_err_pct > moment_equilibrium_tol_pct
    ):
      eq_ok = False
      hard_fail = True
      findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "code": "FEA-MOMENT-IMBALANCE",
                  "severity": "error",
                  "message": (
                      f"Reaction moment imbalance {moment_err_pct:.3f}% exceeds"
                      f" {moment_equilibrium_tol_pct:.1f}% equilibrium bound."
                  ),
              },
              measured=moment_err_pct,
              threshold=moment_equilibrium_tol_pct,
              direction="max",
              unit="pct",
              borderline_pct=0.50,
              blatant_factor=5.0,
              measured_round=4,
              assumption_key="moment_tol_pct",
              assumption_source=moment_tol_src,
              interpretation_hint=(
                  "Check reference-point moment arm and rotational BCs; minor"
                  " exceedance on large-deflection/contact runs can justify"
                  " relaxing `moment_equilibrium_tol_pct`."
              ),
          )
      )
    eq_status = "pass" if eq_ok else "fail"

  # 3. Mesh h-refinement convergence & BC singularity heuristic.
  eff_disp_drift = _opt_float(disp_drift_pct)
  eff_stress_drift = _opt_float(stress_drift_pct)
  finest_stress = _opt_float(max_von_mises_mpa)
  if len(mesh_levels) >= 2:
    coarse = mesh_levels[-2]
    fine = mesh_levels[-1]
    d_c = _first_opt_float(
        coarse, ("max_disp_mm", "max_displacement_mm", "ures_max_mm")
    )
    d_f = _first_opt_float(
        fine, ("max_disp_mm", "max_displacement_mm", "ures_max_mm")
    )
    if eff_disp_drift is None and d_c is not None and d_f is not None:
      denom = max(abs(d_f), 1e-12)
      eff_disp_drift = 100.0 * abs(d_f - d_c) / denom
    s_c = _first_opt_float(
        coarse, ("max_stress_mpa", "von_mises_max_mpa", "von_mises_max_MPa")
    )
    s_f = _first_opt_float(
        fine, ("max_stress_mpa", "von_mises_max_mpa", "von_mises_max_MPa")
    )
    if s_f is not None:
      finest_stress = s_f
    if eff_stress_drift is None and s_c is not None and s_f is not None:
      if max(abs(s_c), abs(s_f)) > STRESS_NOISE_FLOOR_MPA:
        eff_stress_drift = 100.0 * abs(s_f - s_c) / max(abs(s_f), 1e-12)
      else:
        eff_stress_drift = 0.0

  conv_status = "not_measured"
  singularity_suspected = False
  if eff_disp_drift is not None or eff_stress_drift is not None:
    measured_checks += 1
    conv_ok = True
    disp_ok = (
        eff_disp_drift is None or eff_disp_drift <= disp_convergence_tol_pct
    )
    stress_above_noise = (
        finest_stress is None or abs(finest_stress) > STRESS_NOISE_FLOOR_MPA
    )
    stress_ok = (
        eff_stress_drift is None
        or not stress_above_noise
        or eff_stress_drift <= stress_convergence_tol_pct
    )
    if not disp_ok and eff_disp_drift is not None:
      conv_ok = False
      hard_fail = True
      findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "code": "FEA-DISP-NOT-CONVERGED",
                  "severity": "error",
                  "message": (
                      f"Displacement mesh drift {eff_disp_drift:.2f}% exceeds"
                      f" {disp_convergence_tol_pct:.1f}% limit."
                  ),
              },
              measured=eff_disp_drift,
              threshold=disp_convergence_tol_pct,
              direction="max",
              unit="pct",
              borderline_pct=0.50,
              blatant_factor=4.0,
              measured_round=4,
              assumption_key="disp_tol_pct",
              assumption_source=disp_tol_src,
              interpretation_hint=(
                  "Refine the mesh (especially through thin-wall bending"
                  " sections); borderline 2-3% drift may be acceptable for"
                  " early conceptual screening."
              ),
          )
      )
    if not stress_ok and eff_stress_drift is not None:
      conv_ok = False
      hard_fail = True
      if (
          disp_ok
          and eff_disp_drift is not None
          and eff_stress_drift >= singularity_stress_drift_pct
      ):
        singularity_suspected = True
        conv_status = "singularity_fail"
        sing_src = checker_contract.source_if_explicit(
            singularity_stress_drift_pct != SINGULARITY_STRESS_DRIFT_PCT
        )
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "code": "FEA-BC-SINGULARITY-SUSPECTED",
                    "severity": "error",
                    "message": (
                        f"Displacement converged ({eff_disp_drift:.2f}%) while"
                        f" peak stress jumped {eff_stress_drift:.1f}% — inspect"
                        " for boundary-condition or sharp re-entrant corner"
                        " singularity."
                    ),
                },
                failure_class=checker_contract.FAILURE_CONTEXTUAL,
                measured=round(eff_stress_drift, 4),
                threshold=singularity_stress_drift_pct,
                direction="contextual",
                unit="pct",
                margin_ratio=round(
                    eff_stress_drift / max(singularity_stress_drift_pct, 1e-6),
                    4,
                ),
                assumption_key="singularity_stress_drift_pct",
                assumption_source=sing_src,
                interpretation_hint=(
                    "Peak nodal stress at a sharp corner or rigid clamp often"
                    " diverges mathematically while bulk stiffness is accurate;"
                    " inspect the stress plot, add a realistic fillet, or probe"
                    " nominal stress away from the BC."
                ),
            )
        )
      else:
        findings.append(
            checker_contract.contextualize_threshold_finding(
                {
                    "code": "FEA-STRESS-NOT-CONVERGED",
                    "severity": "error",
                    "message": (
                        f"Stress mesh drift {eff_stress_drift:.2f}% exceeds"
                        f" {stress_convergence_tol_pct:.1f}% limit."
                    ),
                },
                measured=eff_stress_drift,
                threshold=stress_convergence_tol_pct,
                direction="max",
                unit="pct",
                borderline_pct=0.50,
                blatant_factor=4.0,
                measured_round=4,
                assumption_key="stress_tol_pct",
                assumption_source=stress_tol_src,
                interpretation_hint=(
                    "Run one finer local mesh refinement around the peak stress"
                    " hotspot; borderline 5-7.5% drift may be acceptable for"
                    " preliminary sizing."
                ),
            )
        )
    if conv_status == "not_measured":
      conv_status = "pass" if conv_ok else "fail"

  # 4. Yield and optional anisotropic FDM delamination safety factors.
  sf_val = _opt_float(safety_factor_min)
  vm = _opt_float(max_von_mises_mpa)
  ys = _opt_float(yield_strength_mpa)
  if sf_val is None and vm is not None and ys is not None and vm > 0.0:
    sf_val = ys / vm

  delam_sf: float | None = None
  has_z_delam = (
      peak_z_stress_mpa is not None
      and z_allowable_mpa is not None
      and z_allowable_mpa > 0.0
  )
  has_xz_delam = (
      peak_shear_xz_mpa is not None
      and xz_allowable_mpa is not None
      and xz_allowable_mpa > 0.0
  )
  if has_z_delam or has_xz_delam:
    z_term = (
        max(0.0, float(peak_z_stress_mpa)) / float(z_allowable_mpa)
        if has_z_delam
        else 0.0
    )
    xz_term = (
        abs(float(peak_shear_xz_mpa)) / float(xz_allowable_mpa)
        if has_xz_delam
        else 0.0
    )
    idx = math.hypot(z_term, xz_term)
    delam_sf = (1.0 / idx) if idx > 1e-12 else float("inf")

  eff_sf_target = _opt_float(sf_yield_min)
  sf_limit_source = (
      "explicit_override" if eff_sf_target is not None else "yield_onset_only"
  )
  allow_status = "not_measured"
  if sf_val is not None or delam_sf is not None:
    measured_checks += 1
    allow_ok = True
    allow_hard_fail = False
    if sf_val is not None:
      if eff_sf_target is not None and sf_val < eff_sf_target:
        allow_ok = False
        is_yielding = sf_val < 1.0
        if is_yielding:
          allow_hard_fail = True
          hard_fail = True
        else:
          has_warning = True
        findings.append(
            checker_contract.contextualize_threshold_finding(
                {
                    "code": "FEA-SF-BELOW-LIMIT",
                    "severity": "error" if is_yielding else "warning",
                    "message": (
                        f"Minimum yield safety factor {sf_val:.2f} is below"
                        f" required target {eff_sf_target:.2f}."
                    ),
                },
                measured=sf_val,
                threshold=eff_sf_target,
                direction="min",
                unit="factor",
                borderline_pct=0.15,
                blatant_factor=2.0,
                is_physical_invariant=is_yielding,
                measured_round=3,
                threshold_round=3,
                assumption_key="sf_yield_min",
                assumption_source=checker_contract.SOURCE_EXPLICIT,
                interpretation_hint=(
                    "SF < 1.0 means physical yielding; if SF >= 1.0 and close"
                    " to target, check whether peak stress is a localized BC"
                    " hotspot or requires stiffening/stronger alloy."
                ),
            )
        )
      elif eff_sf_target is None and sf_val < 1.0:
        allow_ok = False
        allow_hard_fail = True
        hard_fail = True
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "code": "FEA-YIELD-EXCEEDED",
                    "severity": "error",
                    "message": (
                        f"Minimum yield safety factor {sf_val:.2f} is below 1.0"
                        " (peak stress exceeds material yield strength)."
                    ),
                },
                failure_class=checker_contract.FAILURE_BLATANT,
                measured=round(sf_val, 3),
                threshold=1.0,
                direction="min",
                unit="factor",
                margin_ratio=round(sf_val, 4),
                assumption_key="sf_yield_min",
                assumption_source=checker_contract.SOURCE_INVARIANT,
                interpretation_hint=(
                    "Peak von Mises stress exceeds material yield strength"
                    " (SF < 1.0); verify it is not a sharp-corner BC"
                    " singularity before stiffening or upgrading material."
                ),
            )
        )
    if delam_sf is not None and delam_sf < sf_delam_min:
      allow_ok = False
      is_delam_fail = delam_sf < 1.0
      if is_delam_fail:
        allow_hard_fail = True
        hard_fail = True
      else:
        has_warning = True
      findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "code": "FEA-DELAM-SF-BELOW-LIMIT",
                  "severity": "error" if is_delam_fail else "warning",
                  "message": (
                      "Anisotropic FDM delamination safety factor"
                      f" {delam_sf:.2f} is below {sf_delam_min:.2f}."
                  ),
              },
              measured=delam_sf,
              threshold=sf_delam_min,
              direction="min",
              unit="factor",
              borderline_pct=0.20,
              blatant_factor=2.5,
              is_physical_invariant=is_delam_fail,
              measured_round=3,
              threshold_round=3,
              assumption_key="sf_delam_min",
              assumption_source=checker_contract.source_if_explicit(
                  sf_delam_min != DEFAULT_SF_DELAM_MIN
              ),
              interpretation_hint=(
                  "FDM Z-layer delamination margin is low; re-orient print"
                  " layers so tension runs in-plane, add fasteners, or adjust"
                  " `sf_delam_min` to coupon test data."
              ),
          )
      )
    allow_status = (
        "pass" if allow_ok else ("fail" if allow_hard_fail else "warning")
    )

  if hard_fail:
    trust_status = "untrusted"
  elif has_warning:
    trust_status = "warning"
  elif eq_status == "not_measured" and conv_status == "not_measured":
    # Do not stamp a solve "trusted" when neither equilibrium nor mesh
    # convergence was verified.
    trust_status = "partial"
  else:
    trust_status = "trusted"

  assumptions = {
      "force_tol_pct": checker_contract.assumption(
          name="force_tol_pct",
          value=force_equilibrium_tol_pct,
          default=FORCE_EQUILIBRIUM_TOL_PCT,
          unit="pct",
          source=force_tol_src,
          intended_use="Linear static global force equilibrium bound.",
          how_to_override=(
              "evaluate_fea_trust(..., force_equilibrium_tol_pct=...)"
          ),
          when_to_change=(
              "Relax to 0.5-2.0% for nonlinear contact/friction solves."
          ),
      ),
      "moment_tol_pct": checker_contract.assumption(
          name="moment_tol_pct",
          value=moment_equilibrium_tol_pct,
          default=MOMENT_EQUILIBRIUM_TOL_PCT,
          unit="pct",
          source=moment_tol_src,
          intended_use="Linear static global moment equilibrium bound.",
          how_to_override=(
              "evaluate_fea_trust(..., moment_equilibrium_tol_pct=...)"
          ),
          when_to_change=(
              "Relax to 2-5% for large-deformation or frictional contact."
          ),
      ),
      "disp_tol_pct": checker_contract.assumption(
          name="disp_tol_pct",
          value=disp_convergence_tol_pct,
          default=DISP_CONVERGENCE_TOL_PCT,
          unit="pct",
          source=disp_tol_src,
          intended_use="h-refinement displacement convergence bound.",
          how_to_override=(
              "evaluate_fea_trust(..., disp_convergence_tol_pct=...)"
          ),
          when_to_change=(
              "Tighten to 0.5-1% for optics; relax to 5% for screening."
          ),
      ),
      "stress_tol_pct": checker_contract.assumption(
          name="stress_tol_pct",
          value=stress_convergence_tol_pct,
          default=STRESS_CONVERGENCE_TOL_PCT,
          unit="pct",
          source=stress_tol_src,
          intended_use="h-refinement peak von Mises stress convergence bound.",
          how_to_override=(
              "evaluate_fea_trust(..., stress_convergence_tol_pct=...)"
          ),
          when_to_change=(
              "Relax to 10% for preliminary sizing or probe nominal stress."
          ),
      ),
      "sf_yield_min": checker_contract.assumption(
          name="sf_yield_min",
          value=eff_sf_target,
          default=None,
          unit="factor",
          source=checker_contract.source_if_explicit(
              eff_sf_target is not None, checker_contract.SOURCE_UNSET
          ),
          intended_use=(
              "Unset by default (flags only physical yield SF < 1.0); pass"
              " project FoS target explicitly."
          ),
          how_to_override="evaluate_fea_trust(..., sf_yield_min=...)",
          when_to_change=(
              "Set to domain requirement (1.25 aerospace, 1.5-2.0 robotics,"
              " 3.0+ lifting)."
          ),
      ),
      "singularity_stress_drift_pct": checker_contract.assumption(
          name="singularity_stress_drift_pct",
          value=singularity_stress_drift_pct,
          default=SINGULARITY_STRESS_DRIFT_PCT,
          unit="pct",
          source=checker_contract.source_if_explicit(
              singularity_stress_drift_pct != SINGULARITY_STRESS_DRIFT_PCT
          ),
          intended_use=(
              "Flags probable sharp-corner/BC mathematical stress singularity"
              " when displacement converges while peak stress jumps above this"
              " threshold."
          ),
          how_to_override=(
              "evaluate_fea_trust(..., singularity_stress_drift_pct=...)"
          ),
          when_to_change=(
              "Interpret contextually: add realistic fillet radii or probe"
              " stress 1-2 elements away from fixed BCs."
          ),
      ),
      "sf_delam_min": checker_contract.assumption(
          name="sf_delam_min",
          value=sf_delam_min,
          default=DEFAULT_SF_DELAM_MIN,
          unit="factor",
          source=checker_contract.source_if_explicit(
              sf_delam_min != DEFAULT_SF_DELAM_MIN
          ),
          intended_use=(
              "Minimum anisotropic FDM inter-layer delamination safety factor"
              " (only evaluated when Z/XZ allowables are supplied)."
          ),
          how_to_override="evaluate_fea_trust(..., sf_delam_min=...)",
          when_to_change=(
              "Tune to tested printed-coupon interlayer safety margin when"
              " evaluating load-bearing FDM parts."
          ),
      ),
  }

  return {
      "schema": SCHEMA,
      "solver": solver,
      "trust_status": trust_status,
      "equilibrium": {
          "status": eq_status,
          "force_error_pct": (
              round(force_err_pct, 4) if force_err_pct is not None else None
          ),
          "moment_error_pct": (
              round(moment_err_pct, 4) if moment_err_pct is not None else None
          ),
      },
      "mesh_convergence": {
          "status": conv_status,
          "levels_checked": len(mesh_levels),
          "disp_drift_pct": (
              round(eff_disp_drift, 4) if eff_disp_drift is not None else None
          ),
          "stress_drift_pct": (
              round(eff_stress_drift, 4)
              if eff_stress_drift is not None
              else None
          ),
          "singularity_suspected": singularity_suspected,
      },
      "allowables": {
          "status": allow_status,
          "safety_factor": (
              round(sf_val, 3)
              if sf_val is not None and math.isfinite(sf_val)
              else None
          ),
          "sf_yield_min": eff_sf_target,
          "sf_limit_source": sf_limit_source,
          "delamination_sf": (
              round(delam_sf, 3)
              if delam_sf is not None and math.isfinite(delam_sf)
              else None
          ),
      },
      "assumptions": assumptions,
      "failure_context": checker_contract.summarize_failure_context(findings),
      "findings": findings,
  }


_COSMOS_REACTION_LINE_RE = re.compile(
    r"(?:TOTAL\s+REACTION\s+FORCE|SUM\s+OF\s+REACTION\s+FORCES?"
    r"|REACTION\s+FORCE\s*\(N\))"
    r"[^\n]*?([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)"
    r"(?:[\s,]+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)"
    r"[\s,]+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?))?",
    re.IGNORECASE,
)


def _extract_cosmos_reaction_force(fea_res: Mapping[str, Any]) -> Any:
  """Extracts total reaction force from COSMOSWorks telemetry or `.OUT` text."""
  rxn = fea_res.get("reaction_force_n")
  if rxn is not None:
    return rxn
  for nested_key in ("results_min_max", "static_study", "nonlinear_study"):
    nested = fea_res.get(nested_key)
    if (
        isinstance(nested, Mapping)
        and nested.get("reaction_force_n") is not None
    ):
      return nested.get("reaction_force_n")
  raw_cwr = fea_res.get("cwr_out_report")
  cwr_text = ""
  if isinstance(raw_cwr, Mapping):
    if raw_cwr.get("reaction_force_n") is not None:
      return raw_cwr.get("reaction_force_n")
    excerpt = raw_cwr.get("tail_excerpt")
    if isinstance(excerpt, str) and excerpt:
      cwr_text = excerpt
    else:
      alt_text = raw_cwr.get("text")
      if isinstance(alt_text, str):
        cwr_text = alt_text
  elif isinstance(raw_cwr, str):
    cwr_text = raw_cwr
  if cwr_text:
    m = _COSMOS_REACTION_LINE_RE.search(cwr_text)
    if m:
      if m.group(2) is not None and m.group(3) is not None:
        return (float(m.group(1)), float(m.group(2)), float(m.group(3)))
      return float(m.group(1))
  return None


def audit_cosmos_fea_result(
    fea_res: Mapping[str, Any],
    *,
    applied_force_n: Any = None,
    yield_strength_mpa: float | None = None,
    sf_yield_min: float | None = None,
) -> dict[str, Any]:
  """Builds an FEA trust audit from a SOLIDWORKS COSMOSWorks result dict."""
  passes = fea_res.get("h_refinement_passes")
  if not passes:
    passes = fea_res.get("convergence_log")
  levels: list[Mapping[str, Any]] = (
      [p for p in passes if isinstance(p, Mapping)]
      if isinstance(passes, Sequence) and not isinstance(passes, (str, bytes))
      else []
  )
  raw_drift = _opt_float(fea_res.get("mesh_convergence_drift_pct"))
  drift = raw_drift if len(levels) >= 2 else None
  vm = _first_opt_float(
      fea_res, ("von_mises_max_mpa", "max_von_mises_mpa", "von_mises_max_MPa")
  )
  raw_fos = _first_opt_float(fea_res, ("fos_min", "min_fos"))
  fos = raw_fos if (raw_fos is not None and raw_fos > 0.0) else None
  if yield_strength_mpa is not None:
    raw_ys = _opt_float(yield_strength_mpa)
  else:
    raw_ys = _first_opt_float(
        fea_res, ("yield_strength_mpa", "catalog_yield_strength_mpa")
    )
  ys = raw_ys if (raw_ys is not None and raw_ys > 0.0) else None
  rxn = _extract_cosmos_reaction_force(fea_res)
  if applied_force_n is not None:
    app = applied_force_n
  elif fea_res.get("applied_force_n") is not None:
    app = fea_res.get("applied_force_n")
  else:
    raw_force_n = _opt_float(fea_res.get("force_n"))
    app = (
        raw_force_n if (raw_force_n is not None and raw_force_n > 0.0) else None
    )
  sv_stat = str(fea_res.get("solver_status") or "").strip().upper()
  completed = (
      True
      if sv_stat in ("", "OK", "SOLVED", "SUCCESS")
      else (False if "FAIL" in sv_stat or "ERR" in sv_stat else None)
  )
  return evaluate_fea_trust(
      solver="solidworks_cosmos",
      applied_force_n=app,
      reaction_force_n=rxn,
      mesh_levels=levels,
      stress_drift_pct=drift,
      max_von_mises_mpa=vm,
      yield_strength_mpa=ys,
      safety_factor_min=fos,
      sf_yield_min=sf_yield_min,
      solver_completed=completed,
  )


_MAPDL_RXN_HEADER_RE = re.compile(
    r"(?:\bPRRSOL\b|\bREACTION\s+SOLUTIONS?\b|\bNODE\s+FX\s+FY\s+FZ\b)",
    re.IGNORECASE,
)
_MAPDL_NON_RXN_HEADER_RE = re.compile(
    r"(?:\bPRNSOL\b|\bPRESOL\b|\bNODAL\s+SOLUTION\b"
    r"|\bNODE\s+(?:UX|UY|UZ|SX|SY|SZ|TEMP|VOLT)\b)",
    re.IGNORECASE,
)
_MAPDL_VALUE_ROW_RE = re.compile(
    r"^\s*VALUE\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)


def _extract_mapdl_reaction_total(
    log_text: str,
) -> tuple[float, float, float] | None:
  """Extracts the `TOTAL VALUES` / `VALUE` triple from a MAPDL PRRSOL table."""
  in_rxn_table = False
  saw_total_values = False
  last_rxn: tuple[float, float, float] | None = None
  for line in (log_text or "").splitlines():
    if _MAPDL_RXN_HEADER_RE.search(line):
      in_rxn_table = True
      saw_total_values = False
      continue
    if _MAPDL_NON_RXN_HEADER_RE.search(line):
      in_rxn_table = False
      saw_total_values = False
      continue
    if not in_rxn_table:
      continue
    if re.search(r"\bTOTAL\s+VALUES\b", line, re.IGNORECASE):
      saw_total_values = True
      continue
    if saw_total_values:
      match = _MAPDL_VALUE_ROW_RE.match(line)
      if match:
        last_rxn = (
            float(match.group(1)),
            float(match.group(2)),
            float(match.group(3)),
        )
        saw_total_values = False
  return last_rxn


_MAPDL_FATAL_RE = re.compile(
    r"(?:\*{3}\s*(?:ERROR|FATAL)\s*\*{3}|SOLUTION\s+NOT\s+CONVERGED"
    r"|ABNORMAL\s+EXIT|RUN\s+TERMINATED)",
    re.IGNORECASE,
)


def audit_ansys_mapdl_log(
    log_text: str,
    *,
    parsed_metrics: Mapping[str, Any] | None = None,
    applied_force_n: Any = None,
    yield_strength_mpa: float | None = None,
) -> dict[str, Any]:
  """Builds an FEA trust audit from Ansys MAPDL `.out` text and metrics."""
  pm = parsed_metrics or {}
  text = log_text or ""
  rxn = _extract_mapdl_reaction_total(text)
  log_fatal_cnt = len(_MAPDL_FATAL_RE.findall(text))
  if "normal_exit" in pm:
    completed: bool | None = bool(pm.get("normal_exit")) and log_fatal_cnt == 0
  elif log_fatal_cnt > 0:
    completed = False
  elif re.search(
      r"SOLUTION\s+CONVERGED|NORMAL\s+EXIT|EXIT\s+ANSYS\s+WITHOUT\s+SAVING",
      text,
      re.IGNORECASE,
  ):
    completed = True
  else:
    completed = None
  err_cnt = max(int(pm.get("error_count") or 0), log_fatal_cnt)
  return evaluate_fea_trust(
      solver="ansys_mapdl",
      applied_force_n=applied_force_n,
      reaction_force_n=rxn,
      max_von_mises_mpa=_opt_float(pm.get("max_von_mises_seqv")),
      yield_strength_mpa=yield_strength_mpa,
      solver_completed=completed,
      solver_error_count=err_cnt,
  )


_ABAQUS_RF_HEADER_RE = re.compile(
    r"(?:\bRF1\b|\bREACTION\s+FORCES?\b|\bFOOT-\s+RF\b)", re.IGNORECASE
)
_ABAQUS_NON_RF_HEADER_RE = re.compile(
    r"\bNODE\b.*\b(?:U1|CF1|TF1|VF1|AF1|NT11|COOR1)\b", re.IGNORECASE
)
_ABAQUS_TOTAL_ROW_RE = re.compile(
    r"^\s*TOTAL\s+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)


def _extract_abaqus_rf_total(
    dat_text: str,
) -> tuple[float, float, float] | None:
  """Extracts the `TOTAL` reaction-force triple from an Abaqus `.dat` RF table."""
  in_rf_table = False
  last_rf: tuple[float, float, float] | None = None
  for line in (dat_text or "").splitlines():
    if _ABAQUS_RF_HEADER_RE.search(line):
      in_rf_table = True
      continue
    if _ABAQUS_NON_RF_HEADER_RE.search(line):
      in_rf_table = False
      continue
    if in_rf_table:
      match = _ABAQUS_TOTAL_ROW_RE.match(line)
      if match:
        last_rf = (
            float(match.group(1)),
            float(match.group(2)),
            float(match.group(3)),
        )
        in_rf_table = False
  return last_rf


def audit_abaqus_log(
    sta_text: str,
    *,
    dat_text: str = "",
    parsed_metrics: Mapping[str, Any] | None = None,
    applied_force_n: Any = None,
    max_von_mises_mpa: float | None = None,
    yield_strength_mpa: float | None = None,
    safety_factor_min: float | None = None,
    sf_yield_min: float | None = None,
) -> dict[str, Any]:
  """Builds an FEA trust audit from SIMULIA Abaqus `.sta` and optional `.dat`."""
  pm = parsed_metrics or {}
  if "completed_successfully" in pm:
    completed = bool(pm.get("completed_successfully"))
  else:
    completed = (
        "THE ANALYSIS HAS COMPLETED SUCCESSFULLY" in (sta_text or "").upper()
    )
  if "aborted" in pm:
    aborted = bool(pm.get("aborted"))
  else:
    sta_upper = (sta_text or "").upper()
    dat_upper = (dat_text or "").upper()
    aborted = (
        "THE ANALYSIS HAS NOT BEEN COMPLETED" in sta_upper
        or "TOO MANY ATTEMPTS MADE FOR THIS INCREMENT" in sta_upper
        or "TIME INCREMENT REQUIRED IS LESS THAN THE MINIMUM SPECIFIED"
        in sta_upper
        or "***ERROR:" in dat_upper
    )
  rxn = _extract_abaqus_rf_total(dat_text) if dat_text else None
  eff_vm = (
      _opt_float(max_von_mises_mpa)
      if max_von_mises_mpa is not None
      else _first_opt_float(
          pm, ("max_von_mises_mpa", "von_mises_max_mpa", "max_mises_mpa")
      )
  )
  eff_sf = (
      _opt_float(safety_factor_min)
      if safety_factor_min is not None
      else _first_opt_float(
          pm, ("safety_factor_min", "safety_factor", "fos_min")
      )
  )
  return evaluate_fea_trust(
      solver="simulia_abaqus",
      applied_force_n=applied_force_n,
      reaction_force_n=rxn,
      max_von_mises_mpa=eff_vm,
      yield_strength_mpa=yield_strength_mpa,
      safety_factor_min=eff_sf,
      sf_yield_min=sf_yield_min,
      solver_completed=completed and not aborted,
      solver_error_count=1 if aborted else 0,
  )


_CCX_TOTAL_FORCE_RE = re.compile(
    r"total\s+force\s*\(fx,fy,fz\).*?\n\s*"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)


def audit_calculix_result(
    fea_results: Mapping[str, Any],
    *,
    dat_text: str = "",
    applied_force_n: Any = None,
    yield_strength_mpa: float | None = None,
    sf_yield_min: float | None = None,
    mesh_levels: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
  """Builds an FEA trust audit from CalculiX `.frd`/`.dat` results."""
  rxn: Any = fea_results.get("reaction_force_n")
  if rxn is None and dat_text:
    matches = list(_CCX_TOTAL_FORCE_RE.finditer(dat_text))
    if matches:
      m_rf = matches[-1]
      rxn = (float(m_rf.group(1)), float(m_rf.group(2)), float(m_rf.group(3)))
  vm = _opt_float(
      fea_results.get("max_von_mises_mpa", fea_results.get("von_mises_max_mpa"))
  )
  sf = _opt_float(fea_results.get("safety_factor"))
  if "solver_completed" in fea_results:
    completed: bool | None = bool(fea_results.get("solver_completed"))
  elif "ok" in fea_results:
    completed = bool(fea_results.get("ok"))
  elif "status" in fea_results:
    st = str(fea_results.get("status") or "").strip().lower()
    completed = st in ("ok", "solved", "success", "completed")
  else:
    completed = (
        True if (vm is not None or sf is not None or rxn is not None) else None
    )
  ccx_dat_errors = len(
      re.findall(r"^\s*\*ERROR\b", dat_text or "", re.IGNORECASE | re.MULTILINE)
  )
  if ccx_dat_errors > 0:
    completed = False
  return evaluate_fea_trust(
      solver="calculix_ccx",
      applied_force_n=applied_force_n,
      reaction_force_n=rxn,
      mesh_levels=mesh_levels,
      max_von_mises_mpa=vm,
      yield_strength_mpa=yield_strength_mpa,
      safety_factor_min=sf,
      sf_yield_min=sf_yield_min,
      solver_completed=completed,
      solver_error_count=ccx_dat_errors,
  )
