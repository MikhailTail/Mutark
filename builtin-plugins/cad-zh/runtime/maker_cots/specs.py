"""Datasheet-verified mechanical specs for maker/robotics COTS parts & FDM rules.

All dimensions are in millimeters (mm), masses in grams (g), forces in Newtons
(N), and torques in Newton-meters (Nm). Pure stdlib — safe for any runtime.
"""

from __future__ import annotations

import dataclasses
import math
from typing import Any


@dataclasses.dataclass(frozen=True)
class MountingHole:
  """Mounting hole or threaded feature relative to part datum (mm)."""

  x_mm: float
  y_mm: float
  z_mm: float = 0.0
  diameter_mm: float = 3.2
  thread: str = ""
  depth_mm: float | None = None
  axis: str = "Z"
  role: str = "through_hole"


@dataclasses.dataclass(frozen=True)
class BoundingBox:
  """Axis-aligned overall mechanical envelope in mm."""

  min_x_mm: float
  max_x_mm: float
  min_y_mm: float
  max_y_mm: float
  min_z_mm: float
  max_z_mm: float

  @property
  def size_x_mm(self) -> float:
    return round(self.max_x_mm - self.min_x_mm, 4)

  @property
  def size_y_mm(self) -> float:
    return round(self.max_y_mm - self.min_y_mm, 4)

  @property
  def size_z_mm(self) -> float:
    return round(self.max_z_mm - self.min_z_mm, 4)

  def expanded(self, clearance_mm: float) -> "BoundingBox":
    c = max(0.0, float(clearance_mm))
    return BoundingBox(
        min_x_mm=round(self.min_x_mm - c, 4),
        max_x_mm=round(self.max_x_mm + c, 4),
        min_y_mm=round(self.min_y_mm - c, 4),
        max_y_mm=round(self.max_y_mm + c, 4),
        min_z_mm=round(self.min_z_mm - c, 4),
        max_z_mm=round(self.max_z_mm + c, 4),
    )

  def to_dict(self) -> dict[str, float]:
    return {
        "min_x_mm": self.min_x_mm,
        "max_x_mm": self.max_x_mm,
        "min_y_mm": self.min_y_mm,
        "max_y_mm": self.max_y_mm,
        "min_z_mm": self.min_z_mm,
        "max_z_mm": self.max_z_mm,
        "size_x_mm": self.size_x_mm,
        "size_y_mm": self.size_y_mm,
        "size_z_mm": self.size_z_mm,
    }


@dataclasses.dataclass(frozen=True)
class MakerPartSpec:
  """Datasheet-verified mechanical specification for a maker/robotics part."""

  part_id: str
  display_name: str
  category: str
  standard_or_manufacturer: str
  summary: str
  bbox: BoundingBox
  mass_g: float
  dimensions_mm: dict[str, Any]
  mounting_holes: tuple[MountingHole, ...] = ()
  clearances_mm: dict[str, float] = dataclasses.field(default_factory=dict)
  electrical_or_mechanical: dict[str, Any] = dataclasses.field(
      default_factory=dict
  )
  keywords: tuple[str, ...] = ()
  official_reference_url: str = ""
  notes: tuple[str, ...] = ()

  def to_dict(self) -> dict[str, Any]:
    return {
        "part_id": self.part_id,
        "display_name": self.display_name,
        "category": self.category,
        "standard_or_manufacturer": self.standard_or_manufacturer,
        "summary": self.summary,
        "bbox": self.bbox.to_dict(),
        "mass_g": self.mass_g,
        "dimensions_mm": dict(self.dimensions_mm),
        "mounting_holes": [dataclasses.asdict(h) for h in self.mounting_holes],
        "clearances_mm": dict(self.clearances_mm),
        "electrical_or_mechanical": dict(self.electrical_or_mechanical),
        "keywords": list(self.keywords),
        "official_reference_url": self.official_reference_url,
        "notes": list(self.notes),
    }


@dataclasses.dataclass(frozen=True)
class IsoShcsSpec:
  """ISO 4762 metric socket head cap screw geometry (mm)."""

  size: str
  nominal_d_mm: float
  pitch_mm: float
  head_od_mm: float
  head_height_mm: float
  hex_socket_mm: float
  clearance_close_mm: float
  clearance_normal_mm: float
  clearance_loose_mm: float
  counterbore_od_mm: float
  counterbore_depth_mm: float
  tap_drill_mm: float
  default_length_mm: float


@dataclasses.dataclass(frozen=True)
class HeatSetInsertSpec:
  """Tapered brass heat-set threaded insert geometry for thermoplastics (mm)."""

  size: str
  thread: str
  length_mm: float
  outer_od_mm: float
  hole_diameter_mm: float
  hole_depth_mm: float
  min_boss_od_mm: float
  min_wall_thickness_mm: float
  lead_in_chamfer_mm: float


@dataclasses.dataclass(frozen=True)
class FdmMaterialSpec:
  """FDM engineering polymer properties for DFM and snap-fit calculations."""

  name: str
  density_g_cm3: float
  elastic_modulus_mpa: float
  yield_strength_mpa: float
  allowable_strain: float
  friction_coeff: float
  hdt_c: float
  xy_shrinkage_pct: float
  min_wall_mm: float
  notes: str


@dataclasses.dataclass(frozen=True)
class TeardropSpec:
  """Self-supporting horizontal teardrop hole geometry for FDM printing."""

  nominal_diameter_mm: float
  printed_diameter_mm: float
  radius_mm: float
  overhang_deg: float
  peak_height_from_center_mm: float
  total_height_mm: float
  tangent_angle_deg: float


@dataclasses.dataclass(frozen=True)
class SnapFitResult:
  """Cantilever snap-fit beam stress, strain, and mating-force audit."""

  material: str
  length_mm: float
  thickness_mm: float
  width_mm: float
  deflection_mm: float
  tapered: bool
  max_strain: float
  allowable_strain: float
  strain_safety_factor: float
  deflection_force_n: float
  mating_force_n: float
  passes_strain_limit: bool
  recommendation: str


@dataclasses.dataclass(frozen=True)
class ChamferedBossSpec:
  """FDM mounting boss geometry sized for heat-set insert or self-tapping."""

  size: str
  use_insert: bool
  hole_diameter_mm: float
  hole_depth_mm: float
  boss_od_mm: float
  boss_height_mm: float
  wall_thickness_mm: float
  base_fillet_mm: float
  top_lead_in_chamfer_mm: float


# ---------------------------------------------------------------------------
# Standard ISO 4762 Socket Head Cap Screw Table (M2 .. M8)
# ---------------------------------------------------------------------------
ISO_SHCS_SPECS: dict[str, IsoShcsSpec] = {
    "M2": IsoShcsSpec(
        size="M2",
        nominal_d_mm=2.0,
        pitch_mm=0.4,
        head_od_mm=3.8,
        head_height_mm=2.0,
        hex_socket_mm=1.5,
        clearance_close_mm=2.2,
        clearance_normal_mm=2.4,
        clearance_loose_mm=2.6,
        counterbore_od_mm=4.4,
        counterbore_depth_mm=2.4,
        tap_drill_mm=1.6,
        default_length_mm=8.0,
    ),
    "M2.5": IsoShcsSpec(
        size="M2.5",
        nominal_d_mm=2.5,
        pitch_mm=0.45,
        head_od_mm=4.5,
        head_height_mm=2.5,
        hex_socket_mm=2.0,
        clearance_close_mm=2.7,
        clearance_normal_mm=2.9,
        clearance_loose_mm=3.1,
        counterbore_od_mm=5.4,
        counterbore_depth_mm=2.9,
        tap_drill_mm=2.05,
        default_length_mm=10.0,
    ),
    "M3": IsoShcsSpec(
        size="M3",
        nominal_d_mm=3.0,
        pitch_mm=0.5,
        head_od_mm=5.5,
        head_height_mm=3.0,
        hex_socket_mm=2.5,
        clearance_close_mm=3.2,
        clearance_normal_mm=3.4,
        clearance_loose_mm=3.6,
        counterbore_od_mm=6.5,
        counterbore_depth_mm=3.5,
        tap_drill_mm=2.5,
        default_length_mm=12.0,
    ),
    "M4": IsoShcsSpec(
        size="M4",
        nominal_d_mm=4.0,
        pitch_mm=0.7,
        head_od_mm=7.0,
        head_height_mm=4.0,
        hex_socket_mm=3.0,
        clearance_close_mm=4.3,
        clearance_normal_mm=4.5,
        clearance_loose_mm=4.8,
        counterbore_od_mm=8.0,
        counterbore_depth_mm=4.5,
        tap_drill_mm=3.3,
        default_length_mm=16.0,
    ),
    "M5": IsoShcsSpec(
        size="M5",
        nominal_d_mm=5.0,
        pitch_mm=0.8,
        head_od_mm=8.5,
        head_height_mm=5.0,
        hex_socket_mm=4.0,
        clearance_close_mm=5.3,
        clearance_normal_mm=5.5,
        clearance_loose_mm=5.8,
        counterbore_od_mm=10.0,
        counterbore_depth_mm=5.5,
        tap_drill_mm=4.2,
        default_length_mm=20.0,
    ),
    "M6": IsoShcsSpec(
        size="M6",
        nominal_d_mm=6.0,
        pitch_mm=1.0,
        head_od_mm=10.0,
        head_height_mm=6.0,
        hex_socket_mm=5.0,
        clearance_close_mm=6.4,
        clearance_normal_mm=6.6,
        clearance_loose_mm=7.0,
        counterbore_od_mm=11.0,
        counterbore_depth_mm=6.5,
        tap_drill_mm=5.0,
        default_length_mm=25.0,
    ),
    "M8": IsoShcsSpec(
        size="M8",
        nominal_d_mm=8.0,
        pitch_mm=1.25,
        head_od_mm=13.0,
        head_height_mm=8.0,
        hex_socket_mm=6.0,
        clearance_close_mm=8.4,
        clearance_normal_mm=9.0,
        clearance_loose_mm=10.0,
        counterbore_od_mm=14.5,
        counterbore_depth_mm=8.6,
        tap_drill_mm=6.8,
        default_length_mm=30.0,
    ),
}

# ---------------------------------------------------------------------------
# Standard Tapered Brass Heat-Set Inserts for Thermoplastics (M2 .. M5)
# ---------------------------------------------------------------------------
HEAT_SET_INSERT_SPECS: dict[str, HeatSetInsertSpec] = {
    "M2": HeatSetInsertSpec(
        size="M2",
        thread="M2x0.4",
        length_mm=3.8,
        outer_od_mm=3.5,
        hole_diameter_mm=3.2,
        hole_depth_mm=4.8,
        min_boss_od_mm=6.4,
        min_wall_thickness_mm=1.6,
        lead_in_chamfer_mm=0.4,
    ),
    "M2.5": HeatSetInsertSpec(
        size="M2.5",
        thread="M2.5x0.45",
        length_mm=4.0,
        outer_od_mm=4.0,
        hole_diameter_mm=3.6,
        hole_depth_mm=5.0,
        min_boss_od_mm=7.2,
        min_wall_thickness_mm=1.8,
        lead_in_chamfer_mm=0.5,
    ),
    "M3": HeatSetInsertSpec(
        size="M3",
        thread="M3x0.5",
        length_mm=5.7,
        outer_od_mm=4.6,
        hole_diameter_mm=4.0,
        hole_depth_mm=6.7,
        min_boss_od_mm=8.0,
        min_wall_thickness_mm=2.0,
        lead_in_chamfer_mm=0.5,
    ),
    "M4": HeatSetInsertSpec(
        size="M4",
        thread="M4x0.7",
        length_mm=8.1,
        outer_od_mm=6.3,
        hole_diameter_mm=5.6,
        hole_depth_mm=9.5,
        min_boss_od_mm=10.4,
        min_wall_thickness_mm=2.4,
        lead_in_chamfer_mm=0.6,
    ),
    "M5": HeatSetInsertSpec(
        size="M5",
        thread="M5x0.8",
        length_mm=9.5,
        outer_od_mm=7.1,
        hole_diameter_mm=6.4,
        hole_depth_mm=11.0,
        min_boss_od_mm=12.0,
        min_wall_thickness_mm=2.8,
        lead_in_chamfer_mm=0.8,
    ),
}

# ---------------------------------------------------------------------------
# FDM Print Materials & Clearance Rules (0.4 mm nozzle, 0.2 mm layer baseline)
# ---------------------------------------------------------------------------
FDM_CLEARANCE_OFFSETS: dict[str, float] = {
    "press_fit_xy_mm": 0.05,
    "tight_fit_xy_mm": 0.15,
    "sliding_fit_xy_mm": 0.25,
    "loose_fit_xy_mm": 0.40,
    "hinge_radial_clearance_mm": 0.30,
    "z_layer_clearance_mm": 0.20,
    "bridge_sag_allowance_mm": 0.30,
    "elephants_foot_chamfer_mm": 0.40,
    "max_unsupported_overhang_deg": 45.0,
    "min_vertical_wall_0p4_nozzle_mm": 1.20,
}

FDM_MATERIALS: dict[str, FdmMaterialSpec] = {
    "PLA": FdmMaterialSpec(
        name="PLA",
        density_g_cm3=1.24,
        elastic_modulus_mpa=3200.0,
        yield_strength_mpa=55.0,
        allowable_strain=0.020,
        friction_coeff=0.25,
        hdt_c=55.0,
        xy_shrinkage_pct=0.2,
        min_wall_mm=1.2,
        notes="Stiff, low warp, brittle under sustained snap-fit deflection.",
    ),
    "PLA_CF": FdmMaterialSpec(
        name="PLA_CF",
        density_g_cm3=1.29,
        elastic_modulus_mpa=4800.0,
        yield_strength_mpa=60.0,
        allowable_strain=0.014,
        friction_coeff=0.22,
        hdt_c=60.0,
        xy_shrinkage_pct=0.15,
        min_wall_mm=1.2,
        notes="High stiffness matte finish; avoid sharp snap-fit clips.",
    ),
    "PETG": FdmMaterialSpec(
        name="PETG",
        density_g_cm3=1.27,
        elastic_modulus_mpa=2100.0,
        yield_strength_mpa=48.0,
        allowable_strain=0.040,
        friction_coeff=0.30,
        hdt_c=72.0,
        xy_shrinkage_pct=0.3,
        min_wall_mm=1.2,
        notes="Ductile and well suited for cantilever snap-fits and brackets.",
    ),
    "PETG_CF": FdmMaterialSpec(
        name="PETG_CF",
        density_g_cm3=1.30,
        elastic_modulus_mpa=3500.0,
        yield_strength_mpa=52.0,
        allowable_strain=0.022,
        friction_coeff=0.25,
        hdt_c=78.0,
        xy_shrinkage_pct=0.2,
        min_wall_mm=1.2,
        notes="Stiffer PETG with low warp for structural robotics mounts.",
    ),
    "ABS": FdmMaterialSpec(
        name="ABS",
        density_g_cm3=1.05,
        elastic_modulus_mpa=2200.0,
        yield_strength_mpa=42.0,
        allowable_strain=0.035,
        friction_coeff=0.28,
        hdt_c=95.0,
        xy_shrinkage_pct=0.6,
        min_wall_mm=1.4,
        notes="Heat-resistant enclosure material; requires heated chamber.",
    ),
    "ASA": FdmMaterialSpec(
        name="ASA",
        density_g_cm3=1.07,
        elastic_modulus_mpa=2150.0,
        yield_strength_mpa=44.0,
        allowable_strain=0.035,
        friction_coeff=0.28,
        hdt_c=98.0,
        xy_shrinkage_pct=0.5,
        min_wall_mm=1.4,
        notes="UV-stable outdoor robotics housings and sensor shrouds.",
    ),
    "TPU": FdmMaterialSpec(
        name="TPU",
        density_g_cm3=1.21,
        elastic_modulus_mpa=45.0,
        yield_strength_mpa=26.0,
        allowable_strain=0.250,
        friction_coeff=0.60,
        hdt_c=70.0,
        xy_shrinkage_pct=0.4,
        min_wall_mm=1.6,
        notes="Flexible 95A elastomer for bumpers, grommets, and grippers.",
    ),
    "NYLON": FdmMaterialSpec(
        name="NYLON",
        density_g_cm3=1.14,
        elastic_modulus_mpa=1800.0,
        yield_strength_mpa=55.0,
        allowable_strain=0.060,
        friction_coeff=0.18,
        hdt_c=110.0,
        xy_shrinkage_pct=0.8,
        min_wall_mm=1.4,
        notes="Low-friction, tough gears, bushings, and living hinges.",
    ),
    "PA_CF": FdmMaterialSpec(
        name="PA_CF",
        density_g_cm3=1.20,
        elastic_modulus_mpa=6200.0,
        yield_strength_mpa=85.0,
        allowable_strain=0.018,
        friction_coeff=0.20,
        hdt_c=150.0,
        xy_shrinkage_pct=0.25,
        min_wall_mm=1.4,
        notes="High-stiffness structural robot links and motor mounts.",
    ),
    "PC": FdmMaterialSpec(
        name="PC",
        density_g_cm3=1.20,
        elastic_modulus_mpa=2400.0,
        yield_strength_mpa=62.0,
        allowable_strain=0.045,
        friction_coeff=0.30,
        hdt_c=130.0,
        xy_shrinkage_pct=0.6,
        min_wall_mm=1.4,
        notes="High impact strength and elevated temperature service.",
    ),
}


def compute_teardrop_hole(
    diameter_mm: float,
    overhang_deg: float = 45.0,
    xy_clearance_mm: float = 0.2,
) -> TeardropSpec:
  """Computes self-supporting horizontal teardrop geometry for FDM printing."""
  if diameter_mm <= 0:
    raise ValueError("diameter_mm must be positive")
  if not (25.0 <= overhang_deg <= 65.0):
    raise ValueError("overhang_deg must be between 25 and 65 degrees")
  printed_d = diameter_mm + max(0.0, xy_clearance_mm)
  r = printed_d / 2.0
  # Tangent lines sloping at overhang_deg from vertical meet at y = r / sin(a)
  sin_a = math.sin(math.radians(overhang_deg))
  peak_y = r / sin_a
  return TeardropSpec(
      nominal_diameter_mm=round(diameter_mm, 4),
      printed_diameter_mm=round(printed_d, 4),
      radius_mm=round(r, 4),
      overhang_deg=round(overhang_deg, 2),
      peak_height_from_center_mm=round(peak_y, 4),
      total_height_mm=round(r + peak_y, 4),
      tangent_angle_deg=round(90.0 - overhang_deg, 2),
  )


def compute_snap_fit_cantilever(
    length_mm: float,
    thickness_mm: float,
    width_mm: float,
    deflection_mm: float,
    material: str = "PETG",
    tapered: bool = False,
    lead_in_angle_deg: float = 30.0,
) -> SnapFitResult:
  """Computes cantilever snap-fit strain, safety factor, and mating force.

  Uses standard cantilever beam equations:
    Uniform cross-section: eps_max = 1.5 * h * y / L^2
    Tapered (h_tip = 0.5*h_root): eps_max = 0.75 * h * y / L^2 (approx K=1.09)

  Args:
    length_mm: Cantilever beam length in mm.
    thickness_mm: Root beam thickness in mm.
    width_mm: Beam width in mm.
    deflection_mm: Required tip deflection in mm during engagement.
    material: FDM material key (e.g., "PETG", "PLA", "ABS").
    tapered: Whether the beam tapers linearly to half thickness at the tip.
    lead_in_angle_deg: Ramp lead-in angle in degrees for mating force.

  Returns:
    A SnapFitResult with peak strain, safety factor, forces, and pass status.
  """
  if min(length_mm, thickness_mm, width_mm, deflection_mm) <= 0:
    raise ValueError("Snap-fit dimensions and deflection must be positive")
  mat_key = material.strip().upper().replace("-", "_")
  mat = FDM_MATERIALS.get(mat_key, FDM_MATERIALS["PETG"])

  if tapered:
    # Linearly tapered thickness to 50% at tip halves peak strain (~1.09 factor)
    max_strain = 1.09 * thickness_mm * deflection_mm / (length_mm**2)
    stiffness_factor = 0.55
  else:
    max_strain = 1.5 * thickness_mm * deflection_mm / (length_mm**2)
    stiffness_factor = 1.0

  # Second moment of area I = b * h^3 / 12 (mm^4); E in MPa = N/mm^2
  moment_i = width_mm * (thickness_mm**3) / 12.0
  deflection_force_n = (
      stiffness_factor
      * 3.0
      * mat.elastic_modulus_mpa
      * moment_i
      * deflection_mm
      / (length_mm**3)
  )
  alpha = math.radians(max(5.0, min(75.0, lead_in_angle_deg)))
  mu = mat.friction_coeff
  denom = max(1e-6, 1.0 - mu * math.tan(alpha))
  mating_force_n = deflection_force_n * (mu + math.tan(alpha)) / denom

  sf = mat.allowable_strain / max(max_strain, 1e-9)
  passes = sf >= 1.0
  if sf >= 1.5:
    rec = "PASS: comfortable strain margin for repeated assembly cycles."
  elif sf >= 1.0:
    rec = (
        "BORDERLINE PASS: increase beam length L or taper thickness for"
        " durability."
    )
  else:
    rec = (
        f"FAIL: strain {max_strain*100:.2f}% exceeds {mat.name} allowable"
        f" {mat.allowable_strain*100:.2f}%. Increase length L, reduce thickness"
        " h, taper beam, or switch to PETG/Nylon."
    )
  return SnapFitResult(
      material=mat.name,
      length_mm=round(length_mm, 3),
      thickness_mm=round(thickness_mm, 3),
      width_mm=round(width_mm, 3),
      deflection_mm=round(deflection_mm, 3),
      tapered=tapered,
      max_strain=round(max_strain, 6),
      allowable_strain=mat.allowable_strain,
      strain_safety_factor=round(sf, 3),
      deflection_force_n=round(deflection_force_n, 3),
      mating_force_n=round(mating_force_n, 3),
      passes_strain_limit=passes,
      recommendation=rec,
  )


def compute_chamfered_boss(
    size: str,
    boss_height_mm: float | None = None,
    use_insert: bool = True,
    wall_multiplier: float = 1.0,
) -> ChamferedBossSpec:
  """Sizes an FDM mounting boss with base fillet and top lead-in chamfer."""
  key = size.strip().upper()
  if not key.startswith("M"):
    key = f"M{key}"
  mult = max(0.85, float(wall_multiplier))

  if use_insert:
    if key not in HEAT_SET_INSERT_SPECS:
      raise ValueError(
          f"Unsupported heat-set insert size {size!r}; "
          f"supported: {sorted(HEAT_SET_INSERT_SPECS)}"
      )
    ins = HEAT_SET_INSERT_SPECS[key]
    wall = round(ins.min_wall_thickness_mm * mult, 3)
    hole_d = ins.hole_diameter_mm
    hole_depth = ins.hole_depth_mm
    boss_od = round(hole_d + 2.0 * wall, 3)
    height = round(
        max(boss_height_mm or (hole_depth + 1.5), hole_depth + 1.0), 3
    )
    chamfer = ins.lead_in_chamfer_mm
  else:
    if key not in ISO_SHCS_SPECS:
      raise ValueError(
          f"Unsupported metric thread size {size!r}; "
          f"supported: {sorted(ISO_SHCS_SPECS)}"
      )
    sc = ISO_SHCS_SPECS[key]
    hole_d = round(sc.nominal_d_mm - 0.15, 3)
    wall = round(max(1.6, 0.8 * sc.nominal_d_mm) * mult, 3)
    boss_od = round(hole_d + 2.0 * wall, 3)
    hole_depth = round(max(6.0, 2.5 * sc.nominal_d_mm), 3)
    height = round(
        max(boss_height_mm or (hole_depth + 1.5), hole_depth + 1.0), 3
    )
    chamfer = 0.4

  return ChamferedBossSpec(
      size=key,
      use_insert=use_insert,
      hole_diameter_mm=hole_d,
      hole_depth_mm=hole_depth,
      boss_od_mm=boss_od,
      boss_height_mm=height,
      wall_thickness_mm=wall,
      base_fillet_mm=round(min(2.0, wall * 0.6), 3),
      top_lead_in_chamfer_mm=chamfer,
  )


def _circle_holes(
    count: int,
    bcd_mm: float,
    diameter_mm: float,
    z_mm: float = 0.0,
    start_angle_deg: float = 0.0,
    thread: str = "",
    depth_mm: float | None = None,
    role: str = "mounting_hole",
) -> tuple[MountingHole, ...]:
  """Generates evenly spaced MountingHole specs around a bolt circle."""
  r = bcd_mm / 2.0
  holes = []
  for i in range(count):
    angle = math.radians(start_angle_deg + (360.0 * i / count))
    holes.append(
        MountingHole(
            x_mm=round(r * math.cos(angle), 4),
            y_mm=round(r * math.sin(angle), 4),
            z_mm=z_mm,
            diameter_mm=diameter_mm,
            thread=thread,
            depth_mm=depth_mm,
            role=role,
        )
    )
  return tuple(holes)


# ---------------------------------------------------------------------------
# Unified Maker / Robotics COTS Catalog
# ---------------------------------------------------------------------------
def _build_maker_parts_registry() -> dict[str, MakerPartSpec]:
  """Builds the canonical registry of datasheet-verified maker COTS parts."""
  parts: dict[str, MakerPartSpec] = {}

  # 1. Servos ----------------------------------------------------------------
  parts["sg90"] = MakerPartSpec(
      part_id="sg90",
      display_name="SG90 9g Micro Servo",
      category="servo",
      standard_or_manufacturer="TowerPro / Generic 9g Micro Servo",
      summary="22.5x12.0x22.7mm micro RC servo with 2x M2 ears @ 28.0mm pitch.",
      bbox=BoundingBox(-16.1, 16.1, -6.0, 6.0, 0.0, 29.0),
      mass_g=9.0,
      dimensions_mm={
          "body_x": 22.5,
          "body_y": 12.0,
          "body_z": 22.7,
          "flange_x": 32.2,
          "flange_y": 12.0,
          "flange_t": 2.5,
          "flange_z_bottom": 15.8,
          "hole_pitch_x": 28.0,
          "hole_d": 2.1,
          "gear_boss_x": 5.5,
          "gear_boss_od": 11.8,
          "gear_boss_h": 4.0,
          "spline_od": 4.6,
          "spline_h": 2.3,
          "cable_exit_x": -11.25,
          "cable_exit_z": 4.5,
      },
      mounting_holes=(
          MountingHole(-14.0, 0.0, 15.8, 2.1, thread="M2 clearance"),
          MountingHole(14.0, 0.0, 15.8, 2.1, thread="M2 clearance"),
      ),
      clearances_mm={
          "body_xy_clearance_mm": 0.3,
          "cable_relief_x_mm": 4.0,
          "horn_swing_radius_mm": 18.0,
      },
      electrical_or_mechanical={
          "voltage_v": 4.8,
          "stall_torque_nm": 0.176,
          "rotation_deg": 180.0,
      },
      keywords=("sg90", "servo", "micro servo", "9g", "towerpro", "actuator"),
      official_reference_url="https://www.towerpro.com.tw/product/sg90-7/",
      notes=("Datum at body center X/Y, bottom face Z=0; spline at X=+5.5mm.",),
  )

  parts["mg996r"] = MakerPartSpec(
      part_id="mg996r",
      display_name="MG996R Standard High-Torque Metal Gear Servo",
      category="servo",
      standard_or_manufacturer="TowerPro / Standard 40x20mm RC Servo",
      summary="40.7x19.7x42.9mm metal-gear servo, 4x M3 ears @ 49.0x10.0mm.",
      bbox=BoundingBox(-27.0, 27.0, -9.85, 9.85, 0.0, 49.0),
      mass_g=55.0,
      dimensions_mm={
          "body_x": 40.7,
          "body_y": 19.7,
          "body_z": 42.9,
          "flange_x": 54.0,
          "flange_y": 19.7,
          "flange_t": 2.5,
          "flange_z_bottom": 32.9,
          "hole_pitch_x": 49.0,
          "hole_pitch_y": 10.0,
          "hole_d": 4.0,
          "spline_x": 10.0,
          "spline_od": 6.0,
          "spline_teeth": 25,
          "spline_h": 6.1,
      },
      mounting_holes=(
          MountingHole(-24.5, -5.0, 32.9, 4.0, thread="M3/M4 clearance"),
          MountingHole(-24.5, 5.0, 32.9, 4.0, thread="M3/M4 clearance"),
          MountingHole(24.5, -5.0, 32.9, 4.0, thread="M3/M4 clearance"),
          MountingHole(24.5, 5.0, 32.9, 4.0, thread="M3/M4 clearance"),
      ),
      clearances_mm={
          "body_xy_clearance_mm": 0.4,
          "cable_relief_x_mm": 6.0,
          "horn_swing_radius_mm": 25.0,
      },
      electrical_or_mechanical={
          "voltage_v": 6.0,
          "stall_torque_nm": 1.08,
          "rotation_deg": 180.0,
          "stall_current_a": 2.5,
      },
      keywords=("mg996r", "mg995", "servo", "standard servo", "metal gear"),
      official_reference_url="https://www.towerpro.com.tw/product/mg996r/",
      notes=("25T Futaba-style output spline at X=+10.0mm, Z=42.9..49.0mm.",),
  )

  # 2. Motors & Drive --------------------------------------------------------
  parts["n20_gearmotor"] = MakerPartSpec(
      part_id="n20_gearmotor",
      display_name="N20 Micro Metal Gearmotor (3mm D-Shaft)",
      category="motor",
      standard_or_manufacturer="GA12-N20 Standard Micro Gearmotor",
      summary="12.0x10.0x24.0mm body with Ø3mm D-shaft (10mm) & 2x M1.6 holes.",
      bbox=BoundingBox(-6.0, 6.0, -5.0, 5.0, -2.0, 34.0),
      mass_g=10.0,
      dimensions_mm={
          "body_x": 12.0,
          "body_y": 10.0,
          "motor_z": 15.0,
          "gearbox_z": 9.0,
          "body_z_total": 24.0,
          "front_boss_od": 4.0,
          "front_boss_h": 1.0,
          "shaft_od": 3.0,
          "shaft_d_flat_mm": 2.5,
          "shaft_length_mm": 10.0,
          "rear_terminal_z": 2.0,
          "faceplate_hole_pitch_x": 9.0,
          "faceplate_hole_thread": "M1.6",
      },
      mounting_holes=(
          MountingHole(-4.5, 0.0, 24.0, 1.6, thread="M1.6", depth_mm=2.5),
          MountingHole(4.5, 0.0, 24.0, 1.6, thread="M1.6", depth_mm=2.5),
      ),
      clearances_mm={
          "clamping_sleeve_clearance_mm": 0.2,
          "rear_solder_clearance_mm": 5.0,
          "d_shaft_hub_clearance_mm": 0.15,
      },
      electrical_or_mechanical={
          "voltage_v": 6.0,
          "rated_torque_nm": 0.0785,
          "stall_current_a": 0.7,
      },
      keywords=("n20", "gearmotor", "motor", "micro metal", "d-shaft", "ga12"),
      official_reference_url=(
          "https://www.pololu.com/category/60/micro-metal-gearmotors"
      ),
      notes=("Datum at body X/Y center, rear motor face Z=0, shaft along +Z.",),
  )

  parts["gt2_20t_pulley"] = MakerPartSpec(
      part_id="gt2_20t_pulley",
      display_name="GT2 20-Tooth Timing Pulley (2mm Pitch, 5mm Bore)",
      category="drive",
      standard_or_manufacturer="Gates GT2-2MR Standard (20T, 6mm Belt)",
      summary=(
          "20T GT2 pulley, PD=12.7324mm, OD=12.22mm, 5mm bore, 4x M3 mount."
      ),
      bbox=BoundingBox(-10.5, 10.5, -10.5, 10.5, 0.0, 16.0),
      mass_g=7.1,
      dimensions_mm={
          "teeth": 20,
          "belt_pitch_mm": 2.0,
          "pitch_diameter_mm": 12.7324,
          "outer_diameter_mm": 12.22,
          "root_diameter_mm": 10.72,
          "belt_track_width_mm": 7.0,
          "belt_width_mm": 6.0,
          "flange_od_mm": 16.0,
          "mount_flange_od_mm": 21.0,
          "overall_height_mm": 16.0,
          "bore_id_mm": 5.0,
          "mount_bcd_mm": 14.0,
      },
      mounting_holes=_circle_holes(
          count=4,
          bcd_mm=14.0,
          diameter_mm=3.2,
          z_mm=0.0,
          start_angle_deg=45.0,
          thread="M3 clearance",
      ),
      clearances_mm={
          "bore_fit_clearance_mm": 0.05,
          "belt_radial_clearance_mm": 2.0,
      },
      electrical_or_mechanical={"belt_profile": "GT2-2mm"},
      keywords=("gt2", "pulley", "20t", "timing belt", "belt drive", "2gt"),
      official_reference_url="https://www.gates.com/",
      notes=("Pitch diameter = 20 * 2.0 / pi = 12.7324 mm.",),
  )

  parts["cubemars_ak60_6"] = MakerPartSpec(
      part_id="cubemars_ak60_6",
      display_name="CubeMars AK60-6 v1.1 Quasi-Direct Drive Actuator",
      category="actuator",
      standard_or_manufacturer="CubeMars (T-Motor) AK60-6",
      summary="Ø79.0x39.5mm 6:1 planetary QDD actuator, 368g, 24V CAN/UART.",
      bbox=BoundingBox(-39.5, 39.5, -39.5, 39.5, 0.0, 39.5),
      mass_g=368.0,
      dimensions_mm={
          "outer_od_mm": 79.0,
          "overall_height_mm": 39.5,
          "stator_bcd_mm": 68.0,
          "stator_hole_count": 6,
          "rotor_bcd_mm": 20.0,
          "rotor_hole_count": 6,
          "rotor_pilot_bore_mm": 9.0,
          "rotor_boss_od_mm": 28.0,
          "dowel_pin_d_mm": 3.0,
      },
      mounting_holes=(
          _circle_holes(
              count=6,
              bcd_mm=68.0,
              diameter_mm=3.0,
              z_mm=0.0,
              start_angle_deg=0.0,
              thread="M3x0.5",
              depth_mm=5.0,
              role="stator_mount",
          )
          + _circle_holes(
              count=6,
              bcd_mm=20.0,
              diameter_mm=3.0,
              z_mm=39.5,
              start_angle_deg=30.0,
              thread="M3x0.5",
              depth_mm=5.5,
              role="rotor_output",
          )
          + (
              MountingHole(10.0, 0.0, 39.5, 3.0, depth_mm=4.0, role="dowel"),
              MountingHole(-10.0, 0.0, 39.5, 3.0, depth_mm=4.0, role="dowel"),
          )
      ),
      clearances_mm={
          "radial_housing_clearance_mm": 0.5,
          "cable_exit_clearance_mm": 12.0,
      },
      electrical_or_mechanical={
          "gear_ratio": 6.0,
          "voltage_v": 24.0,
          "rated_torque_nm": 3.0,
          "peak_torque_nm": 9.0,
          "interface": "CAN / UART",
      },
      keywords=(
          "cubemars",
          "ak60-6",
          "ak60",
          "qdd",
          "bldc",
          "planetary",
          "actuator",
      ),
      official_reference_url="https://www.cubemars.com/",
      notes=("Datum at rear stator face Z=0; output flange at Z=+39.5mm.",),
  )

  # 3. Bearings --------------------------------------------------------------
  parts["bearing_608"] = MakerPartSpec(
      part_id="bearing_608",
      display_name="608-2RS / 608ZZ Deep Groove Ball Bearing (8x22x7mm)",
      category="bearing",
      standard_or_manufacturer="ISO 15 / DIN 625-1 (608)",
      summary="8mm bore x 22mm OD x 7mm width standard skate/robotics bearing.",
      bbox=BoundingBox(-11.0, 11.0, -11.0, 11.0, 0.0, 7.0),
      mass_g=12.0,
      dimensions_mm={
          "id_mm": 8.0,
          "od_mm": 22.0,
          "width_mm": 7.0,
          "chamfer_min_mm": 0.3,
          "shaft_shoulder_min_mm": 10.0,
          "housing_shoulder_max_mm": 19.6,
      },
      clearances_mm={
          "fdm_housing_press_fit_od_mm": 22.15,
          "fdm_shaft_sliding_fit_id_mm": 7.9,
      },
      electrical_or_mechanical={
          "dynamic_load_cr_n": 3450.0,
          "static_load_c0r_n": 1370.0,
          "limiting_speed_rpm": 34000,
      },
      keywords=("608", "608zz", "608-2rs", "bearing", "ball bearing", "8x22x7"),
      official_reference_url="https://www.skf.com/",
      notes=("Standard ISO 15 Series 60 deep groove ball bearing.",),
  )

  parts["bearing_625zz"] = MakerPartSpec(
      part_id="bearing_625zz",
      display_name="625ZZ Miniature Deep Groove Ball Bearing (5x16x5mm)",
      category="bearing",
      standard_or_manufacturer="ISO 15 / DIN 625-1 (625ZZ)",
      summary="5mm bore x 16mm OD x 5mm width shielded ball bearing.",
      bbox=BoundingBox(-8.0, 8.0, -8.0, 8.0, 0.0, 5.0),
      mass_g=5.0,
      dimensions_mm={
          "id_mm": 5.0,
          "od_mm": 16.0,
          "width_mm": 5.0,
          "chamfer_min_mm": 0.3,
          "shaft_shoulder_min_mm": 7.4,
          "shaft_shoulder_max_mm": 8.3,
          "housing_shoulder_max_mm": 13.6,
      },
      clearances_mm={
          "fdm_housing_press_fit_od_mm": 16.15,
          "fdm_shaft_sliding_fit_id_mm": 4.9,
      },
      electrical_or_mechanical={
          "dynamic_load_cr_n": 1140.0,
          "static_load_c0r_n": 380.0,
      },
      keywords=("625", "625zz", "625-2rs", "bearing", "5x16x5"),
      official_reference_url="https://www.skf.com/",
      notes=("Common 5mm-shaft idler and gimbal bearing.",),
  )

  parts["bearing_6806_2rs"] = MakerPartSpec(
      part_id="bearing_6806_2rs",
      display_name="6806-2RS Thin-Section Ball Bearing (30x42x7mm)",
      category="bearing",
      standard_or_manufacturer="ISO 15 / DIN 625-1 (6806-2RS)",
      summary="30mm bore x 42mm OD x 7mm width thin-section sealed bearing.",
      bbox=BoundingBox(-21.0, 21.0, -21.0, 21.0, 0.0, 7.0),
      mass_g=26.0,
      dimensions_mm={
          "id_mm": 30.0,
          "od_mm": 42.0,
          "width_mm": 7.0,
          "chamfer_min_mm": 0.3,
          "shaft_shoulder_min_mm": 32.0,
          "shaft_shoulder_max_mm": 33.2,
          "housing_shoulder_min_mm": 38.8,
          "housing_shoulder_max_mm": 40.0,
      },
      clearances_mm={
          "fdm_housing_press_fit_od_mm": 42.15,
          "fdm_shaft_sliding_fit_id_mm": 29.85,
      },
      electrical_or_mechanical={
          "dynamic_load_cr_n": 4700.0,
          "static_load_c0r_n": 3650.0,
      },
      keywords=(
          "6806",
          "6806-2rs",
          "61806",
          "thin section",
          "bearing",
          "30x42x7",
      ),
      official_reference_url="https://www.skf.com/",
      notes=("Thin-section bearing ideal for hollow-shaft robot joints.",),
  )

  # 4. Fasteners & FDM Rules -------------------------------------------------
  for size_key, sc in ISO_SHCS_SPECS.items():
    pid = "iso_shcs_" + size_key.lower().replace(".", "_")
    r_head = sc.head_od_mm / 2.0
    parts[pid] = MakerPartSpec(
        part_id=pid,
        display_name=f"ISO 4762 {size_key} Socket Head Cap Screw",
        category="fastener",
        standard_or_manufacturer="ISO 4762 / DIN 912",
        summary=(
            f"{size_key}x{sc.pitch_mm} SHCS, head Ø{sc.head_od_mm}x"
            f"{sc.head_height_mm}mm, default L={sc.default_length_mm}mm."
        ),
        bbox=BoundingBox(
            -r_head,
            r_head,
            -r_head,
            r_head,
            -sc.default_length_mm,
            sc.head_height_mm,
        ),
        mass_g=round(
            7.85e-3
            * (
                math.pi * (sc.head_od_mm / 2.0) ** 2 * sc.head_height_mm
                + math.pi * (sc.nominal_d_mm / 2.0) ** 2 * sc.default_length_mm
            ),
            2,
        ),
        dimensions_mm=dataclasses.asdict(sc),
        clearances_mm={
            "close_clearance_hole_mm": sc.clearance_close_mm,
            "normal_clearance_hole_mm": sc.clearance_normal_mm,
            "loose_clearance_hole_mm": sc.clearance_loose_mm,
            "counterbore_od_mm": sc.counterbore_od_mm,
            "counterbore_depth_mm": sc.counterbore_depth_mm,
            "tap_drill_mm": sc.tap_drill_mm,
        },
        keywords=(
            pid,
            size_key.lower(),
            "shcs",
            "socket head",
            "iso 4762",
            "din 912",
            "bolt",
            "screw",
            "fastener",
        ),
        notes=(
            (
                "Under-head seating face is Z=0; head extends +Z, shank"
                " extends -Z."
            ),
        ),
    )

  for size_key, ins in HEAT_SET_INSERT_SPECS.items():
    pid = "heat_set_insert_" + size_key.lower().replace(".", "_")
    r_od = ins.outer_od_mm / 2.0
    parts[pid] = MakerPartSpec(
        part_id=pid,
        display_name=f"{size_key} Tapered Brass Heat-Set Insert",
        category="fastener",
        standard_or_manufacturer="Generic Tapered Ultrasonic/Heat-Set Brass",
        summary=(
            f"{ins.thread} brass insert, OD {ins.outer_od_mm}mm,"
            f" L={ins.length_mm}mm, recommended FDM hole"
            f" Ø{ins.hole_diameter_mm}mm."
        ),
        bbox=BoundingBox(-r_od, r_od, -r_od, r_od, -ins.length_mm, 0.0),
        mass_g=round(
            8.5e-3
            * math.pi
            * ((ins.outer_od_mm / 2.0) ** 2 - (ins.hole_diameter_mm / 3.0) ** 2)
            * ins.length_mm,
            2,
        ),
        dimensions_mm=dataclasses.asdict(ins),
        clearances_mm={
            "recommended_hole_d_mm": ins.hole_diameter_mm,
            "recommended_hole_depth_mm": ins.hole_depth_mm,
            "min_boss_od_mm": ins.min_boss_od_mm,
            "min_wall_thickness_mm": ins.min_wall_thickness_mm,
        },
        keywords=(
            pid,
            size_key.lower(),
            "heat set",
            "heat-set",
            "threaded insert",
            "brass insert",
            "fdm",
        ),
        notes=("Top flush surface at Z=0; body extends into boss along -Z.",),
    )

  parts["fdm_clearance_rules"] = MakerPartSpec(
      part_id="fdm_clearance_rules",
      display_name="FDM Design Rules & Calibration Reference (0.4mm Nozzle)",
      category="fdm_rules",
      standard_or_manufacturer="GemCAD Maker Additive DFM Baseline",
      summary=(
          "Parametric FDM rules: XY/Z clearances, teardrop holes, cantilever "
          "snap-fits, chamfered bosses, and 10 polymer material specs."
      ),
      bbox=BoundingBox(-20.0, 20.0, -15.0, 15.0, 0.0, 10.0),
      mass_g=8.0,
      dimensions_mm={
          "nozzle_diameter_mm": 0.4,
          "layer_height_mm": 0.2,
          "materials": sorted(FDM_MATERIALS.keys()),
          "offsets": dict(FDM_CLEARANCE_OFFSETS),
      },
      clearances_mm=dict(FDM_CLEARANCE_OFFSETS),
      keywords=(
          "fdm",
          "3d print",
          "clearance",
          "teardrop",
          "snap fit",
          "boss",
          "overhang",
          "tolerance",
      ),
      notes=(
          (
              "Use compute_teardrop_hole(), compute_snap_fit_cantilever(), and "
              "compute_chamfered_boss() for parametric feature sizing."
          ),
      ),
  )

  # 5. Electronics & Robotics Modules ----------------------------------------
  parts["raspberrypi_pi_5"] = MakerPartSpec(
      part_id="raspberrypi_pi_5",
      display_name="Raspberry Pi 5 Single-Board Computer",
      category="electronics",
      standard_or_manufacturer=(
          "Raspberry Pi Ltd. (Official Mechanical Drawing)"
      ),
      summary=(
          "85.0x56.0mm PCB (88.5x57.63x18.95mm overall), 4x M2.5 @ 58x49mm."
      ),
      bbox=BoundingBox(-42.5, 46.0, -29.63, 28.0, -1.42, 17.53),
      mass_g=46.0,
      dimensions_mm={
          "pcb_x": 85.0,
          "pcb_y": 56.0,
          "pcb_t": 1.276,
          "pcb_corner_r": 3.0,
          "mount_pitch_x": 58.0,
          "mount_pitch_y": 49.0,
          "mount_hole_d": 2.7,
          "cooler_hole_pitch_x": 58.0,
          "cooler_hole_pitch_y": 37.0,
          "gpio_pin_count": 40,
          "max_component_z_above_pcb": 16.25,
          "max_component_z_below_pcb": 1.42,
      },
      mounting_holes=(
          MountingHole(-39.0, -24.5, 0.0, 2.7, thread="M2.5 clearance"),
          MountingHole(19.0, -24.5, 0.0, 2.7, thread="M2.5 clearance"),
          MountingHole(-39.0, 24.5, 0.0, 2.7, thread="M2.5 clearance"),
          MountingHole(19.0, 24.5, 0.0, 2.7, thread="M2.5 clearance"),
      ),
      clearances_mm={
          "pcb_edge_clearance_mm": 0.5,
          "usb_eth_port_overhang_x_mm": 3.5,
          "micro_hdmi_usbc_overhang_y_mm": 1.63,
          "active_cooler_z_clearance_mm": 22.0,
      },
      electrical_or_mechanical={
          "supply_v": 5.0,
          "max_current_a": 5.0,
          "ports": (
              "USB-C PD, 2x micro-HDMI, 2x USB3, 2x USB2, GbE, PCIe, 2x MIPI"
          ),
      },
      keywords=(
          "raspberry pi",
          "pi 5",
          "rpi5",
          "raspberrypi",
          "sbc",
          "computer",
      ),
      official_reference_url="https://www.raspberrypi.com/documentation/computers/raspberry-pi-5.html",
      notes=(
          (
              "PCB center at (0,0), bottom of PCB at Z=0; cooler holes at "
              "(-39,-18.5) and (19,18.5) must remain unobstructed."
          ),
      ),
  )

  parts["realsense_d435i"] = MakerPartSpec(
      part_id="realsense_d435i",
      display_name="Intel RealSense D435i Depth Camera (with IMU)",
      category="sensor",
      standard_or_manufacturer="Intel RealSense (D400 Series Datasheet)",
      summary=(
          "90.0x25.0x25.0mm stadium depth camera, 2x rear M3 @ 45mm + 1/4-20."
      ),
      bbox=BoundingBox(0.0, 25.0, -45.0, 45.0, -12.5, 12.5),
      mass_g=72.0,
      dimensions_mm={
          "length_y": 90.0,
          "depth_x": 25.0,
          "height_z": 25.0,
          "end_radius": 12.5,
          "stereo_baseline_mm": 50.0,
          "rear_m3_pitch_y": 45.0,
          "rear_m3_max_depth_mm": 3.0,
          "tripod_x": 12.5,
          "tripod_thread": "1/4-20 UNC",
          "usbc_side": "-Y",
      },
      mounting_holes=(
          MountingHole(
              0.0, -22.5, 0.0, 3.0, thread="M3x0.5", depth_mm=3.0, axis="X"
          ),
          MountingHole(
              0.0, 22.5, 0.0, 3.0, thread="M3x0.5", depth_mm=3.0, axis="X"
          ),
          MountingHole(
              12.5,
              0.0,
              -12.5,
              6.35,
              thread="1/4-20 UNC",
              depth_mm=4.5,
              axis="Z",
          ),
      ),
      clearances_mm={
          "fov_horizontal_deg": 87.0,
          "fov_vertical_deg": 58.0,
          "usbc_plug_clearance_y_mm": 18.0,
          "front_glass_keepout_mm": 5.0,
      },
      electrical_or_mechanical={
          "interface": "USB-C 3.2 Gen 1",
          "imu": "6-DoF BMI055",
      },
      keywords=(
          "realsense",
          "d435i",
          "d435",
          "depth camera",
          "stereo camera",
          "rgbd",
          "intel",
      ),
      official_reference_url=(
          "https://www.intelrealsense.com/depth-camera-d435i/"
      ),
      notes=(
          (
              "Rear mounting plane at X=0, camera looks along +X; never exceed "
              "3.0mm thread engagement into rear M3 bosses."
          ),
      ),
  )

  parts["xiao_esp32s3_sense"] = MakerPartSpec(
      part_id="xiao_esp32s3_sense",
      display_name="Seeed Studio XIAO ESP32S3 Sense (with Camera Shield)",
      category="electronics",
      standard_or_manufacturer="Seeed Studio XIAO Series",
      summary=(
          "21.0x17.8mm MCU + camera shield (22.5x17.8x15.0mm overall, 11g)."
      ),
      bbox=BoundingBox(-12.0, 10.5, -8.9, 8.9, 0.0, 15.0),
      mass_g=11.0,
      dimensions_mm={
          "pcb_x": 21.0,
          "pcb_y": 17.8,
          "pcb_t": 1.2,
          "usbc_overhang_neg_x": 1.5,
          "shield_total_z": 15.0,
          "camera_barrel_od": 8.0,
          "camera_center_x": -4.5,
          "camera_center_y": 0.0,
          "pin_pitch_mm": 2.54,
          "pin_row_spacing_y": 15.24,
          "pins_per_row": 7,
      },
      clearances_mm={
          "cradle_xy_clearance_mm": 0.25,
          "lens_aperture_od_mm": 8.6,
          "usbc_cable_clearance_mm": 14.0,
          "antenna_keepout_mm": 5.0,
      },
      electrical_or_mechanical={
          "mcu": "ESP32-S3R8",
          "camera": "OV2640 / OV5640",
          "voltage_v": 5.0,
      },
      keywords=(
          "xiao",
          "esp32s3",
          "esp32",
          "seeed",
          "sense",
          "camera",
          "microcontroller",
      ),
      official_reference_url=(
          "https://wiki.seeedstudio.com/xiao_esp32s3_getting_started/"
      ),
      notes=(
          "No PCB mounting holes — retain via perimeter cradle or headers.",
      ),
  )

  parts["buck_5v5a"] = MakerPartSpec(
      part_id="buck_5v5a",
      display_name="XL4015 5V 5A DC-DC Buck Converter Module",
      category="electronics",
      standard_or_manufacturer="Generic XL4015E1 5A Step-Down Module",
      summary="51.0x26.3x14.0mm 5V/5A buck board with 2x diagonal M3 holes.",
      bbox=BoundingBox(-25.5, 25.5, -13.15, 13.15, -1.2, 14.0),
      mass_g=19.0,
      dimensions_mm={
          "pcb_x": 51.0,
          "pcb_y": 26.3,
          "pcb_t": 1.6,
          "top_height_z": 14.0,
          "bottom_solder_protrusion_z": 1.2,
          "hole_dx": 44.0,
          "hole_dy": 20.0,
          "hole_d": 3.2,
      },
      mounting_holes=(
          MountingHole(-22.0, 10.0, 0.0, 3.2, thread="M3 clearance"),
          MountingHole(22.0, -10.0, 0.0, 3.2, thread="M3 clearance"),
      ),
      clearances_mm={
          "bottom_standoff_min_mm": 2.5,
          "thermal_airflow_z_mm": 8.0,
      },
      electrical_or_mechanical={
          "ic": "XL4015E1",
          "vin_range_v": "4.0 - 38.0",
          "vout_v": 5.1,
          "iout_max_a": 5.0,
          "fsw_khz": 180.0,
      },
      keywords=("buck", "xl4015", "5v 5a", "dcdc", "regulator", "power module"),
      notes=("2 diagonal M3 holes at (-22, +10) and (+22, -10) mm.",),
  )

  parts["xt60e_m"] = MakerPartSpec(
      part_id="xt60e_m",
      display_name="Amass XT60E-M Panel-Mount Male Power Connector",
      category="connector",
      standard_or_manufacturer="Amass Electronics (XT60E-M)",
      summary="29.0x18.0mm flange, 2x M2.5 holes @ 25.0mm pitch, 60A/500V DC.",
      bbox=BoundingBox(-14.5, 14.5, -9.0, 9.0, -8.5, 10.0),
      mass_g=8.5,
      dimensions_mm={
          "flange_x": 29.0,
          "flange_y": 18.0,
          "flange_t": 3.0,
          "front_body_z": 10.0,
          "rear_solder_cup_z": 8.5,
          "hole_pitch_x": 25.0,
          "hole_d": 2.7,
          "panel_cutout_x": 16.4,
          "panel_cutout_y": 15.5,
      },
      mounting_holes=(
          MountingHole(-12.5, 0.0, 0.0, 2.7, thread="M2.5 clearance"),
          MountingHole(12.5, 0.0, 0.0, 2.7, thread="M2.5 clearance"),
      ),
      clearances_mm={
          "panel_cutout_x_mm": 16.4,
          "panel_cutout_y_mm": 15.5,
          "rear_wire_bend_z_mm": 15.0,
      },
      electrical_or_mechanical={
          "rated_current_a": 30.0,
          "peak_current_a": 60.0,
          "rated_voltage_v": 500.0,
      },
      keywords=(
          "xt60",
          "xt60e",
          "xt60e-m",
          "connector",
          "battery",
          "panel mount",
      ),
      official_reference_url="https://www.china-amass.com/",
      notes=("Panel seating face at Z=0; shroud extends +Z, solder cups -Z.",),
  )

  parts["potentiometer_wh148"] = MakerPartSpec(
      part_id="potentiometer_wh148",
      display_name="WH148 Panel-Mount Rotary Potentiometer (Ø16.8mm, M7)",
      category="electronics",
      standard_or_manufacturer="WH148 Standard Rotary Potentiometer",
      summary="Ø16.8mm body, M7x0.75 bushing (Ø7.4mm hole), 6mm knurled shaft.",
      bbox=BoundingBox(-8.4, 8.4, -13.2, 8.4, -8.5, 19.0),
      mass_g=8.5,
      dimensions_mm={
          "body_od": 16.8,
          "body_h": 8.5,
          "bushing_thread": "M7x0.75",
          "bushing_od": 7.0,
          "bushing_h": 6.5,
          "shaft_od": 6.0,
          "shaft_spline": "T18 knurled",
          "shaft_total_h_above_panel": 15.0,
          "anti_rotation_tab_y": 5.8,
          "anti_rotation_tab_w": 1.6,
          "anti_rotation_tab_t": 0.6,
          "anti_rotation_tab_h": 1.8,
          "pin_pitch_mm": 5.0,
          "pin_count": 3,
      },
      mounting_holes=(
          MountingHole(0.0, 0.0, 0.0, 7.4, thread="M7x0.75 panel clearance"),
          MountingHole(0.0, 5.8, 0.0, 2.0, role="anti_rotation_tab_slot"),
      ),
      clearances_mm={
          "panel_hole_d_mm": 7.4,
          "max_panel_thickness_mm": 3.5,
          "knob_clearance_od_mm": 18.0,
      },
      electrical_or_mechanical={"rotation_deg": 300.0},
      keywords=("wh148", "potentiometer", "rotary", "knob", "dial", "pot"),
      notes=("Panel back surface at Z=0; body extends -Z, shaft extends +Z.",),
  )

  parts["oled_1_3_i2c"] = MakerPartSpec(
      part_id="oled_1_3_i2c",
      display_name='1.3" SH1106 128x64 I2C OLED Display Module',
      category="electronics",
      standard_or_manufacturer='Generic 1.3" I2C OLED (SH1106 4-Pin)',
      summary=(
          "35.4x33.5x1.6mm PCB, 29.42x14.70mm active area, 4x M2 @ 30x28mm."
      ),
      bbox=BoundingBox(-17.7, 17.7, -16.75, 16.75, -6.0, 3.0),
      mass_g=5.5,
      dimensions_mm={
          "pcb_x": 35.4,
          "pcb_y": 33.5,
          "pcb_t": 1.6,
          "glass_x": 34.5,
          "glass_y": 23.0,
          "glass_z_above_pcb": 1.4,
          "active_area_x": 29.42,
          "active_area_y": 14.70,
          "bezel_window_x": 30.4,
          "bezel_window_y": 15.7,
          "hole_pitch_x": 30.0,
          "hole_pitch_y": 28.0,
          "hole_d": 2.2,
          "header_y": 14.2,
          "header_pin_pitch": 2.54,
          "header_pins": 4,
      },
      mounting_holes=(
          MountingHole(-15.0, -14.0, 0.0, 2.2, thread="M2 clearance"),
          MountingHole(15.0, -14.0, 0.0, 2.2, thread="M2 clearance"),
          MountingHole(-15.0, 14.0, 0.0, 2.2, thread="M2 clearance"),
          MountingHole(15.0, 14.0, 0.0, 2.2, thread="M2 clearance"),
      ),
      clearances_mm={
          "bezel_window_x_mm": 30.4,
          "bezel_window_y_mm": 15.7,
          "rear_header_clearance_z_mm": 8.0,
      },
      electrical_or_mechanical={
          "driver_ic": "SH1106",
          "resolution": "128x64",
          "interface": "I2C (0x3C / 0x3D)",
          "voltage_v": 3.3,
      },
      keywords=("oled", "sh1106", "1.3", "display", "i2c", "screen", "128x64"),
      notes=("PCB bottom face at Z=0; display glass at Z=1.6..3.0mm.",),
  )

  return parts


MAKER_PARTS: dict[str, MakerPartSpec] = _build_maker_parts_registry()
