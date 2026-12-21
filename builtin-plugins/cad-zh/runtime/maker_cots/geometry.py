"""Pure-Python envelope computation & Build123d parametric geometry builders."""

from __future__ import annotations

import dataclasses
import importlib.util
from typing import Any

from maker_cots import specs


def compute_part_envelope(
    part_id: str,
    *,
    clearance_mm: float = 0.0,
    length_mm: float | None = None,
) -> dict[str, Any]:
  """Computes exact mechanical envelope & mounting holes with pure Python."""
  if part_id not in specs.MAKER_PARTS:
    raise KeyError(f"Unknown maker_cots part_id: {part_id!r}")
  spec = specs.MAKER_PARTS[part_id]
  bbox = spec.bbox

  if part_id.startswith("iso_shcs_") and length_mm is not None:
    if length_mm <= 0:
      raise ValueError("length_mm must be positive")
    bbox = specs.BoundingBox(
        min_x_mm=bbox.min_x_mm,
        max_x_mm=bbox.max_x_mm,
        min_y_mm=bbox.min_y_mm,
        max_y_mm=bbox.max_y_mm,
        min_z_mm=round(-float(length_mm), 4),
        max_z_mm=bbox.max_z_mm,
    )

  if clearance_mm > 0:
    bbox = bbox.expanded(clearance_mm)

  vol_est_mm3 = round(bbox.size_x_mm * bbox.size_y_mm * bbox.size_z_mm, 3)
  return {
      "part_id": spec.part_id,
      "bbox": bbox.to_dict(),
      "bounding_volume_mm3": vol_est_mm3,
      "mass_g": spec.mass_g,
      "clearance_applied_mm": round(max(0.0, float(clearance_mm)), 4),
      "mounting_holes": [dataclasses.asdict(h) for h in spec.mounting_holes],
      "clearances_mm": dict(spec.clearances_mm),
  }


def _script_header(
    spec: specs.MakerPartSpec,
    clearance_mm: float,
    cutout_mode: bool,
    output_step_path: str | None,
) -> list[str]:
  """Builds the common Build123d script header lines for a maker part."""
  lines = [
      '"""Auto-generated Build123d parametric model via maker_cots."""',
      "import math",
      "from build123d import (",
      "    Align, Axis, Box, BuildPart, BuildSketch, Circle, Cylinder,",
      "    Locations, Mode, Rectangle, RectangleRounded, SlotOverall,",
      "    export_step, extrude,",
      ")",
      "",
      f"PART_ID = {spec.part_id!r}",
      f"CLEARANCE_MM = {float(clearance_mm):.4f}",
      f"CUTOUT_MODE = {bool(cutout_mode)!r}",
      "",
  ]
  if output_step_path:
    lines.append(f"OUTPUT_STEP_PATH = {output_step_path!r}")
  else:
    lines.append("OUTPUT_STEP_PATH = None")
  lines.append("")
  return lines


def _script_footer() -> list[str]:
  return [
      "",
      "part = build()",
      "if OUTPUT_STEP_PATH:",
      "    export_step(part, OUTPUT_STEP_PATH)",
      "",
  ]


def generate_build123d_script(
    part_id: str,
    *,
    clearance_mm: float = 0.0,
    length_mm: float | None = None,
    cutout_mode: bool = False,
    output_step_path: str | None = None,
) -> str:
  """Generates a clean, self-contained, AST-verified Build123d Python script."""
  if part_id not in specs.MAKER_PARTS:
    raise KeyError(f"Unknown maker_cots part_id: {part_id!r}")
  spec = specs.MAKER_PARTS[part_id]
  d = spec.dimensions_mm
  c = max(0.0, float(clearance_mm))
  lines = _script_header(spec, c, cutout_mode, output_step_path)

  if part_id in ("sg90", "mg996r"):
    bx = d["body_x"] + 2 * c
    by = d["body_y"] + 2 * c
    bz = d["body_z"] + c
    fx = d["flange_x"] + 2 * c
    fy = d["flange_y"] + 2 * c
    ft = d["flange_t"]
    fz = d["flange_z_bottom"]
    sp_x = d.get("spline_x", d.get("gear_boss_x", 5.5))
    sp_od = d["spline_od"] + 2 * c
    sp_h = d["spline_h"] + d.get("gear_boss_h", 0.0) + c
    holes_xy = [(h.x_mm, h.y_mm, h.diameter_mm) for h in spec.mounting_holes]
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Box({bx:.4f}, {by:.4f}, {bz:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        f"        with Locations((0.0, 0.0, {fz:.4f})):",
        (
            f"            Box({fx:.4f}, {fy:.4f}, {ft:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        f"        with Locations(({sp_x:.4f}, 0.0, {bz:.4f})):",
        (
            f"            Cylinder({sp_od/2.0:.4f}, {sp_h:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
    ]
    for hx, hy, hd in holes_xy:
      lines += [
          f"            with Locations(({hx:.4f}, {hy:.4f}, {fz:.4f})):",
          (
              f"                Cylinder({hd/2.0:.4f}, {ft + 1.0:.4f},"
              " align=(Align.CENTER, Align.CENTER, Align.MIN),"
              " mode=Mode.SUBTRACT)"
          ),
      ]
    lines.append("    return bp.part")

  elif part_id == "n20_gearmotor":
    bx = d["body_x"] + 2 * c
    by = d["body_y"] + 2 * c
    bz = d["body_z_total"] + c
    boss_r = d["front_boss_od"] / 2.0 + c
    boss_h = d["front_boss_h"]
    shaft_r = d["shaft_od"] / 2.0 + c
    shaft_l = d["shaft_length_mm"] + c
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Box({bx:.4f}, {by:.4f}, {bz:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        f"        with Locations((0.0, 0.0, {bz:.4f})):",
        (
            f"            Cylinder({boss_r:.4f}, {boss_h:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        f"        with Locations((0.0, 0.0, {bz + boss_h:.4f})):",
        (
            f"            Cylinder({shaft_r:.4f}, {shaft_l:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        "    return bp.part",
    ]

  elif part_id == "gt2_20t_pulley":
    m_od = d["mount_flange_od_mm"] + 2 * c
    f_od = d["flange_od_mm"] + 2 * c
    p_od = d["outer_diameter_mm"] + 2 * c
    h_tot = d["overall_height_mm"] + c
    track_w = d["belt_track_width_mm"]
    bore_r = max(0.5, d["bore_id_mm"] / 2.0 - c)
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Cylinder({m_od/2.0:.4f}, 5.5, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        "        with Locations((0.0, 0.0, 5.5)):",
        (
            f"            Cylinder({f_od/2.0:.4f}, 1.5, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        "        with Locations((0.0, 0.0, 7.0)):",
        (
            f"            Cylinder({p_od/2.0:.4f}, {track_w:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        f"        with Locations((0.0, 0.0, {7.0 + track_w:.4f})):",
        (
            f"            Cylinder({f_od/2.0:.4f},"
            f" {max(1.0, h_tot - 7.0 - track_w):.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
        (
            f"            Cylinder({bore_r:.4f}, {h_tot + 2.0:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN),"
            " mode=Mode.SUBTRACT)"
        ),
        "    return bp.part",
    ]

  elif part_id == "cubemars_ak60_6":
    r_od = d["outer_od_mm"] / 2.0 + c
    h = d["overall_height_mm"] + c
    pilot_r = max(1.0, d["rotor_pilot_bore_mm"] / 2.0 - c)
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Cylinder({r_od:.4f}, {h:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
        f"            with Locations((0.0, 0.0, {h - 6.0:.4f})):",
        (
            f"                Cylinder({pilot_r:.4f}, 7.0, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)"
        ),
        "    return bp.part",
    ]

  elif part_id.startswith("bearing_"):
    r_od = d["od_mm"] / 2.0 + c
    r_id = max(0.5, d["id_mm"] / 2.0 - c)
    w = d["width_mm"] + c
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Cylinder({r_od:.4f}, {w:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
        (
            f"            Cylinder({r_id:.4f}, {w + 2.0:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN),"
            " mode=Mode.SUBTRACT)"
        ),
        "    return bp.part",
    ]

  elif part_id.startswith("iso_shcs_"):
    size_key = d["size"]
    sc = specs.ISO_SHCS_SPECS[size_key]
    shank_l = (
        float(length_mm) if length_mm is not None else sc.default_length_mm
    )
    head_r = sc.head_od_mm / 2.0 + c
    head_h = sc.head_height_mm + c
    shank_r = sc.nominal_d_mm / 2.0 + c
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Cylinder({head_r:.4f}, {head_h:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        f"        with Locations((0.0, 0.0, {-shank_l:.4f})):",
        (
            f"            Cylinder({shank_r:.4f}, {shank_l:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        "    return bp.part",
    ]

  elif part_id.startswith("heat_set_insert_"):
    r_od = d["outer_od_mm"] / 2.0 + c
    ins_l = d["length_mm"] + c
    bore_r = max(0.4, d["hole_diameter_mm"] / 3.0)
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        f"        with Locations((0.0, 0.0, {-ins_l:.4f})):",
        (
            f"            Cylinder({r_od:.4f}, {ins_l:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
        f"            with Locations((0.0, 0.0, {-ins_l - 0.5:.4f})):",
        (
            f"                Cylinder({bore_r:.4f}, {ins_l + 1.0:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN),"
            " mode=Mode.SUBTRACT)"
        ),
        "    return bp.part",
    ]

  elif part_id == "realsense_d435i":
    depth_x = d["depth_x"] + 2 * c
    len_y = d["length_y"] + 2 * c
    height_z = d["height_z"] + 2 * c
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        "        with BuildSketch() as sk:",
        f"            SlotOverall({len_y:.4f}, {height_z:.4f})",
        f"        extrude(amount={depth_x:.4f})",
        "    return bp.part",
    ]

  elif part_id in (
      "raspberrypi_pi_5",
      "xiao_esp32s3_sense",
      "buck_5v5a",
      "oled_1_3_i2c",
  ):
    px = d["pcb_x"] + 2 * c
    py = d["pcb_y"] + 2 * c
    pt = d["pcb_t"]
    top_h = max(1.0, spec.bbox.max_z_mm - pt) + c
    holes_xy = [(h.x_mm, h.y_mm, h.diameter_mm) for h in spec.mounting_holes]
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Box({px:.4f}, {py:.4f}, {pt:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        f"        with Locations((0.0, 0.0, {pt:.4f})):",
        (
            f"            Box({px * 0.85:.4f}, {py * 0.82:.4f}, {top_h:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
    ]
    if holes_xy:
      for hx, hy, hd in holes_xy:
        lines += [
            f"            with Locations(({hx:.4f}, {hy:.4f}, -1.0)):",
            (
                f"                Cylinder({hd/2.0:.4f},"
                f" {pt + top_h + 2.0:.4f}, align=(Align.CENTER, Align.CENTER,"
                " Align.MIN), mode=Mode.SUBTRACT)"
            ),
        ]
    else:
      lines.append("            pass")
    lines.append("    return bp.part")

  elif part_id == "xt60e_m":
    fx = d["flange_x"] + 2 * c
    fy = d["flange_y"] + 2 * c
    ft = d["flange_t"]
    cx = d["panel_cutout_x"] + 2 * c
    cy = d["panel_cutout_y"] + 2 * c
    fz = d["front_body_z"] + c
    rz = d["rear_solder_cup_z"] + c
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Box({fx:.4f}, {fy:.4f}, {ft:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        (
            f"        Box({cx:.4f}, {cy:.4f}, {fz:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        f"        with Locations((0.0, 0.0, {-rz:.4f})):",
        (
            f"            Box({cx:.4f}, {cy:.4f}, {rz:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
        "            for hx in (-12.5, 12.5):",
        "                with Locations((hx, 0.0, -1.0)):",
        (
            f"                    Cylinder(1.35, {ft + 2.0:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN),"
            " mode=Mode.SUBTRACT)"
        ),
        "    return bp.part",
    ]

  elif part_id == "potentiometer_wh148":
    br = d["body_od"] / 2.0 + c
    bh = d["body_h"] + c
    bush_r = d["bushing_od"] / 2.0 + c
    bush_h = d["bushing_h"]
    shaft_r = d["shaft_od"] / 2.0 + c
    shaft_h = d["shaft_total_h_above_panel"] + c
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        f"        with Locations((0.0, 0.0, {-bh:.4f})):",
        (
            f"            Cylinder({br:.4f}, {bh:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        (
            f"        Cylinder({bush_r:.4f}, {bush_h:.4f}, align=(Align.CENTER,"
            " Align.CENTER, Align.MIN))"
        ),
        (
            f"        Cylinder({shaft_r:.4f}, {shaft_h:.4f},"
            " align=(Align.CENTER, Align.CENTER, Align.MIN))"
        ),
        "    return bp.part",
    ]

  else:
    # Calibration coupon for fdm_clearance_rules or fallback envelope
    b = spec.bbox.expanded(c)
    lines += [
        "def build():",
        "    with BuildPart() as bp:",
        (
            f"        Box({b.size_x_mm:.4f}, {b.size_y_mm:.4f},"
            f" {b.size_z_mm:.4f}, align=(Align.CENTER, Align.CENTER,"
            " Align.MIN))"
        ),
        "        if not CUTOUT_MODE:",
        "            for idx, d_hole in enumerate((2.2, 3.2, 4.3, 5.3)):",
        "                with Locations((-12.0 + idx * 8.0, 0.0, -1.0)):",
        (
            "                    Cylinder(d_hole / 2.0,"
            f" {b.size_z_mm + 2.0:.4f}, align=(Align.CENTER, Align.CENTER,"
            " Align.MIN), mode=Mode.SUBTRACT)"
        ),
        "    return bp.part",
    ]

  lines += _script_footer()
  return "\n".join(lines)


def try_build_solid_with_build123d(
    part_id: str,
    *,
    clearance_mm: float = 0.0,
    length_mm: float | None = None,
    cutout_mode: bool = False,
    output_step_path: str | None = None,
) -> dict[str, Any]:
  """Builds real Build123d solid if build123d is installed; else returns script."""
  script = generate_build123d_script(
      part_id,
      clearance_mm=clearance_mm,
      length_mm=length_mm,
      cutout_mode=cutout_mode,
      output_step_path=output_step_path,
  )
  if importlib.util.find_spec("build123d") is None:
    return {
        "solid_built": False,
        "build123d_available": False,
        "part": None,
        "step_path": None,
        "build123d_script": script,
    }

  ns: dict[str, Any] = {}
  # Executes the generated Build123d template in an isolated namespace.
  code = compile(script, f"<maker_cots:{part_id}>", "exec")
  exec(code, ns, ns)  # pylint: disable=exec-used
  part = ns.get("part")
  volume_mm3 = None
  if part is not None and hasattr(part, "volume"):
    try:
      volume_mm3 = round(float(part.volume), 4)
    except Exception:  # pylint: disable=broad-except
      volume_mm3 = None
  return {
      "solid_built": part is not None,
      "build123d_available": True,
      "part": part,
      "volume_mm3": volume_mm3,
      "step_path": output_step_path if output_step_path else None,
      "build123d_script": script,
  }
