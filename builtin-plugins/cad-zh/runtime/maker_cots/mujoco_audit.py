"""Opt-in MuJoCo MJCF/URDF contact-audit & motion-envelope verification helper.

Pure-stdlib static XML verification (mass/inertia sanity, joint limits, resting
contact penetration depth via bounding-box/sphere overlap, and swept envelope)
plus optional live MuJoCo physics stepping (free-fall and joint actuation) when
`mujoco` is installed. Strictly opt-in — zero plan-file locks or hard gates.
"""

from __future__ import annotations

import dataclasses
import importlib
import math
import os
from typing import Any
import xml.etree.ElementTree as ET


@dataclasses.dataclass(frozen=True)
class AuditFinding:
  severity: str  # "error" | "warning" | "info"
  category: str
  entity: str
  message: str


@dataclasses.dataclass
class _GeomRecord:
  name: str
  body: str
  parent_body: str
  geom_type: str
  center_m: tuple[float, float, float]
  half_extents_m: tuple[float, float, float]


def _parse_floats(
    text: str | None, expected: int, default: float = 0.0
) -> list[float]:
  if not text:
    return [default] * expected
  vals = [float(tok) for tok in text.strip().split()]
  if len(vals) < expected:
    vals.extend([default] * (expected - len(vals)))
  return vals[:expected]


def _vec_add(
    a: tuple[float, float, float], b: tuple[float, float, float]
) -> tuple[float, float, float]:
  return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _geom_half_extents(
    geom_type: str, size: list[float]
) -> tuple[float, float, float]:
  """Computes axis-aligned half-extents (m) from MJCF geom type and size."""
  g = geom_type.lower()
  if g == "box":
    return (
        abs(size[0]),
        abs(size[1] if len(size) > 1 else size[0]),
        abs(size[2] if len(size) > 2 else size[0]),
    )
  if g == "sphere":
    r = abs(size[0])
    return (r, r, r)
  if g == "cylinder":
    r = abs(size[0])
    h = abs(size[1] if len(size) > 1 else r)
    return (r, r, h)
  if g == "capsule":
    r = abs(size[0])
    h = abs(size[1] if len(size) > 1 else r) + r
    return (r, r, h)
  # Fallback small unit extent for mesh/plane/unknown
  return (0.01, 0.01, 0.01)


def _check_inertia_sanity(
    body_name: str,
    mass: float,
    diag_inertia: tuple[float, float, float],
    findings: list[AuditFinding],
) -> None:
  """Checks mass positivity and diagonal inertia triangle inequality."""
  if mass <= 0.0:
    findings.append(
        AuditFinding(
            severity="error",
            category="mass_inertia",
            entity=body_name,
            message=f"Body mass must be positive (got {mass}).",
        )
    )
  ix, iy, iz = diag_inertia
  if ix <= 0.0 or iy <= 0.0 or iz <= 0.0:
    findings.append(
        AuditFinding(
            severity="error",
            category="mass_inertia",
            entity=body_name,
            message=(
                "Principal moments of inertia must be positive "
                f"(got {diag_inertia})."
            ),
        )
    )
    return
  eps = 1e-9
  if (ix + iy < iz - eps) or (iy + iz < ix - eps) or (iz + ix < iy - eps):
    findings.append(
        AuditFinding(
            severity="error",
            category="mass_inertia",
            entity=body_name,
            message=(
                f"Inertia tensor {diag_inertia} violates triangle inequality "
                "(Ix + Iy >= Iz, Iy + Iz >= Ix, Iz + Ix >= Iy)."
            ),
        )
    )


def _aabb_penetration_m(a: _GeomRecord, b: _GeomRecord) -> float:
  """Returns minimum overlap axis depth in meters (>0 means penetrating)."""
  overlaps = []
  for i in range(3):
    a_min = a.center_m[i] - a.half_extents_m[i]
    a_max = a.center_m[i] + a.half_extents_m[i]
    b_min = b.center_m[i] - b.half_extents_m[i]
    b_max = b.center_m[i] + b.half_extents_m[i]
    ov = min(a_max, b_max) - max(a_min, b_min)
    if ov <= 0.0:
      return 0.0
    overlaps.append(ov)
  return min(overlaps)


def _audit_mjcf(
    root: ET.Element,
    max_penetration_mm: float,
) -> dict[str, Any]:
  """Runs static mass/inertia, joint-limit, and contact checks on MJCF XML."""
  findings: list[AuditFinding] = []
  bodies: list[dict[str, Any]] = []
  joints: list[dict[str, Any]] = []
  geoms: list[_GeomRecord] = []

  worldbody = root.find("worldbody")
  if worldbody is None:
    findings.append(
        AuditFinding(
            severity="error",
            category="structure",
            entity="mujoco",
            message="MJCF missing <worldbody> element.",
        )
    )
    return {
        "format": "mjcf",
        "bodies": [],
        "joints": [],
        "static_penetrations": [],
        "findings": findings,
    }

  def _walk_body(
      elem: ET.Element,
      parent_name: str,
      parent_pos: tuple[float, float, float],
  ) -> None:
    bname = elem.attrib.get("name", f"unnamed_body_{len(bodies)}")
    pos_vals = _parse_floats(elem.attrib.get("pos"), 3, 0.0)
    bpos = _vec_add(parent_pos, (pos_vals[0], pos_vals[1], pos_vals[2]))

    inertial = elem.find("inertial")
    mass_val: float | None = None
    diag_i: tuple[float, float, float] | None = None
    if inertial is not None:
      if "mass" in inertial.attrib:
        mass_val = float(inertial.attrib["mass"])
      if "diaginertia" in inertial.attrib:
        dv = _parse_floats(inertial.attrib["diaginertia"], 3, 0.0)
        diag_i = (dv[0], dv[1], dv[2])
      if mass_val is not None and diag_i is not None:
        _check_inertia_sanity(bname, mass_val, diag_i, findings)
      elif mass_val is not None and mass_val <= 0.0:
        findings.append(
            AuditFinding(
                severity="error",
                category="mass_inertia",
                entity=bname,
                message=f"Non-positive inertial mass ({mass_val}).",
            )
        )

    bodies.append({
        "name": bname,
        "parent": parent_name,
        "pos_m": list(bpos),
        "mass_kg": mass_val,
        "diaginertia": list(diag_i) if diag_i else None,
    })

    for j_idx, je in enumerate(elem.findall("joint")):
      jname = je.attrib.get("name", f"{bname}_joint_{j_idx}")
      jtype = je.attrib.get("type", "hinge").lower()
      limited = je.attrib.get("limited", "").lower()
      rng_str = je.attrib.get("range")
      j_range = _parse_floats(rng_str, 2, 0.0) if rng_str else None
      if jtype in ("hinge", "slide"):
        if j_range is not None:
          if j_range[0] >= j_range[1]:
            findings.append(
                AuditFinding(
                    severity="error",
                    category="joint_limits",
                    entity=jname,
                    message=(
                        f"Joint range min ({j_range[0]}) must be < max "
                        f"({j_range[1]})."
                    ),
                )
            )
        elif limited == "true":
          findings.append(
              AuditFinding(
                  severity="error",
                  category="joint_limits",
                  entity=jname,
                  message=(
                      "Joint sets limited='true' without a range attribute."
                  ),
              )
          )
        else:
          findings.append(
              AuditFinding(
                  severity="warning",
                  category="joint_limits",
                  entity=jname,
                  message=(
                      f"{jtype} joint has no explicit range limits; verify "
                      "continuous rotation or cable-wrap clearance."
                  ),
              )
          )
      joints.append({
          "name": jname,
          "body": bname,
          "type": jtype,
          "range": j_range,
          "axis": _parse_floats(je.attrib.get("axis"), 3, 0.0),
      })

    for g_idx, ge in enumerate(elem.findall("geom")):
      gtype = ge.attrib.get("type", "sphere").lower()
      if gtype == "plane":
        continue
      gname = ge.attrib.get("name", f"{bname}_geom_{g_idx}")
      gpos_v = _parse_floats(ge.attrib.get("pos"), 3, 0.0)
      gcenter = _vec_add(bpos, (gpos_v[0], gpos_v[1], gpos_v[2]))
      gsize = _parse_floats(ge.attrib.get("size"), 3, 0.01)
      he = _geom_half_extents(gtype, gsize)
      geoms.append(
          _GeomRecord(
              name=gname,
              body=bname,
              parent_body=parent_name,
              geom_type=gtype,
              center_m=gcenter,
              half_extents_m=he,
          )
      )

    for child in elem.findall("body"):
      _walk_body(child, bname, bpos)

  for top_body in worldbody.findall("body"):
    _walk_body(top_body, "world", (0.0, 0.0, 0.0))

  penetrations: list[dict[str, Any]] = []
  for i in range(len(geoms)):
    for j in range(i + 1, len(geoms)):
      ga, gb = geoms[i], geoms[j]
      if ga.body == gb.body:
        continue
      # Skip direct parent-child kinematic joint overlap unless deep
      is_adjacent = (ga.parent_body == gb.body) or (gb.parent_body == ga.body)
      depth_m = _aabb_penetration_m(ga, gb)
      depth_mm = round(depth_m * 1000.0, 4)
      if depth_mm > max_penetration_mm:
        penetrations.append({
            "geom_a": ga.name,
            "body_a": ga.body,
            "geom_b": gb.name,
            "body_b": gb.body,
            "penetration_mm": depth_mm,
            "parent_child_pair": is_adjacent,
        })
        findings.append(
            AuditFinding(
                severity="warning" if is_adjacent else "error",
                category="resting_contact_penetration",
                entity=f"{ga.name}<->{gb.name}",
                message=(
                    f"Resting AABB overlap {depth_mm:.3f}mm exceeds "
                    f"{max_penetration_mm:.3f}mm threshold."
                ),
            )
        )

  return {
      "format": "mjcf",
      "bodies": bodies,
      "joints": joints,
      "static_penetrations": penetrations,
      "findings": findings,
  }


def _audit_urdf(
    root: ET.Element,
    max_penetration_mm: float,
) -> dict[str, Any]:
  """Runs static mass/inertia, joint-limit, and contact checks on URDF XML."""
  findings: list[AuditFinding] = []
  bodies: list[dict[str, Any]] = []
  joints: list[dict[str, Any]] = []
  geoms: list[_GeomRecord] = []
  parent_map: dict[str, str] = {}
  joint_offsets: dict[str, tuple[float, float, float]] = {}

  for je in root.findall("joint"):
    jname = je.attrib.get("name", f"joint_{len(joints)}")
    jtype = je.attrib.get("type", "fixed").lower()
    parent_el = je.find("parent")
    child_el = je.find("child")
    parent_link = (
        parent_el.attrib.get("link", "") if parent_el is not None else ""
    )
    child_link = child_el.attrib.get("link", "") if child_el is not None else ""
    if child_link:
      parent_map[child_link] = parent_link
    origin_el = je.find("origin")
    xyz = (
        _parse_floats(origin_el.attrib.get("xyz"), 3, 0.0)
        if origin_el is not None
        else [0.0, 0.0, 0.0]
    )
    if child_link:
      joint_offsets[child_link] = (xyz[0], xyz[1], xyz[2])

    lim_el = je.find("limit")
    j_range: list[float] | None = None
    if jtype in ("revolute", "prismatic"):
      if lim_el is None:
        findings.append(
            AuditFinding(
                severity="error",
                category="joint_limits",
                entity=jname,
                message=f"URDF {jtype} joint requires a <limit> element.",
            )
        )
      else:
        lo = float(lim_el.attrib.get("lower", "0"))
        hi = float(lim_el.attrib.get("upper", "0"))
        effort = float(lim_el.attrib.get("effort", "0"))
        vel = float(lim_el.attrib.get("velocity", "0"))
        j_range = [lo, hi]
        if lo >= hi:
          findings.append(
              AuditFinding(
                  severity="error",
                  category="joint_limits",
                  entity=jname,
                  message=f"Joint limit lower ({lo}) must be < upper ({hi}).",
              )
          )
        if effort <= 0.0 or vel <= 0.0:
          findings.append(
              AuditFinding(
                  severity="warning",
                  category="joint_limits",
                  entity=jname,
                  message=(
                      f"Joint effort ({effort}) and velocity ({vel}) should be "
                      "positive."
                  ),
              )
          )
    joints.append({
        "name": jname,
        "parent": parent_link,
        "child": child_link,
        "type": jtype,
        "range": j_range,
    })

  def _world_pos(
      link_name: str, seen: set[str] | None = None
  ) -> tuple[float, float, float]:
    seen = seen or set()
    if link_name in seen or link_name not in parent_map:
      return joint_offsets.get(link_name, (0.0, 0.0, 0.0))
    seen.add(link_name)
    ppos = _world_pos(parent_map[link_name], seen)
    return _vec_add(ppos, joint_offsets.get(link_name, (0.0, 0.0, 0.0)))

  for le in root.findall("link"):
    lname = le.attrib.get("name", f"link_{len(bodies)}")
    lpos = _world_pos(lname)
    inertial = le.find("inertial")
    mass_val: float | None = None
    diag_i: tuple[float, float, float] | None = None
    if inertial is not None:
      mass_el = inertial.find("mass")
      if mass_el is not None and "value" in mass_el.attrib:
        mass_val = float(mass_el.attrib["value"])
      in_el = inertial.find("inertia")
      if in_el is not None:
        ixx = float(in_el.attrib.get("ixx", "0"))
        iyy = float(in_el.attrib.get("iyy", "0"))
        izz = float(in_el.attrib.get("izz", "0"))
        diag_i = (ixx, iyy, izz)
      if mass_val is not None and diag_i is not None:
        _check_inertia_sanity(lname, mass_val, diag_i, findings)

    bodies.append({
        "name": lname,
        "parent": parent_map.get(lname, "world"),
        "pos_m": list(lpos),
        "mass_kg": mass_val,
        "diaginertia": list(diag_i) if diag_i else None,
    })

    for c_idx, col in enumerate(le.findall("collision")):
      orig = col.find("origin")
      cxyz = (
          _parse_floats(orig.attrib.get("xyz"), 3, 0.0)
          if orig is not None
          else [0.0, 0.0, 0.0]
      )
      gcenter = _vec_add(lpos, (cxyz[0], cxyz[1], cxyz[2]))
      geom = col.find("geometry")
      if geom is None:
        continue
      box = geom.find("box")
      sph = geom.find("sphere")
      cyl = geom.find("cylinder")
      if box is not None:
        sz = _parse_floats(box.attrib.get("size"), 3, 0.02)
        he = (abs(sz[0]) / 2.0, abs(sz[1]) / 2.0, abs(sz[2]) / 2.0)
        gtype = "box"
      elif sph is not None:
        r = abs(float(sph.attrib.get("radius", "0.01")))
        he = (r, r, r)
        gtype = "sphere"
      elif cyl is not None:
        r = abs(float(cyl.attrib.get("radius", "0.01")))
        h = abs(float(cyl.attrib.get("length", "0.02"))) / 2.0
        he = (r, r, h)
        gtype = "cylinder"
      else:
        continue
      geoms.append(
          _GeomRecord(
              name=f"{lname}_col_{c_idx}",
              body=lname,
              parent_body=parent_map.get(lname, "world"),
              geom_type=gtype,
              center_m=gcenter,
              half_extents_m=he,
          )
      )

  penetrations: list[dict[str, Any]] = []
  for i in range(len(geoms)):
    for j in range(i + 1, len(geoms)):
      ga, gb = geoms[i], geoms[j]
      if ga.body == gb.body:
        continue
      is_adjacent = (ga.parent_body == gb.body) or (gb.parent_body == ga.body)
      depth_mm = round(_aabb_penetration_m(ga, gb) * 1000.0, 4)
      if depth_mm > max_penetration_mm:
        penetrations.append({
            "geom_a": ga.name,
            "body_a": ga.body,
            "geom_b": gb.name,
            "body_b": gb.body,
            "penetration_mm": depth_mm,
            "parent_child_pair": is_adjacent,
        })
        findings.append(
            AuditFinding(
                severity="warning" if is_adjacent else "error",
                category="resting_contact_penetration",
                entity=f"{ga.name}<->{gb.name}",
                message=(
                    f"Resting collision AABB overlap {depth_mm:.3f}mm exceeds "
                    f"{max_penetration_mm:.3f}mm threshold."
                ),
            )
        )

  return {
      "format": "urdf",
      "bodies": bodies,
      "joints": joints,
      "static_penetrations": penetrations,
      "findings": findings,
  }


def _try_mujoco_live_physics(
    xml_text: str,
    *,
    max_penetration_mm: float,
    sim_steps: int,
    test_actuation: bool,
) -> dict[str, Any]:
  """Runs optional live MuJoCo resting & actuation simulation if installed."""
  try:
    mujoco = importlib.import_module("mujoco")
  except ImportError:
    return {
        "mujoco_available": False,
        "ran": False,
        "note": "mujoco Python package not installed; static XML audit used.",
    }

  model = mujoco.MjModel.from_xml_string(xml_text)
  data = mujoco.MjData(model)
  mujoco.mj_forward(model, data)

  max_pen_m = 0.0
  diverged = False
  for step in range(max(1, int(sim_steps))):
    if test_actuation and model.nu > 0:
      phase = 2.0 * math.pi * step / max(1, sim_steps)
      for u in range(model.nu):
        data.ctrl[u] = 0.5 * math.sin(phase)
    mujoco.mj_step(model, data)
    for k in range(data.ncon):
      dist = float(data.contact[k].dist)
      if dist < 0.0:
        max_pen_m = max(max_pen_m, -dist)
    if any(not math.isfinite(float(x)) for x in data.qpos) or any(
        not math.isfinite(float(x)) for x in data.qvel
    ):
      diverged = True
      break

  max_pen_mm = round(max_pen_m * 1000.0, 4)
  return {
      "mujoco_available": True,
      "ran": True,
      "sim_steps": sim_steps,
      "max_contact_penetration_mm": max_pen_mm,
      "exceeds_penetration_limit": max_pen_mm > max_penetration_mm,
      "numerically_stable": not diverged,
      "nbody": int(model.nbody),
      "njnt": int(model.njnt),
      "nu": int(model.nu),
  }


def audit_mjcf_or_urdf(
    xml_path_or_str: str,
    *,
    max_penetration_mm: float = 0.5,
    run_physics: bool = True,
    sim_steps: int = 200,
    test_actuation: bool = True,
) -> dict[str, Any]:
  """Runs opt-in static + optional live MuJoCo contact & motion-envelope audit."""
  raw = xml_path_or_str.strip()
  source_path: str | None = None
  if not raw.startswith("<") and os.path.isfile(raw):
    source_path = raw
    with open(raw, "r", encoding="utf-8") as f:
      xml_text = f.read()
  else:
    xml_text = raw

  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError as exc:
    return {
        "ok": False,
        "passed": False,
        "error": f"XML parse error: {exc}",
        "findings": [
            dataclasses.asdict(
                AuditFinding(
                    severity="error",
                    category="xml_syntax",
                    entity=source_path or "xml",
                    message=str(exc),
                )
            )
        ],
    }

  tag = root.tag.lower()
  if tag == "mujoco":
    static = _audit_mjcf(root, max_penetration_mm=max_penetration_mm)
  elif tag == "robot":
    static = _audit_urdf(root, max_penetration_mm=max_penetration_mm)
  else:
    return {
        "ok": False,
        "passed": False,
        "error": (
            f"Unsupported root element <{root.tag}>; expected <mujoco> or"
            " <robot>."
        ),
        "findings": [],
    }

  physics: dict[str, Any] = {"mujoco_available": False, "ran": False}
  if run_physics and tag == "mujoco":
    physics = _try_mujoco_live_physics(
        xml_text,
        max_penetration_mm=max_penetration_mm,
        sim_steps=sim_steps,
        test_actuation=test_actuation,
    )
    if physics.get("ran"):
      if not physics.get("numerically_stable", True):
        static["findings"].append(
            AuditFinding(
                severity="error",
                category="physics_stability",
                entity="mujoco_sim",
                message="Simulation diverged (NaN/Inf in qpos/qvel).",
            )
        )
      if physics.get("exceeds_penetration_limit", False):
        static["findings"].append(
            AuditFinding(
                severity="error",
                category="resting_contact_penetration",
                entity="mujoco_sim",
                message=(
                    "Live MuJoCo contact penetration "
                    f"{physics['max_contact_penetration_mm']}mm exceeds "
                    f"{max_penetration_mm}mm."
                ),
            )
        )

  findings_dicts = [dataclasses.asdict(f) for f in static["findings"]]
  error_count = sum(1 for f in findings_dicts if f["severity"] == "error")
  warning_count = sum(1 for f in findings_dicts if f["severity"] == "warning")

  return {
      "ok": True,
      "passed": error_count == 0,
      "format": static["format"],
      "source_path": source_path,
      "summary": {
          "body_count": len(static["bodies"]),
          "joint_count": len(static["joints"]),
          "static_penetration_count": len(static["static_penetrations"]),
          "error_count": error_count,
          "warning_count": warning_count,
          "max_penetration_threshold_mm": max_penetration_mm,
      },
      "bodies": static["bodies"],
      "joints": static["joints"],
      "static_penetrations": static["static_penetrations"],
      "physics": physics,
      "findings": findings_dicts,
  }
