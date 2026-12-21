"""Unified assumptions API and failure contextualization contract for CAD checks.

Every checker in `cad_checks` (DFM, fasteners, FEA trust, change footprint,
visual diff, and STEP B-Rep auditing) relies on explicit engineering tolerances
and heuristics. This module defines two lightweight, pure-stdlib contracts so
models can inspect and tune assumptions instead of blindly trusting opaque
pass/fail booleans:

1. **Assumptions Contract (`assumptions` map +
`describe_checker_assumptions`)**:
   Documents each active numeric assumption—its effective `value`, recommended
   `default` for its `intended_use`, `source` (`physical_invariant`,
   `explicit_override`, `process_profile_heuristic`, `derived_from_input`,
   `default_heuristic`, `unset_measurement_only`), exact `how_to_override`
   parameter, and `when_to_change` guidance.
2. **Failure Contextualization (`contextualize_finding`,
`summarize_failure_context`)**:
   Classifies every finding into four actionable decision tiers:
   - `blatant_defect`: Clear physical, topological, or catastrophic failure
     (corrupt B-Rep, solver crash, material yielding SF < 1.0, gross solid
     overlap, disconnected fastener, or wall far below minimum).
   - `heuristic_violation`: Substantially beyond a process/design rule of thumb
     — real engineering risk unless specialized tooling/processes apply.
   - `borderline_nuanced`: Within a modest margin of a heuristic or tolerance
     threshold — verify visually or against drawing specs before invasive edits,
     or override the assumption if it does not match the part's real spec.
   - `contextual_tradeoff`: Geometry alone cannot distinguish defect from
     intent without domain context (e.g., floating parts in an air-gapped motor
     or exploded kit, open reference surfaces, sharp re-entrant BC singularity).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Any

CONTRACT_SCHEMA = "gemcad.checker.contract/v1"

FAILURE_BLATANT = "blatant_defect"
FAILURE_HEURISTIC = "heuristic_violation"
FAILURE_BORDERLINE = "borderline_nuanced"
FAILURE_CONTEXTUAL = "contextual_tradeoff"

ALL_FAILURE_CLASSES: tuple[str, ...] = (
    FAILURE_BLATANT,
    FAILURE_HEURISTIC,
    FAILURE_BORDERLINE,
    FAILURE_CONTEXTUAL,
)

SOURCE_INVARIANT = "physical_invariant"
SOURCE_EXPLICIT = "explicit_override"
SOURCE_PROCESS_PROFILE = "process_profile_heuristic"
SOURCE_DERIVED = "derived_from_input"
SOURCE_DEFAULT = "default_heuristic"
SOURCE_UNSET = "unset_measurement_only"


def opt_float(val: Any) -> float | None:
  """Converts `val` to a finite `float`, returning `None` for booleans/invalid."""
  if val is None or isinstance(val, bool):
    return None
  try:
    out = float(val)
    return out if math.isfinite(out) else None
  except (TypeError, ValueError):
    return None


def assumption(
    *,
    name: str,
    value: Any,
    default: Any,
    unit: str,
    source: str,
    intended_use: str,
    how_to_override: str,
    when_to_change: str,
) -> dict[str, Any]:
  """Builds one structured assumption entry for a checker report.

  Args:
    name: Canonical assumption key name.
    value: Effective value used in this check run (`None` when unset).
    default: Recommended default value for the intended use.
    unit: Engineering unit (`mm`, `mm3`, `deg`, `pct`, `ratio`, `factor`, etc.).
    source: Provenance tag (`SOURCE_*`).
    intended_use: Short description of the engineering scenario assumed.
    how_to_override: Exact tool/JSON parameter path to override this assumption.
    when_to_change: Concrete guidance on when and how to adjust the value.

  Returns:
    JSON-serializable assumption dictionary.
  """
  return {
      "name": name,
      "value": value,
      "default": default,
      "unit": unit,
      "source": source,
      "intended_use": intended_use,
      "how_to_override": how_to_override,
      "when_to_change": when_to_change,
  }


def classify_threshold_breach(
    measured: float | None,
    threshold: float | None,
    *,
    direction: str,
    borderline_pct: float = 0.25,
    blatant_factor: float = 2.5,
    is_physical_invariant: bool = False,
) -> tuple[str, float | None]:
  """Classifies how severe a numeric threshold breach is.

  Args:
    measured: Measured value from geometry or solver output.
    threshold: Threshold value compared against (`> 0` for ratio calculation).
    direction: `'min'` (`measured < threshold` fails) or `'max'` (`measured >
      threshold` fails).
    borderline_pct: Relative margin inside which a breach is classified as
      `borderline_nuanced` (e.g. `0.25` means within 25% of threshold).
    blatant_factor: Multiplicative overshoot (for `'max'`) or reciprocal
      undershoot (for `'min'`) past which a breach is `blatant_defect`.
    is_physical_invariant: When True (e.g., yield SF < 1.0), any breach is
      classified as `blatant_defect`.

  Returns:
    Tuple `(failure_class, margin_ratio)` where `margin_ratio` is
    `round(measured / threshold, 4)` when both are finite and `threshold > 0`,
    else `None`.
  """
  ratio: float | None = None
  if (
      measured is not None
      and threshold is not None
      and math.isfinite(measured)
      and math.isfinite(threshold)
      and abs(threshold) > 1e-12
  ):
    ratio = round(measured / threshold, 4)

  if is_physical_invariant:
    return (FAILURE_BLATANT, ratio)

  if ratio is None:
    return (FAILURE_HEURISTIC, None)

  if direction == "min":
    if ratio <= 1.0 / max(blatant_factor, 1.01):
      return (FAILURE_BLATANT, ratio)
    if ratio >= max(0.0, 1.0 - borderline_pct):
      return (FAILURE_BORDERLINE, ratio)
    return (FAILURE_HEURISTIC, ratio)

  # direction == "max"
  if ratio >= max(blatant_factor, 1.01):
    return (FAILURE_BLATANT, ratio)
  if ratio <= 1.0 + borderline_pct:
    return (FAILURE_BORDERLINE, ratio)
  return (FAILURE_HEURISTIC, ratio)


def contextualize_finding(
    finding: Mapping[str, Any],
    *,
    failure_class: str,
    measured: float | None = None,
    threshold: float | None = None,
    direction: str = "invariant",
    unit: str = "",
    margin_ratio: float | None = None,
    assumption_key: str = "",
    assumption_source: str = SOURCE_DEFAULT,
    interpretation_hint: str = "",
) -> dict[str, Any]:
  """Returns a copy of `finding` enriched with failure-triage metadata.

  Preserves every existing field in `finding` untouched while adding
  `failure_class`, `evidence`, and `interpretation_hint`.

  Args:
    finding: Existing structured finding dictionary.
    failure_class: One of `ALL_FAILURE_CLASSES`.
    measured: Numeric measurement backing the finding, if any.
    threshold: Threshold value compared against, if any.
    direction: `'min'`, `'max'`, `'invariant'`, or `'contextual'`.
    unit: Physical unit string for `measured`/`threshold`.
    margin_ratio: Dimensionless `measured / threshold` ratio, if applicable.
    assumption_key: Key in the parent report's `assumptions` map.
    assumption_source: Provenance tag (`SOURCE_*`).
    interpretation_hint: Concise guidance helping the model decide next steps.

  Returns:
    Enriched finding dictionary.
  """
  out = dict(finding)
  out["failure_class"] = failure_class
  out["evidence"] = {
      "measured": measured,
      "threshold": threshold,
      "direction": direction,
      "unit": unit,
      "margin_ratio": margin_ratio,
      "assumption_key": assumption_key,
      "assumption_source": assumption_source,
  }
  if interpretation_hint:
    out["interpretation_hint"] = interpretation_hint
  return out


def source_if_explicit(is_explicit: bool, default: str = SOURCE_DEFAULT) -> str:
  """Returns `SOURCE_EXPLICIT` when `is_explicit` is True, else `default`."""
  return SOURCE_EXPLICIT if is_explicit else default


def contextualize_threshold_finding(
    finding: Mapping[str, Any],
    *,
    measured: float | None,
    threshold: float | None,
    direction: str,
    unit: str = "",
    borderline_pct: float = 0.25,
    blatant_factor: float = 2.5,
    is_physical_invariant: bool = False,
    measured_round: int | None = None,
    threshold_round: int | None = None,
    assumption_key: str = "",
    assumption_source: str = SOURCE_DEFAULT,
    interpretation_hint: str = "",
) -> dict[str, Any]:
  """Classifies a threshold breach and returns the contextualized finding.

  Args:
    finding: Base finding dictionary copied and enriched with triage fields.
    measured: Observed numeric measurement, or `None` when unavailable (causes
      `classify_threshold_breach` to fall back unless invariant is set).
    threshold: Threshold value compared against, or `None` when unset (omits
      `margin_ratio` calculation).
    direction: `'min'` (`measured < threshold` fails) or `'max'` (`measured >
      threshold` fails).
    unit: Physical unit string for `measured`/`threshold`.
    borderline_pct: Relative margin inside which a breach classifies as
      `borderline_nuanced`.
    blatant_factor: Multiplicative overshoot or reciprocal undershoot past which
      a breach classifies as `blatant_defect`.
    is_physical_invariant: When True, forces `blatant_defect` regardless of
      margin ratio.
    measured_round: Optional decimal places passed to `round()` for
      `evidence['measured']`; `None` preserves `measured` unrounded or `None`.
    threshold_round: Optional decimal places passed to `round()` for
      `evidence['threshold']`; `None` preserves `threshold` unrounded or `None`.
    assumption_key: Key in the parent report's `assumptions` map.
    assumption_source: Provenance tag (`SOURCE_*`).
    interpretation_hint: Concise guidance helping callers decide next steps.

  Returns:
    Enriched finding dictionary with `failure_class`, `evidence`, and optional
    `interpretation_hint`.
  """
  f_cls, m_ratio = classify_threshold_breach(
      measured,
      threshold,
      direction=direction,
      borderline_pct=borderline_pct,
      blatant_factor=blatant_factor,
      is_physical_invariant=is_physical_invariant,
  )
  ev_measured = (
      round(measured, measured_round)
      if measured is not None and measured_round is not None
      else measured
  )
  ev_threshold = (
      round(threshold, threshold_round)
      if threshold is not None and threshold_round is not None
      else threshold
  )
  return contextualize_finding(
      finding,
      failure_class=f_cls,
      measured=ev_measured,
      threshold=ev_threshold,
      direction=direction,
      unit=unit,
      margin_ratio=m_ratio,
      assumption_key=assumption_key,
      assumption_source=assumption_source,
      interpretation_hint=interpretation_hint,
  )


def summarize_failure_context(
    findings: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
  """Aggregates per-finding classifications into a top-level triage summary.

  Args:
    findings: Sequence of finding dicts (enriched or unenriched).

  Returns:
    JSON-serializable summary dict distinguishing blatant defects from
    borderline/nuanced or contextual findings.
  """
  counts: dict[str, int] = {cls: 0 for cls in ALL_FAILURE_CLASSES}
  for item in findings:
    cls = str(item.get("failure_class") or "")
    if cls in counts:
      counts[cls] += 1
    elif str(item.get("severity") or "").lower() == "error":
      counts[FAILURE_HEURISTIC] += 1
    else:
      counts[FAILURE_CONTEXTUAL] += 1

  total = sum(counts.values())
  has_blatant = counts[FAILURE_BLATANT] > 0
  has_heuristic = counts[FAILURE_HEURISTIC] > 0
  has_only_nuanced = (
      total > 0
      and not has_blatant
      and not has_heuristic
      and (counts[FAILURE_BORDERLINE] + counts[FAILURE_CONTEXTUAL]) > 0
  )

  if total == 0:
    guidance = "All executed checks passed with no findings."
  elif has_blatant:
    guidance = (
        f"{counts[FAILURE_BLATANT]} blatant physical/topological defect(s)"
        " detected—fix the underlying geometry, setup, or solver error before"
        " relaxing any heuristic thresholds."
    )
  elif has_only_nuanced:
    guidance = (
        "No blatant physical defects; findings are borderline or contextual"
        " tradeoffs. Inspect `evidence` (`measured` vs `threshold`) and"
        " `assumptions` against the true engineering spec before making"
        " invasive geometry changes."
    )
  else:
    guidance = (
        f"{counts[FAILURE_HEURISTIC]} heuristic/process rule violation(s)"
        " detected without blatant physical failure. Fix the geometry for"
        " standard manufacturing, or override the relevant assumption if using"
        " specialized tooling/processes."
    )

  return {
      "has_blatant_defects": has_blatant,
      "has_only_nuanced_or_contextual": has_only_nuanced,
      "counts_by_class": counts,
      "triage_guidance": guidance,
  }


def _build_default_catalog() -> dict[str, dict[str, Any]]:
  """Builds the canonical assumptions catalog across all GemCAD checkers."""
  return {
      "step_brep": {
          "purpose": (
              "Neutral STEP B-Rep topology validity, solid-to-solid"
              " interference, enclosure containment, and connectivity audit."
          ),
          "assumptions": {
              "contact_tolerance_mm3": assumption(
                  name="contact_tolerance_mm3",
                  value=0.0,
                  default=0.0,
                  unit="mm3",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Zero-overlap mechanical assemblies where touching faces"
                      " share zero volume."
                  ),
                  how_to_override=(
                      "gemcad_check_step(..., contact_tolerance_mm3=...) or"
                      " assumptions_json['contact_tolerance_mm3']"
                  ),
                  when_to_change=(
                      "Raise to 0.01-0.5 mm^3 for coarse STEP/fillet seams"
                      " with tiny tangent slivers, or declare intentional"
                      " press-fits/threads via `declared_interferences_json`."
                  ),
              ),
              "mechanically_connected": assumption(
                  name="mechanically_connected",
                  value=True,
                  default=True,
                  unit="bool",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Single cohesive assembled mechanism where every solid"
                      " contacts at least one neighbor."
                  ),
                  how_to_override=(
                      "Contextual check (warning); ignore on intentional"
                      " air-gap/exploded assemblies."
                  ),
                  when_to_change=(
                      "Expected to report >1 component on exploded views,"
                      " air-gapped motor rotors/stators, magnetic couplings,"
                      " or multi-part fabrication kits."
                  ),
              ),
          },
      },
      "dfm": {
          "purpose": (
              "Process-aware wall-thickness, overhang, sharp-sliver, and"
              " sheet-metal uniform-gauge manufacturability checks."
          ),
          "assumptions": {
              "process": assumption(
                  name="process",
                  value="general",
                  default="general",
                  unit="",
                  source=SOURCE_UNSET,
                  intended_use=(
                      "Measurement-only default so non-3D-printed parts are"
                      " never judged against arbitrary FDM cutoffs."
                  ),
                  how_to_override="gemcad_check_step(..., process='cnc'|...)",
                  when_to_change=(
                      "Pass the true process ('cnc', 'sheet_metal',"
                      " 'injection_molding', 'die_casting', 'casting',"
                      " 'extrusion', 'fdm', 'sla', 'sls', 'mjf') when known."
                  ),
              ),
              "min_wall_mm": assumption(
                  name="min_wall_mm",
                  value=None,
                  default=None,
                  unit="mm",
                  source=SOURCE_UNSET,
                  intended_use=(
                      "Unset in 'general' mode; process profiles supply"
                      " shop-floor heuristics (e.g. 0.8 mm CNC metal, 1.2 mm"
                      " CNC plastic/FDM, 0.8 mm injection molding/sheet metal)."
                  ),
                  how_to_override=(
                      "gemcad_check_step(..., min_wall_mm=...) or"
                      " assumptions_json['min_wall_mm']"
                  ),
                  when_to_change=(
                      "Always override with the drawing/supplier minimum wall"
                      " (e.g. 0.4-0.5 mm for micro-molding/thin sheet metal,"
                      " 2.5-3.0 mm for sand casting)."
                  ),
              ),
              "max_wall_mm": assumption(
                  name="max_wall_mm",
                  value=None,
                  default=None,
                  unit="mm",
                  source=SOURCE_UNSET,
                  intended_use=(
                      "Caps thick sections on processes prone to sink/voids or"
                      " bending limits (e.g. 4.5 mm injection molding, 6.0 mm"
                      " sheet metal)."
                  ),
                  how_to_override=(
                      "gemcad_check_step(..., max_wall_mm=...) or"
                      " assumptions_json['max_wall_mm']"
                  ),
                  when_to_change=(
                      "Adjust to resin/alloy supplier guidelines or heavy-plate"
                      " press-brake capacity."
                  ),
              ),
              "max_overhang_deg": assumption(
                  name="max_overhang_deg",
                  value=45.0,
                  default=45.0,
                  unit="deg",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Self-supporting overhang angle from vertical for"
                      " unassisted FDM/SLA bed printing (active only for"
                      " bed-printed processes or explicit override)."
                  ),
                  how_to_override=(
                      "gemcad_check_step(..., max_overhang_deg=...) or"
                      " assumptions_json['max_overhang_deg']"
                  ),
                  when_to_change=(
                      "Raise to 55-60 deg for tuned cooling/PLA or soluble"
                      " supports; lower to 35-40 deg for PETG/ABS/heavy"
                      " overhangs; omit for CNC/SLS/MJF."
                  ),
              ),
              "max_overhang_fraction": assumption(
                  name="max_overhang_fraction",
                  value=0.05,
                  default=0.05,
                  unit="ratio",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Permits up to 5% downward-facing unsupported area"
                      " (small chamfers/bridges) before flagging bed prints."
                  ),
                  how_to_override="assumptions_json['max_overhang_fraction']",
                  when_to_change=(
                      "Raise to 0.15-0.30 if support structures are planned;"
                      " lower to 0.01-0.02 for support-free production parts."
                  ),
              ),
              "min_wedge_angle_deg": assumption(
                  name="min_wedge_angle_deg",
                  value=35.0,
                  default=35.0,
                  unit="deg",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Flags fragile knife-edge convex wedges on additive"
                      " parts (gated to fdm/sla/sls/mjf unless explicitly"
                      " requested)."
                  ),
                  how_to_override="assumptions_json['min_wedge_angle_deg']",
                  when_to_change=(
                      "Lower or skip for intentional cutting edges, aerodynamic"
                      " trailing edges, or machined chamfers."
                  ),
              ),
              "sheet_metal_max_gauge_spread": assumption(
                  name="sheet_metal_max_gauge_spread",
                  value=0.15,
                  default=0.15,
                  unit="ratio",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Requires uniform sheet thickness within +-15% IQR/median"
                      " for stamped/bent sheet metal."
                  ),
                  how_to_override=(
                      "assumptions_json['sheet_metal_max_gauge_spread']"
                  ),
                  when_to_change=(
                      "Raise to 0.25-0.35 on parts with heavy coining, ribs,"
                      " PEM studs, or variable-thickness flanges."
                  ),
              ),
              "wall_samples": assumption(
                  name="wall_samples",
                  value=400,
                  default=400,
                  unit="count",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Monte Carlo inward ray samples per solid for fast"
                      " wall-thickness estimation."
                  ),
                  how_to_override="assumptions_json['wall_samples']",
                  when_to_change=(
                      "Increase to 800-1500 when auditing small localized ribs"
                      " or borderline thin walls."
                  ),
              ),
              "nozzle_width_mm": assumption(
                  name="nozzle_width_mm",
                  value=None,
                  default=None,
                  unit="mm",
                  source=SOURCE_UNSET,
                  intended_use=(
                      "Opt-in FDM nozzle diameter; derives 3x nozzle_width_mm"
                      " minimum wall when process='fdm' and min_wall_mm is"
                      " unset."
                  ),
                  how_to_override="assumptions_json['nozzle_width_mm']",
                  when_to_change=(
                      "Set to the printer nozzle diameter (e.g. 0.4, 0.6, or"
                      " 0.8 mm) on FDM parts."
                  ),
              ),
              "declared_support_zones": assumption(
                  name="declared_support_zones",
                  value=None,
                  default=None,
                  unit="aabb_list",
                  source=SOURCE_UNSET,
                  intended_use=(
                      "Optional list of {'bbox_mm': [x0, y0, z0, x1, y1, z1]}"
                      " regions exempted from unsupported overhang checks."
                  ),
                  how_to_override="assumptions_json['declared_support_zones']",
                  when_to_change=(
                      "Declare planned sacrificial/soluble support zones on"
                      " bed-printed parts."
                  ),
              ),
          },
      },
      "fasteners": {
          "purpose": (
              "Fastener origin seating, source-to-target mating gap, and"
              " coaxial driver/tool access clearance checks."
          ),
          "assumptions": {
              "mating_gap_mm": assumption(
                  name="mating_gap_mm",
                  value=0.5,
                  default=0.5,
                  unit="mm",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Maximum air gap between clamped source and target faces"
                      " on standard flush bolted joints."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['mating_gap_mm'] or"
                      " assumptions_json['mating_gap_mm']"
                  ),
                  when_to_change=(
                      "Tighten to 0.05-0.15 mm for precision CNC/dowel joints;"
                      " raise to 1.0-3.0 mm when gaskets, O-rings, washers, or"
                      " rubber isolators occupy the gap."
                  ),
              ),
              "driver_dia_mm": assumption(
                  name="driver_dia_mm",
                  value="round(max(2.5, 2.4 * nominal_dia_mm), 2) or 8.0",
                  default=8.0,
                  unit="mm",
                  source=SOURCE_DERIVED,
                  intended_use=(
                      "Swept cylindrical screwdriver/hex-bit envelope scaled"
                      " from nominal thread diameter (default 8 mm if unset)."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['driver_dia_mm'] or"
                      " assumptions_json['driver_dia_mm']"
                  ),
                  when_to_change=(
                      "Set to actual socket OD (e.g. 10-16 mm for M6/M8 sockets"
                      " or torque-wrench nose) or narrow 3-4 mm for M1.6/M2"
                      " precision drivers."
                  ),
              ),
              "driver_length_mm": assumption(
                  name="driver_length_mm",
                  value=60.0,
                  default=60.0,
                  unit="mm",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Coaxial clearance reach above fastener head for a"
                      " standard hand/power driver bit."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['driver_length_mm'] or"
                      " assumptions_json['driver_length_mm']"
                  ),
                  when_to_change=(
                      "Shorten to 15-25 mm for stubby/right-angle/L-key"
                      " assembly; lengthen for deep counterbores."
                  ),
              ),
              "source_flange_clearance_mm": assumption(
                  name="source_flange_clearance_mm",
                  value="min(15.0, max(3.0, 3.5 * nominal_dia_mm)) or 15.0",
                  default=15.0,
                  unit="mm",
                  source=SOURCE_DERIVED,
                  intended_use=(
                      "Axial standoff above the fastener origin before the"
                      " source part itself is checked for self-overhang"
                      " obstruction."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['source_flange_clearance_mm'] or"
                      " assumptions_json['source_flange_clearance_mm']"
                  ),
                  when_to_change=(
                      "Reduce on compact thin-wall brackets where overhanging"
                      " ribs sit 4-10 mm above the screw head; raise for deep"
                      " counterbored bosses."
                  ),
              ),
              "target_entry_clearance_mm": assumption(
                  name="target_entry_clearance_mm",
                  value=1.5,
                  default=1.5,
                  unit="mm",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Axial margin past the fastener origin before sweeping"
                      " target/other parts for driver collisions."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['target_entry_clearance_mm'] or"
                      " assumptions_json['target_entry_clearance_mm']"
                  ),
                  when_to_change=(
                      "Lower to 0.3-0.8 mm for flush countersunk/micro screws;"
                      " raise for tall socket-head cap screws."
                  ),
              ),
              "min_head_radial_clearance_mm": assumption(
                  name="min_head_radial_clearance_mm",
                  value=0.5,
                  default=0.5,
                  unit="mm",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Minimum radial clearance around screw heads when"
                      " head_dia_mm/head_height_mm or head_wall_clearance_mm"
                      " is supplied."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['min_head_radial_clearance_mm'] or"
                      " assumptions_json['min_head_radial_clearance_mm']"
                  ),
                  when_to_change=(
                      "Raise for hex sockets or external-drive wrenches."
                  ),
              ),
              "min_engagement_factor": assumption(
                  name="min_engagement_factor",
                  value=1.2,
                  default=1.2,
                  unit="factor",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Minimum thread engagement multiple of nominal_dia_mm"
                      " when thread_engagement_mm or shank_length_mm +"
                      " clamped_stack_mm is supplied."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['min_engagement_factor'] or"
                      " assumptions_json['min_engagement_factor']"
                  ),
                  when_to_change=(
                      "Raise to 1.5-2.0xD in soft aluminum/plastic direct"
                      " threads."
                  ),
              ),
              "min_bottoming_margin_mm": assumption(
                  name="min_bottoming_margin_mm",
                  value=1.0,
                  default=1.0,
                  unit="mm",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Minimum screw-tip clearance above a blind-hole floor"
                      " when blind_hole_depth_mm is supplied."
                  ),
                  how_to_override=(
                      "fasteners_json[i]['min_bottoming_margin_mm'] or"
                      " assumptions_json['min_bottoming_margin_mm']"
                  ),
                  when_to_change="Raise for chip-clearance blind tapped holes.",
              ),
          },
      },
      "fea_trust": {
          "purpose": (
              "Solver-agnostic numerical verification of FEA equilibrium,"
              " mesh convergence, BC singularity, and material allowables."
          ),
          "assumptions": {
              "force_tol_pct": assumption(
                  name="force_tol_pct",
                  value=0.1,
                  default=0.1,
                  unit="pct",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Static global force equilibrium |F_applied + F_rxn| /"
                      " |F_applied| <= 0.1% for well-posed linear statics."
                  ),
                  how_to_override=(
                      "evaluate_fea_trust(..., force_equilibrium_tol_pct=...)"
                      " (Python API only; not exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Relax to 0.5-2.0% for nonlinear contact/friction or"
                      " inertial relief solves where residual tolerances are"
                      " looser."
                  ),
              ),
              "moment_tol_pct": assumption(
                  name="moment_tol_pct",
                  value=1.0,
                  default=1.0,
                  unit="pct",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Global moment balance <= 1.0% for linear statics."
                  ),
                  how_to_override=(
                      "evaluate_fea_trust(..., moment_equilibrium_tol_pct=...)"
                      " (Python API only; not exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Relax to 2-5% on large-deformation or frictional contact"
                      " assemblies."
                  ),
              ),
              "disp_tol_pct": assumption(
                  name="disp_tol_pct",
                  value=2.0,
                  default=2.0,
                  unit="pct",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "h-refinement displacement drift <= 2% between coarse and"
                      " fine meshes."
                  ),
                  how_to_override=(
                      "evaluate_fea_trust(..., disp_convergence_tol_pct=...)"
                      " (Python API only; not exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Tighten to 0.5-1% for optical/precision stiffness;"
                      " relax to 5% for rapid conceptual screening."
                  ),
              ),
              "stress_tol_pct": assumption(
                  name="stress_tol_pct",
                  value=5.0,
                  default=5.0,
                  unit="pct",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "h-refinement peak von Mises stress drift <= 5%."
                  ),
                  how_to_override=(
                      "evaluate_fea_trust(..., stress_convergence_tol_pct=...)"
                      " (Python API only; not exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Relax to 10% for preliminary sizing or probe nominal"
                      " stress away from sharp fillet/BC corners."
                  ),
              ),
              "singularity_stress_drift_pct": assumption(
                  name="singularity_stress_drift_pct",
                  value=20.0,
                  default=20.0,
                  unit="pct",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Flags probable mathematical stress singularity when"
                      " displacement converges while peak stress jumps >20%."
                  ),
                  how_to_override=(
                      "evaluate_fea_trust(...,"
                      " singularity_stress_drift_pct=...) (Python API only; not"
                      " exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Interpret contextually: add realistic fillet radii or"
                      " evaluate stress 1-2 elements away from fixed BCs."
                  ),
              ),
              "sf_yield_min": assumption(
                  name="sf_yield_min",
                  value=None,
                  default=None,
                  unit="factor",
                  source=SOURCE_UNSET,
                  intended_use=(
                      "Unset by default: only flags physical yielding (SF <"
                      " 1.0) so aerospace/robotics/consumer designs are never"
                      " judged against an arbitrary FoS."
                  ),
                  how_to_override=(
                      "evaluate_fea_trust(..., sf_yield_min=...) (Python API"
                      " only; not exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Set explicitly to the project's required FoS (e.g. 1.25"
                      " aerospace yield, 1.5-2.0 robotics/industrial, 3.0+"
                      " safety-critical lifting)."
                  ),
              ),
          },
      },
      "change_footprint": {
          "purpose": (
              "Cross-suite revision-to-revision body move/reshape and"
              " feature-tree regression detection in `model_db`."
          ),
          "assumptions": {
              "shape_tolerance_pct": assumption(
                  name="shape_tolerance_pct",
                  value=0.01,
                  default=0.01,
                  unit="pct",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Relative tolerance (0.01%) on volume/area/extents to"
                      " distinguish true reshapes from floating-point jitter."
                  ),
                  how_to_override=(
                      "compute_change_footprint(..., shape_tolerance_pct=...)"
                      " or model_db.diff_last_revision(...,"
                      " shape_tolerance_pct=...) (Python API only; not exposed"
                      " on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Raise to 0.1-0.5% for tessellated/STL meshes or"
                      " multi-CAD STEP round-trips with coarse chordal error."
                  ),
              ),
              "position_tolerance_mm": assumption(
                  name="position_tolerance_mm",
                  value=0.01,
                  default=0.01,
                  unit="mm",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Centroid/bbox shift tolerance (0.01 mm) separating"
                      " rigid-body moves from numeric noise."
                  ),
                  how_to_override=(
                      "compute_change_footprint(..., position_tolerance_mm=...)"
                      " or model_db.diff_last_revision(...,"
                      " position_tolerance_mm=...) (Python API only; not"
                      " exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Tighten to 0.001 mm for optical assemblies; relax to"
                      " 0.05-0.2 mm for large weldments or mesh exports."
                  ),
              ),
          },
      },
      "visual_diff": {
          "purpose": (
              "OpenCASCADE 3-way B-Rep boolean delta (added / removed /"
              " unchanged) between baseline and updated STEP revisions."
          ),
          "assumptions": {
              "min_significant_volume_mm3": assumption(
                  name="min_significant_volume_mm3",
                  value=0.01,
                  default=0.01,
                  unit="mm3",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Ignores sub-0.01 mm^3 boolean sliver noise when deciding"
                      " `has_diff`."
                  ),
                  how_to_override=(
                      "run_step_visual_diff(...,"
                      " min_significant_volume_mm3=...) or"
                      " assumptions_json['min_significant_volume_mm3']"
                  ),
                  when_to_change=(
                      "Lower to 1e-4 mm^3 for micro-parts/watchmaking; raise to"
                      " 0.5-5.0 mm^3 for large enclosures/chassis."
                  ),
              ),
              "deflection_mm": assumption(
                  name="deflection_mm",
                  value=0.2,
                  default=0.2,
                  unit="mm",
                  source=SOURCE_DEFAULT,
                  intended_use=(
                      "Linear tessellation chordal deflection for 3-way `.glb`"
                      " compare overlays."
                  ),
                  how_to_override=(
                      "run_step_visual_diff(..., deflection_mm=...) (Python"
                      " API only; not exposed on MCP tool schema)"
                  ),
                  when_to_change=(
                      "Tighten to 0.02-0.05 mm for tiny features; relax to"
                      " 0.5-1.0 mm on meter-scale assemblies."
                  ),
              ),
          },
      },
  }


def describe_checker_assumptions(checker: str = "all") -> dict[str, Any]:
  """Returns the self-describing assumptions API for one or all checkers.

  Args:
    checker: `'all'` or one of `'step_brep'`, `'dfm'`, `'fasteners'`,
      `'fea_trust'`, `'change_footprint'`, `'visual_diff'`.

  Returns:
    JSON-serializable dictionary listing each checker's purpose, key math
    assumptions, recommended defaults, override knobs, and failure-triage tiers.

  Raises:
    ValueError: If `checker` is not `'all'` or a known checker key.
  """
  catalog = _build_default_catalog()
  key = str(checker or "all").strip().lower()
  if key == "all":
    selected = catalog
  elif key in catalog:
    selected = {key: catalog[key]}
  else:
    raise ValueError(
        f"Unknown checker {checker!r}; expected 'all' or one of:"
        f" {sorted(catalog)}."
    )
  return {
      "schema": CONTRACT_SCHEMA,
      "checker": key,
      "failure_classes": {
          FAILURE_BLATANT: (
              "Clear physical, topological, or catastrophic defect—fix the"
              " model, setup, or solver rather than loosening thresholds."
          ),
          FAILURE_HEURISTIC: (
              "Substantially beyond a standard process/design heuristic—fix"
              " unless using specialized tooling/processes."
          ),
          FAILURE_BORDERLINE: (
              "Within a narrow margin of a heuristic/tolerance cutoff—inspect"
              " measured vs threshold against real specs before invasive edits."
          ),
          FAILURE_CONTEXTUAL: (
              "Geometry alone cannot separate defect from intent (e.g. air-gap"
              " assembly, open reference surface, sharp-corner singularity)."
          ),
      },
      "checkers": selected,
  }
