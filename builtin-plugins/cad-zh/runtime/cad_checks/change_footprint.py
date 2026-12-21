"""Revision-to-revision CAD change footprint and feature-loss classification.

Compares two snapshots of CAD bodies and feature trees across any CAD suite
(SOLIDWORKS, Siemens NX, PTC Creo, Onshape, Autodesk, CATIA, or Open-Source
STEP), separating rigid-body moves from geometric reshapes and catching
dropped or newly suppressed features.

Key concepts:
  - A body signature uses rigid-motion invariants (volume, surface area,
    face/edge counts, sorted extents or principal inertia moments) alongside
    centroid and bounding box. That distinguishes a rigid move from a reshape.
  - Passive snapshot diffing (`declared_scope=None`) returns a factual advisory
    diff with zero unsolicited gate failures.
  - Opt-in scope auditing (`declared_scope=[...]`) additionally flags
    out-of-scope collateral edits (`SCOPE-COLLATERAL-*`) and untouched targets
    (`SCOPE-TARGET-UNCHANGED`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import math
from typing import Any

from cad_checks import checker_contract

SCHEMA = "gemcad.change.footprint/v1"

SHAPE_TOLERANCE_PCT = 0.01
POSITION_TOLERANCE_MM = 0.01
REPORT_PRECISION = 4

STATE_UNCHANGED = "unchanged"
STATE_MOVED = "moved"
STATE_RESHAPED = "reshaped"
STATE_ADDED = "added"
STATE_REMOVED = "removed"

CHANGED_STATES: frozenset[str] = frozenset({
    STATE_MOVED,
    STATE_RESHAPED,
    STATE_ADDED,
    STATE_REMOVED,
})

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_ADVISORY = "advisory"
VERDICT_NO_BASELINE = "no_baseline"

CODE_COLLATERAL_RESHAPE = "SCOPE-COLLATERAL-RESHAPE"
CODE_COLLATERAL_MOVE = "SCOPE-COLLATERAL-MOVE"
CODE_PART_ADDED = "SCOPE-PART-ADDED"
CODE_PART_REMOVED = "SCOPE-PART-REMOVED"
CODE_TARGET_UNCHANGED = "SCOPE-TARGET-UNCHANGED"
CODE_FEATURE_LOST = "FEATURE-LOST"
CODE_FEATURE_SUPPRESSED = "FEATURE-SUPPRESSED"
CODE_FEATURE_ERROR = "FEATURE-ERROR-REGRESSION"

_CODE_BY_STATE: Mapping[str, str] = {
    STATE_RESHAPED: CODE_COLLATERAL_RESHAPE,
    STATE_MOVED: CODE_COLLATERAL_MOVE,
    STATE_ADDED: CODE_PART_ADDED,
    STATE_REMOVED: CODE_PART_REMOVED,
}

BodySignature = dict[str, Any]


def _round(value: float) -> float:
  return round(float(value), REPORT_PRECISION) + 0.0


_opt_float = checker_contract.opt_float


def _opt_int(value: Any) -> int | None:
  if value is None or isinstance(value, bool):
    return None
  try:
    return int(value)
  except (TypeError, ValueError):
    return None


def _relative_change_pct(before: float, after: float) -> float:
  if abs(before) <= 1e-12:
    return 0.0 if abs(after) <= 1e-12 else float("inf")
  return 100.0 * abs(after - before) / abs(before)


def _vec_dist(a: Sequence[float], b: Sequence[float]) -> float:
  return math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)))


def body_signature(
    *,
    volume_mm3: float | None = None,
    area_mm2: float | None = None,
    n_faces: int | None = None,
    n_edges: int | None = None,
    bbox_min: Sequence[float] | None = None,
    bbox_max: Sequence[float] | None = None,
    centroid: Sequence[float] | None = None,
    principal_moments: Sequence[float] | None = None,
) -> BodySignature:
  """Constructs a normalized body signature for revision comparison.

  Args:
    volume_mm3: Solid volume in mm^3 (optional if unavailable).
    area_mm2: Surface area in mm^2 (optional).
    n_faces: B-Rep face count (optional).
    n_edges: B-Rep edge count (optional).
    bbox_min: Minimum AABB corner `(xmin, ymin, zmin)` in mm (optional).
    bbox_max: Maximum AABB corner `(xmax, ymax, zmax)` in mm (optional).
    centroid: Center of mass `(x, y, z)` in mm (optional; defaults to AABB
      center when bbox is provided).
    principal_moments: Optional SO(3)-invariant principal inertia moments.

  Returns:
    Compact JSON-serializable signature dictionary.
  """
  sig: BodySignature = {}
  vol = _opt_float(volume_mm3)
  if vol is not None:
    sig["volume_mm3"] = _round(vol)
  area = _opt_float(area_mm2)
  if area is not None:
    sig["area_mm2"] = _round(area)
  nf = _opt_int(n_faces)
  if nf is not None:
    sig["n_faces"] = nf
  ne = _opt_int(n_edges)
  if ne is not None:
    sig["n_edges"] = ne

  if (
      bbox_min is not None
      and bbox_max is not None
      and len(bbox_min) >= 3
      and len(bbox_max) >= 3
  ):
    bmin = [float(bbox_min[0]), float(bbox_min[1]), float(bbox_min[2])]
    bmax = [float(bbox_max[0]), float(bbox_max[1]), float(bbox_max[2])]
    extents = sorted(abs(hi - lo) for lo, hi in zip(bmin, bmax))
    sig["extents_mm"] = [_round(e) for e in extents]
    sig["bbox_min"] = [_round(v) for v in bmin]
    sig["bbox_max"] = [_round(v) for v in bmax]
    if centroid is None:
      centroid = [0.5 * (lo + hi) for lo, hi in zip(bmin, bmax)]

  if centroid is not None and len(centroid) >= 3:
    sig["centroid"] = [
        _round(float(centroid[0])),
        _round(float(centroid[1])),
        _round(float(centroid[2])),
    ]

  if principal_moments is not None and len(principal_moments) == 3:
    sig["principal_moments"] = sorted(
        _round(abs(float(m))) for m in principal_moments
    )
  return sig


def signature_from_body_row(row: Mapping[str, Any]) -> BodySignature:
  """Converts a `model_db.bodies` row dict into a `BodySignature`."""
  lo_x = _opt_float(row.get("min_x"))
  lo_y = _opt_float(row.get("min_y"))
  lo_z = _opt_float(row.get("min_z"))
  hi_x = _opt_float(row.get("max_x"))
  hi_y = _opt_float(row.get("max_y"))
  hi_z = _opt_float(row.get("max_z"))
  bbox_min = (
      (lo_x, lo_y, lo_z)
      if lo_x is not None and lo_y is not None and lo_z is not None
      else None
  )
  bbox_max = (
      (hi_x, hi_y, hi_z)
      if hi_x is not None and hi_y is not None and hi_z is not None
      else None
  )
  cx = _opt_float(row.get("centroid_x"))
  cy = _opt_float(row.get("centroid_y"))
  cz = _opt_float(row.get("centroid_z"))
  centroid = (
      (cx, cy, cz)
      if cx is not None and cy is not None and cz is not None
      else None
  )
  return body_signature(
      volume_mm3=_opt_float(row.get("volume_mm3")),
      area_mm2=_opt_float(row.get("area_mm2")),
      n_faces=_opt_int(row.get("face_count", row.get("n_faces"))),
      n_edges=_opt_int(row.get("edge_count", row.get("n_edges"))),
      bbox_min=bbox_min,
      bbox_max=bbox_max,
      centroid=centroid,
      principal_moments=row.get("principal_moments"),
  )


def _list_field_changed(
    old: Sequence[float], new: Sequence[float], tol_pct: float
) -> bool:
  if len(old) != len(new):
    return True
  max_scale = max(
      (max(abs(float(o)), abs(float(n))) for o, n in zip(old, new)),
      default=0.0,
  )
  for o_val, n_val in zip(old, new):
    fo = float(o_val)
    fn = float(n_val)
    if max(abs(fo), abs(fn)) <= max(1e-6, max_scale * 1e-6):
      continue
    if _relative_change_pct(fo, fn) > tol_pct:
      return True
  return False


def _same_shape(
    before: BodySignature, after: BodySignature, tol_pct: float
) -> tuple[bool, dict[str, Any]]:
  """Checks rigid-motion-invariant fields shared by both signatures."""
  diffs: dict[str, Any] = {}
  use_principal = isinstance(before.get("principal_moments"), list) and (
      isinstance(after.get("principal_moments"), list)
  )
  fields = (
      ("volume_mm3", "area_mm2", "n_faces", "n_edges", "principal_moments")
      if use_principal
      else ("volume_mm3", "area_mm2", "n_faces", "n_edges", "extents_mm")
  )
  compared_fields = 0
  for field in fields:
    old = before.get(field)
    new = after.get(field)
    if old is None and new is None:
      continue
    if old is None or new is None:
      diffs[field] = {"before": old, "after": new}
      continue
    compared_fields += 1
    if field in ("n_faces", "n_edges"):
      if int(old) != int(new):
        diffs[field] = {"before": int(old), "after": int(new)}
    elif isinstance(old, (int, float)) and isinstance(new, (int, float)):
      pct = _relative_change_pct(float(old), float(new))
      if pct > tol_pct:
        diffs[field] = {
            "before": _round(float(old)),
            "after": _round(float(new)),
            "change_pct": _round(pct),
        }
    elif isinstance(old, list) and isinstance(new, list):
      if _list_field_changed(old, new, tol_pct):
        diffs[field] = {"before": old, "after": new}
  return (not diffs), diffs


def classify_part(
    part_name: str,
    before: BodySignature | None,
    after: BodySignature | None,
    *,
    shape_tolerance_pct: float = SHAPE_TOLERANCE_PCT,
    position_tolerance_mm: float = POSITION_TOLERANCE_MM,
) -> dict[str, Any]:
  """Classifies one body/part across two revisions.

  Args:
    part_name: Body or component identifier.
    before: Baseline signature, or None if newly added.
    after: Current signature, or None if removed.
    shape_tolerance_pct: Relative tolerance for continuous invariants (%).
    position_tolerance_mm: Centroid/bbox shift tolerance before classifying as
      moved (mm).

  Returns:
    Part classification entry dict.

  Raises:
    ValueError: If both `before` and `after` are None.
  """
  if before is None and after is None:
    raise ValueError(f"Part {part_name!r} is missing from both revisions.")
  if before is None:
    return {"part_name": part_name, "state": STATE_ADDED}
  if after is None:
    return {"part_name": part_name, "state": STATE_REMOVED}

  same, diffs = _same_shape(before, after, shape_tolerance_pct)
  if not same:
    return {
        "part_name": part_name,
        "state": STATE_RESHAPED,
        "differences": diffs,
    }

  centroid_before = before.get("centroid")
  centroid_after = after.get("centroid")
  centroid_shift = (
      _vec_dist(centroid_before, centroid_after)
      if isinstance(centroid_before, list) and isinstance(centroid_after, list)
      else 0.0
  )

  b_min = before.get("bbox_min")
  a_min = after.get("bbox_min")
  b_max = before.get("bbox_max")
  a_max = after.get("bbox_max")
  has_bbox = (
      isinstance(b_min, list)
      and isinstance(a_min, list)
      and isinstance(b_max, list)
      and isinstance(a_max, list)
      and len(b_min) == 3
      and len(a_min) == 3
      and len(b_max) == 3
      and len(a_max) == 3
  )
  bbox_shift = (
      max(_vec_dist(b_min, a_min), _vec_dist(b_max, a_max)) if has_bbox else 0.0
  )

  # Internal hole/pocket shift moves the centroid while leaving outer AABB fixed.
  # When rigid-body principal moments are present and already matched, a
  # centroid shift inside a symmetric AABB indicates a rigid flip/rotation
  # (e.g. 180 deg turn of a 1-hole plate), not an internal reshape.
  has_principal_moments = isinstance(
      before.get("principal_moments"), list
  ) and isinstance(after.get("principal_moments"), list)
  if (
      not has_principal_moments
      and centroid_shift > position_tolerance_mm
      and has_bbox
      and bbox_shift <= position_tolerance_mm
  ):
    return {
        "part_name": part_name,
        "state": STATE_RESHAPED,
        "differences": {
            "internal_centroid_shift_mm": {
                "before": centroid_before,
                "after": centroid_after,
                "shift_mm": _round(centroid_shift),
            }
        },
    }

  moved = max(centroid_shift, bbox_shift)
  if moved > position_tolerance_mm:
    return {
        "part_name": part_name,
        "state": STATE_MOVED,
        "displacement_mm": _round(moved),
        "from": centroid_before,
        "to": centroid_after,
    }
  return {"part_name": part_name, "state": STATE_UNCHANGED}


def compare_feature_trees(
    before_features: Sequence[Mapping[str, Any]],
    after_features: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
  """Compares CAD feature trees between revisions to detect feature loss."""

  def _feat_key(row: Mapping[str, Any]) -> str:
    return str(
        row.get("feat_id") or row.get("native_id") or row.get("name") or ""
    ).strip()

  def _is_err(status: str) -> bool:
    low = status.strip().lower()
    if not low or low in ("ok", "valid", "0", "none", "active"):
      return False
    return any(
        tok in low for tok in ("err", "fail", "warn", "broken", "invalid")
    )

  before_map: dict[str, Mapping[str, Any]] = {}
  for row in before_features:
    k = _feat_key(row)
    if k:
      before_map[k] = row
  after_map: dict[str, Mapping[str, Any]] = {}
  for row in after_features:
    k = _feat_key(row)
    if k:
      after_map[k] = row

  lost: list[dict[str, Any]] = []
  newly_suppressed: list[dict[str, Any]] = []
  error_regressions: list[dict[str, Any]] = []
  added: list[dict[str, Any]] = []

  for k in sorted(before_map):
    b_row = before_map[k]
    a_row = after_map.get(k)
    if a_row is None:
      lost.append({
          "feat_id": k,
          "name": str(b_row.get("name") or k),
          "feat_type": str(b_row.get("feat_type") or ""),
      })
      continue
    if not bool(b_row.get("suppressed")) and bool(a_row.get("suppressed")):
      newly_suppressed.append({
          "feat_id": k,
          "name": str(a_row.get("name") or k),
          "feat_type": str(a_row.get("feat_type") or ""),
      })
    b_err = str(b_row.get("error_status") or "")
    a_err = str(a_row.get("error_status") or "")
    if not _is_err(b_err) and _is_err(a_err):
      error_regressions.append({
          "feat_id": k,
          "name": str(a_row.get("name") or k),
          "error_status": a_err,
      })

  for k in sorted(after_map):
    if k not in before_map:
      a_row = after_map[k]
      added.append({
          "feat_id": k,
          "name": str(a_row.get("name") or k),
          "feat_type": str(a_row.get("feat_type") or ""),
      })

  return {
      "before_count": len(before_map),
      "after_count": len(after_map),
      "lost": lost,
      "newly_suppressed": newly_suppressed,
      "error_regressions": error_regressions,
      "added": added,
  }


def compute_change_footprint(
    before_bodies: Mapping[str, BodySignature],
    after_bodies: Mapping[str, BodySignature],
    *,
    before_features: Sequence[Mapping[str, Any]] = (),
    after_features: Sequence[Mapping[str, Any]] = (),
    declared_scope: Iterable[str] | None = None,
    shape_tolerance_pct: float = SHAPE_TOLERANCE_PCT,
    position_tolerance_mm: float = POSITION_TOLERANCE_MM,
) -> dict[str, Any]:
  """Computes a structured body + feature revision diff report.

  Args:
    before_bodies: Mapping of body/part name to baseline `BodySignature`.
    after_bodies: Mapping of body/part name to current `BodySignature`.
    before_features: Optional baseline feature-tree rows.
    after_features: Optional current feature-tree rows.
    declared_scope: Optional iterable of part names expected to change. When
      `None`, returns an advisory diff without scope-violation findings.
    shape_tolerance_pct: Relative tolerance for continuous invariants (%).
    position_tolerance_mm: Centroid/bbox shift tolerance (mm).

  Returns:
    Structured JSON-serializable change-footprint dictionary.
  """
  if not before_bodies and not before_features:
    return {
        "schema": SCHEMA,
        "verdict": VERDICT_NO_BASELINE,
        "declared_scope": (
            sorted(set(declared_scope)) if declared_scope is not None else None
        ),
        "summary": {
            "total_parts": len(after_bodies),
            "unchanged": 0,
            "moved": 0,
            "reshaped": 0,
            "added": len(after_bodies),
            "removed": 0,
            "features_lost": 0,
            "features_newly_suppressed": 0,
        },
        "parts": [],
        "feature_diff": compare_feature_trees((), after_features),
        "findings": [],
    }

  all_names = sorted(set(before_bodies) | set(after_bodies))
  declared: set[str] | None = (
      set(declared_scope) if declared_scope is not None else None
  )

  entries: list[dict[str, Any]] = []
  state_counts = {
      STATE_UNCHANGED: 0,
      STATE_MOVED: 0,
      STATE_RESHAPED: 0,
      STATE_ADDED: 0,
      STATE_REMOVED: 0,
  }
  for name in all_names:
    entry = classify_part(
        name,
        before_bodies.get(name),
        after_bodies.get(name),
        shape_tolerance_pct=shape_tolerance_pct,
        position_tolerance_mm=position_tolerance_mm,
    )
    if declared is not None:
      entry["in_scope"] = name in declared
    state_counts[entry["state"]] += 1
    entries.append(entry)

  feature_diff = compare_feature_trees(before_features, after_features)
  findings: list[dict[str, Any]] = []

  for lost in feature_diff["lost"]:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "code": CODE_FEATURE_LOST,
                "severity": "warning",
                "feat_id": lost["feat_id"],
                "message": (
                    f"Feature {lost['name']!r}"
                    f" ({lost['feat_type'] or 'feature'}) disappeared from the"
                    " feature tree."
                ),
            },
            failure_class=checker_contract.FAILURE_CONTEXTUAL,
            direction="contextual",
            assumption_source=checker_contract.SOURCE_DEFAULT,
            interpretation_hint=(
                "Verify whether the feature was intentionally deleted/replaced"
                " during refactoring or dropped accidentally."
            ),
        )
    )
  for sup in feature_diff["newly_suppressed"]:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "code": CODE_FEATURE_SUPPRESSED,
                "severity": "warning",
                "feat_id": sup["feat_id"],
                "message": (
                    f"Feature {sup['name']!r} became suppressed compared to the"
                    " previous revision."
                ),
            },
            failure_class=checker_contract.FAILURE_CONTEXTUAL,
            direction="contextual",
            assumption_source=checker_contract.SOURCE_DEFAULT,
            interpretation_hint=(
                "Confirm whether suppression was intentional (e.g."
                " configuration switch) or an unintended side effect of an"
                " upstream edit."
            ),
        )
    )
  for reg in feature_diff["error_regressions"]:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "code": CODE_FEATURE_ERROR,
                "severity": "error",
                "feat_id": reg["feat_id"],
                "message": (
                    f"Feature {reg['name']!r} entered error state"
                    f" ({reg['error_status']})."
                ),
            },
            failure_class=checker_contract.FAILURE_BLATANT,
            direction="invariant",
            assumption_source=checker_contract.SOURCE_INVARIANT,
            interpretation_hint=(
                "Feature failed to rebuild in the CAD kernel—repair the broken"
                " reference, sketch, or fillet before proceeding."
            ),
        )
    )

  shape_tol_src = checker_contract.source_if_explicit(
      shape_tolerance_pct != SHAPE_TOLERANCE_PCT
  )
  pos_tol_src = checker_contract.source_if_explicit(
      position_tolerance_mm != POSITION_TOLERANCE_MM
  )

  scope_violations = 0
  if declared is not None:
    touched = {e["part_name"] for e in entries if e["state"] in CHANGED_STATES}
    for e in entries:
      if not e["in_scope"] and e["state"] in CHANGED_STATES:
        scope_violations += 1
        st = e["state"]
        base_finding = {
            "code": _CODE_BY_STATE[st],
            "severity": "error",
            "part_name": e["part_name"],
            "state": st,
            "message": (
                f"Part {e['part_name']!r} changed ({st}) outside"
                " declared scope."
            ),
        }
        if st == STATE_MOVED:
          findings.append(
              checker_contract.contextualize_threshold_finding(
                  base_finding,
                  measured=_opt_float(e.get("displacement_mm")),
                  threshold=position_tolerance_mm,
                  direction="max",
                  unit="mm",
                  borderline_pct=4.0,
                  blatant_factor=50.0,
                  assumption_key="position_tolerance_mm",
                  assumption_source=pos_tol_src,
                  interpretation_hint=(
                      "Tiny sub-0.05 mm shifts can be solver/mate jitter; large"
                      " shifts indicate an unintended mate propagation or"
                      " missing coupled-part scope declaration."
                  ),
              )
          )
        elif st == STATE_RESHAPED:
          diffs = (
              e.get("differences")
              if isinstance(e.get("differences"), Mapping)
              else {}
          )
          vol_diff = diffs.get("volume_mm3")
          area_diff = diffs.get("area_mm2")
          vol_pct = (
              _opt_float(vol_diff.get("change_pct"))
              if isinstance(vol_diff, Mapping)
              else None
          )
          area_pct = (
              _opt_float(area_diff.get("change_pct"))
              if isinstance(area_diff, Mapping)
              else None
          )
          pct_candidates = [
              abs(p) for p in (vol_pct, area_pct) if p is not None
          ]
          delta_pct = max(pct_candidates) if pct_candidates else None
          int_shift_diff = diffs.get("internal_centroid_shift_mm")
          int_shift_mm = (
              _opt_float(int_shift_diff.get("shift_mm"))
              if isinstance(int_shift_diff, Mapping)
              else None
          )
          if delta_pct is None and int_shift_mm is not None:
            findings.append(
                checker_contract.contextualize_threshold_finding(
                    base_finding,
                    measured=int_shift_mm,
                    threshold=position_tolerance_mm,
                    direction="max",
                    unit="mm",
                    borderline_pct=4.0,
                    blatant_factor=50.0,
                    measured_round=4,
                    assumption_key="position_tolerance_mm",
                    assumption_source=pos_tol_src,
                    interpretation_hint=(
                        "Internal centroid shifted while outer bounding box"
                        " stayed fixed (e.g. moved internal hole/pocket);"
                        " verify whether this part was meant to stay untouched."
                    ),
                )
            )
          else:
            findings.append(
                checker_contract.contextualize_threshold_finding(
                    base_finding,
                    measured=delta_pct,
                    threshold=shape_tolerance_pct,
                    direction="max",
                    unit="pct",
                    borderline_pct=9.0,
                    blatant_factor=100.0,
                    measured_round=4,
                    assumption_key="shape_tolerance_pct",
                    assumption_source=shape_tol_src,
                    interpretation_hint=(
                        "Sub-0.1% delta may be tessellation/STEP round-trip"
                        " noise; larger deltas indicate unintended geometry"
                        " coupling onto a non-target body."
                    ),
                )
            )
        else:
          findings.append(
              checker_contract.contextualize_finding(
                  base_finding,
                  failure_class=checker_contract.FAILURE_CONTEXTUAL,
                  direction="contextual",
                  assumption_source=checker_contract.SOURCE_DEFAULT,
                  interpretation_hint=(
                      "Check whether a body was unintentionally split/deleted"
                      " or intentionally added/removed outside"
                      " `declared_scope`."
                  ),
              )
          )
    for target in sorted(declared):
      if target not in touched and (
          target in before_bodies or target in after_bodies
      ):
        scope_violations += 1
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "code": CODE_TARGET_UNCHANGED,
                    "severity": "error",
                    "part_name": target,
                    "state": STATE_UNCHANGED,
                    "message": (
                        f"Declared target {target!r} remained unchanged between"
                        " revisions."
                    ),
                },
                failure_class=checker_contract.FAILURE_BLATANT,
                direction="invariant",
                assumption_source=checker_contract.SOURCE_INVARIANT,
                interpretation_hint=(
                    "The intended edit target did not change measurably—check"
                    " whether the CAD rebuild succeeded or the edit targeted"
                    " the wrong parameter/body."
                ),
            )
        )

  if declared is not None:
    has_err = scope_violations > 0 or bool(feature_diff["error_regressions"])
    verdict = VERDICT_FAIL if has_err else VERDICT_PASS
  elif feature_diff["error_regressions"]:
    verdict = VERDICT_FAIL
  else:
    verdict = VERDICT_ADVISORY

  assumptions = {
      "shape_tolerance_pct": checker_contract.assumption(
          name="shape_tolerance_pct",
          value=shape_tolerance_pct,
          default=SHAPE_TOLERANCE_PCT,
          unit="pct",
          source=shape_tol_src,
          intended_use=(
              "Relative volume/area tolerance separating reshape vs noise."
          ),
          how_to_override=(
              "compute_change_footprint(..., shape_tolerance_pct=...) or"
              " model_db.diff_last_revision(..., shape_tolerance_pct=...)"
          ),
          when_to_change=(
              "Raise to 0.1-0.5% for coarse tessellations or multi-CAD STEP"
              " round-trips."
          ),
      ),
      "position_tolerance_mm": checker_contract.assumption(
          name="position_tolerance_mm",
          value=position_tolerance_mm,
          default=POSITION_TOLERANCE_MM,
          unit="mm",
          source=pos_tol_src,
          intended_use=(
              "Centroid/bbox shift tolerance separating moves vs noise."
          ),
          how_to_override=(
              "compute_change_footprint(..., position_tolerance_mm=...) or"
              " model_db.diff_last_revision(..., position_tolerance_mm=...)"
          ),
          when_to_change=(
              "Tighten to 0.001 mm for optical benches; relax to 0.05-0.2 mm"
              " for weldments or coarse meshes."
          ),
      ),
  }

  return {
      "schema": SCHEMA,
      "verdict": verdict,
      "declared_scope": sorted(declared) if declared is not None else None,
      "summary": {
          "total_parts": len(entries),
          "unchanged": state_counts[STATE_UNCHANGED],
          "moved": state_counts[STATE_MOVED],
          "reshaped": state_counts[STATE_RESHAPED],
          "added": state_counts[STATE_ADDED],
          "removed": state_counts[STATE_REMOVED],
          "out_of_scope": scope_violations,
          "features_lost": len(feature_diff["lost"]),
          "features_newly_suppressed": len(feature_diff["newly_suppressed"]),
          "feature_error_regressions": len(feature_diff["error_regressions"]),
      },
      "assumptions": assumptions,
      "failure_context": checker_contract.summarize_failure_context(findings),
      "parts": entries,
      "feature_diff": feature_diff,
      "findings": findings,
  }
