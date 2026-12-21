"""Manufacturing process tolerance and wall-thickness profiles for `cad_checks`.

Stdlib-only, harness-agnostic profile definitions covering general
(measurement-only), subtractive (CNC), forming (sheet metal, extrusion),
molding/casting (injection molding, die casting, casting), composite, additive
(FDM, SLA, SLS, MJF), and COTS/fastener parts.

Design principle: never silently assume FDM 3D printing when no process is
specified. Unspecified / `'general'` mode reports raw geometry measurements
without imposing arbitrary pass/fail cutoffs, and every profile limit can be
overridden explicitly by caller-supplied engineering requirements.
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import math
import re
import types


@dataclasses.dataclass(frozen=True)
class ProcessProfile:
  """Dimensional and manufacturability bounds for one manufacturing process.

  Attributes:
    process: Canonical lowercase process identifier (e.g., `'general'`, `'cnc'`,
      `'injection_molding'`, `'fdm'`).
    static_clearance_mm: Nominal static assembly clearance in mm (`0.0` when
      process is unspecified).
    rom_gap_mm: Minimum moving-part range-of-motion clearance in mm.
    min_wall_mm: Baseline heuristic minimum wall thickness (1st percentile) in
      mm (`0.0` for measurement-only / COTS / fastener).
    max_wall_mm: Optional upper wall thickness bound (e.g., sheet metal or
      injection molding), or `None` when unbounded.
    requires_bed_overhang_check: True when the process prints on a build plate
      and requires downward-facing overhang checks (`fdm`, `sla`).
    requires_sharp_sliver_check: True when acute convex knife-edge slivers (<35
      deg) are a primary process defect (additive processes).
    default_max_overhang_deg: Default maximum unsupported overhang angle from
      vertical in degrees for bed-printed processes.
    check_uniform_gauge: True when parts must maintain uniform sheet gauge.
    is_measurement_only: True when no process-specific pass/fail cutoffs should
      be enforced unless explicitly overridden by the caller.
  """

  process: str
  static_clearance_mm: float
  rom_gap_mm: float
  min_wall_mm: float
  max_wall_mm: float | None = None
  requires_bed_overhang_check: bool = False
  requires_sharp_sliver_check: bool = False
  default_max_overhang_deg: float = 45.0
  check_uniform_gauge: bool = False
  is_measurement_only: bool = False


CNC_METAL_MIN_WALL_MM = 0.80
CNC_PLASTIC_MIN_WALL_MM = 1.20
SHEET_METAL_MIN_WALL_MM = 0.80
SHEET_METAL_MAX_WALL_MM = 6.00
INJECTION_MOLDING_MIN_WALL_MM = 0.80
INJECTION_MOLDING_MAX_WALL_MM = 4.50

CUSTOM_PROCESSES: tuple[str, ...] = (
    "general",
    "cnc",
    "sheet_metal",
    "injection_molding",
    "die_casting",
    "casting",
    "extrusion",
    "pultruded_cf",
    "fdm",
    "sla",
    "sls",
    "mjf",
)

ALL_PROCESSES: tuple[str, ...] = CUSTOM_PROCESSES + ("cots", "fastener")

PROCESS_PROFILES: Mapping[str, ProcessProfile] = types.MappingProxyType({
    "general": ProcessProfile(
        process="general",
        static_clearance_mm=0.0,
        rom_gap_mm=0.0,
        min_wall_mm=0.0,
        is_measurement_only=True,
    ),
    "cnc": ProcessProfile(
        process="cnc",
        static_clearance_mm=0.10,
        rom_gap_mm=0.20,
        min_wall_mm=CNC_METAL_MIN_WALL_MM,
    ),
    "sheet_metal": ProcessProfile(
        process="sheet_metal",
        static_clearance_mm=0.20,
        rom_gap_mm=0.35,
        min_wall_mm=SHEET_METAL_MIN_WALL_MM,
        max_wall_mm=SHEET_METAL_MAX_WALL_MM,
        check_uniform_gauge=True,
    ),
    "injection_molding": ProcessProfile(
        process="injection_molding",
        static_clearance_mm=0.15,
        rom_gap_mm=0.25,
        min_wall_mm=INJECTION_MOLDING_MIN_WALL_MM,
        max_wall_mm=INJECTION_MOLDING_MAX_WALL_MM,
    ),
    "die_casting": ProcessProfile(
        process="die_casting",
        static_clearance_mm=0.20,
        rom_gap_mm=0.35,
        min_wall_mm=1.00,
    ),
    "casting": ProcessProfile(
        process="casting",
        static_clearance_mm=0.30,
        rom_gap_mm=0.50,
        min_wall_mm=2.50,
    ),
    "extrusion": ProcessProfile(
        process="extrusion",
        static_clearance_mm=0.20,
        rom_gap_mm=0.30,
        min_wall_mm=1.00,
    ),
    "pultruded_cf": ProcessProfile(
        process="pultruded_cf",
        static_clearance_mm=0.15,
        rom_gap_mm=0.25,
        min_wall_mm=0.80,
    ),
    "fdm": ProcessProfile(
        process="fdm",
        static_clearance_mm=0.30,
        rom_gap_mm=0.50,
        min_wall_mm=1.20,
        requires_bed_overhang_check=True,
        requires_sharp_sliver_check=True,
        default_max_overhang_deg=45.0,
    ),
    "sla": ProcessProfile(
        process="sla",
        static_clearance_mm=0.20,
        rom_gap_mm=0.30,
        min_wall_mm=0.80,
        requires_bed_overhang_check=True,
        requires_sharp_sliver_check=True,
        default_max_overhang_deg=45.0,
    ),
    "sls": ProcessProfile(
        process="sls",
        static_clearance_mm=0.20,
        rom_gap_mm=0.30,
        min_wall_mm=0.80,
        requires_sharp_sliver_check=True,
    ),
    "mjf": ProcessProfile(
        process="mjf",
        static_clearance_mm=0.20,
        rom_gap_mm=0.30,
        min_wall_mm=0.80,
        requires_sharp_sliver_check=True,
    ),
    "cots": ProcessProfile(
        process="cots",
        static_clearance_mm=0.10,
        rom_gap_mm=0.20,
        min_wall_mm=0.0,
        is_measurement_only=True,
    ),
    "fastener": ProcessProfile(
        process="fastener",
        static_clearance_mm=0.10,
        rom_gap_mm=0.20,
        min_wall_mm=0.0,
        is_measurement_only=True,
    ),
})

PROCESS_ALIASES: Mapping[str, str] = types.MappingProxyType({
    "general": "general",
    "unspecified": "general",
    "auto": "general",
    "none": "general",
    "generic": "general",
    "fdm": "fdm",
    "fff": "fdm",
    "3d_printed": "fdm",
    "3d_printed_fdm": "fdm",
    "sla": "sla",
    "resin": "sla",
    "sls": "sls",
    "mjf": "mjf",
    "sheet_metal": "sheet_metal",
    "sheetmetal": "sheet_metal",
    "stamped": "sheet_metal",
    "cnc": "cnc",
    "machined": "cnc",
    "machining": "cnc",
    "milled": "cnc",
    "turned": "cnc",
    "injection_molding": "injection_molding",
    "injection_mold": "injection_molding",
    "injection_molded": "injection_molding",
    "molded": "injection_molding",
    "molding": "injection_molding",
    "im": "injection_molding",
    "die_casting": "die_casting",
    "die_cast": "die_casting",
    "diecast": "die_casting",
    "hpdc": "die_casting",
    "casting": "casting",
    "cast": "casting",
    "sand_casting": "casting",
    "investment_casting": "casting",
    "extrusion": "extrusion",
    "extruded": "extrusion",
    "aluminum_extrusion": "extrusion",
    "pultruded_cf": "pultruded_cf",
    "cots": "cots",
    "fastener": "fastener",
    "hardware": "fastener",
})

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_ALPHA_DIGIT_SPLIT_RE = re.compile(r"[a-z]+|\d+")

_CNC_PLASTIC_OR_COMPOSITE_TOKENS: frozenset[str] = frozenset({
    "abs",
    "acetal",
    "acrylic",
    "aramid",
    "asa",
    "carbon",
    "cf",
    "cfrp",
    "composite",
    "cpvc",
    "delrin",
    "epoxy",
    "ertalyte",
    "fiberglass",
    "fr4",
    "g10",
    "g11",
    "garolite",
    "gfrp",
    "hdpe",
    "hips",
    "kevlar",
    "ldpe",
    "micarta",
    "nylon",
    "pa6",
    "pa11",
    "pa12",
    "pa46",
    "pa66",
    "pc",
    "peek",
    "pei",
    "pekk",
    "pet",
    "petg",
    "petp",
    "phenolic",
    "pla",
    "plastic",
    "pmma",
    "polycarbonate",
    "polymer",
    "polypropylene",
    "pom",
    "pp",
    "pps",
    "ppsu",
    "psu",
    "ptfe",
    "pvc",
    "pvdf",
    "resin",
    "teflon",
    "torlon",
    "tpe",
    "tpu",
    "uhmw",
    "uhmwpe",
    "ultem",
    "vespel",
})

_METAL_TOKENS: frozenset[str] = frozenset({
    "1018",
    "1020",
    "1045",
    "1095",
    "2024",
    "3003",
    "301",
    "304",
    "304l",
    "316",
    "316l",
    "410",
    "4130",
    "4140",
    "430",
    "5052",
    "5083",
    "6061",
    "6063",
    "7075",
    "a36",
    "al",
    "alu",
    "aluminium",
    "aluminum",
    "brass",
    "bronze",
    "copper",
    "crs",
    "cu",
    "duralumin",
    "fe",
    "galvanized",
    "hrs",
    "inconel",
    "iron",
    "magnesium",
    "metal",
    "monel",
    "nickel",
    "ss",
    "stainless",
    "steel",
    "sus",
    "ti",
    "ti6al4v",
    "titanium",
    "zinc",
})


def normalize_process_name(process: str) -> str:
  """Returns the canonical process identifier for `process`.

  Empty or whitespace-only strings normalize to `'general'` (measurement-only,
  never silently assuming FDM 3D printing).

  Args:
    process: User- or tool-supplied manufacturing process name.

  Returns:
    Canonical process key in `PROCESS_PROFILES`.

  Raises:
    ValueError: If `process` is non-empty and does not match a known profile.
  """
  cleaned = re.sub(r"[\s\-]+", "_", (process or "").strip().lower())
  if not cleaned:
    return "general"
  canonical = PROCESS_ALIASES.get(cleaned)
  if canonical is None:
    raise ValueError(
        f"Unknown manufacturing process {process!r}; expected one of:"
        f" {', '.join(ALL_PROCESSES)}."
    )
  return canonical


def _tokenize_material(material: str) -> frozenset[str]:
  """Extracts lowercase alphanumeric and alpha-digit split tokens."""
  low = (material or "").lower()
  raw_tokens = [tok for tok in _TOKEN_SPLIT_RE.split(low) if tok]
  tokens: set[str] = set(raw_tokens)
  for tok in raw_tokens:
    parts = _ALPHA_DIGIT_SPLIT_RE.findall(tok)
    if len(parts) > 1:
      tokens.update(parts)
  return frozenset(tokens)


def is_plastic_or_composite_material(material: str) -> bool:
  """Returns True when `material` names a polymer or composite rather than metal."""
  tokens = _tokenize_material(material)
  if not tokens:
    return False
  return bool(tokens & _CNC_PLASTIC_OR_COMPOSITE_TOKENS)


def is_known_metal_material(material: str) -> bool:
  """Returns True when `material` names a metal alloy without polymer tokens."""
  tokens = _tokenize_material(material)
  if not tokens:
    return False
  return bool(tokens & _METAL_TOKENS) and not bool(
      tokens & _CNC_PLASTIC_OR_COMPOSITE_TOKENS
  )


def resolve_process_profile(
    process: str = "general",
    material: str = "",
    *,
    min_wall_mm: float | None = None,
    max_wall_mm: float | None = None,
) -> ProcessProfile:
  """Resolves the effective `ProcessProfile` for `process` and `material`.

  Defaults to `'general'` (measurement-only) so non-3D-printed parts are never
  silently judged against FDM limits. Explicit `min_wall_mm` / `max_wall_mm`
  overrides always take precedence over baseline profile heuristics.

  For `cnc`, plastic/composite materials (`Delrin`, `POM`, `PEEK`, `PEI`,
  `Nylon`, `CFRP`, `CF30`, `FR4`, etc.) and unspecified empty materials use the
  conservative `1.20 mm` baseline unless a metal alloy is named or an explicit
  `min_wall_mm` override is passed.

  Args:
    process: Manufacturing process name or alias (default `'general'`).
    material: Optional engineering material string.
    min_wall_mm: Optional explicit minimum wall thickness override in mm.
    max_wall_mm: Optional explicit maximum wall thickness override in mm.

  Returns:
    Immutable `ProcessProfile` with effective bounds applied.

  Raises:
    ValueError: If `process` is unknown or numeric overrides are invalid.
  """
  canonical = normalize_process_name(process)
  eff = PROCESS_PROFILES[canonical]
  if canonical == "cnc" and (
      is_plastic_or_composite_material(material)
      or (
          not (material or "").strip() and not is_known_metal_material(material)
      )
  ):
    eff = dataclasses.replace(eff, min_wall_mm=CNC_PLASTIC_MIN_WALL_MM)

  updates: dict[str, object] = {}
  if min_wall_mm is not None:
    val = float(min_wall_mm)
    if not math.isfinite(val) or val < 0.0:
      raise ValueError(
          f"`min_wall_mm` must be finite and >= 0, got {min_wall_mm!r}."
      )
    updates["min_wall_mm"] = val
    if val > 0.0:
      updates["is_measurement_only"] = False
  if max_wall_mm is not None:
    val_max = float(max_wall_mm)
    if not math.isfinite(val_max) or val_max <= 0.0:
      raise ValueError(
          f"`max_wall_mm` must be finite and > 0, got {max_wall_mm!r}."
      )
    updates["max_wall_mm"] = val_max
    updates["is_measurement_only"] = False
  if updates:
    eff = dataclasses.replace(eff, **updates)  # type: ignore[arg-type]
  if eff.max_wall_mm is not None and eff.min_wall_mm > eff.max_wall_mm:
    raise ValueError(
        f"`min_wall_mm` ({eff.min_wall_mm}) cannot exceed `max_wall_mm`"
        f" ({eff.max_wall_mm})."
    )
  return eff
