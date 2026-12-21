"""Registry, search, and build API for the maker_cots library."""

from __future__ import annotations

import re
from typing import Any

from maker_cots import geometry
from maker_cots import specs


_PART_ALIASES: dict[str, str] = {
    "towerpro_sg90": "sg90",
    "micro_servo": "sg90",
    "towerpro_mg996r": "mg996r",
    "mg995": "mg996r",
    "n20": "n20_gearmotor",
    "n20_motor": "n20_gearmotor",
    "ga12_n20": "n20_gearmotor",
    "gt2": "gt2_20t_pulley",
    "gt2_20t": "gt2_20t_pulley",
    "ak60": "cubemars_ak60_6",
    "ak60_6": "cubemars_ak60_6",
    "cubemars_ak60": "cubemars_ak60_6",
    "608": "bearing_608",
    "608zz": "bearing_608",
    "608_2rs": "bearing_608",
    "625": "bearing_625zz",
    "625zz": "bearing_625zz",
    "6806": "bearing_6806_2rs",
    "6806_2rs": "bearing_6806_2rs",
    "rpi5": "raspberrypi_pi_5",
    "pi5": "raspberrypi_pi_5",
    "raspberry_pi_5": "raspberrypi_pi_5",
    "d435i": "realsense_d435i",
    "d435": "realsense_d435i",
    "intel_realsense_d435i": "realsense_d435i",
    "xiao": "xiao_esp32s3_sense",
    "xiao_esp32s3": "xiao_esp32s3_sense",
    "esp32s3_sense": "xiao_esp32s3_sense",
    "buck_converter_5v5a": "buck_5v5a",
    "xl4015": "buck_5v5a",
    "xt60": "xt60e_m",
    "xt60e": "xt60e_m",
    "xt60e_m_charge_port": "xt60e_m",
    "wh148": "potentiometer_wh148",
    "oled": "oled_1_3_i2c",
    "sh1106": "oled_1_3_i2c",
    "oled_1_3": "oled_1_3_i2c",
    "fdm": "fdm_clearance_rules",
    "fdm_rules": "fdm_clearance_rules",
}

for _sz in ("m2", "m2_5", "m3", "m4", "m5", "m6", "m8"):
  _PART_ALIASES[f"{_sz}_shcs"] = f"iso_shcs_{_sz}"
  _PART_ALIASES[f"shcs_{_sz}"] = f"iso_shcs_{_sz}"
for _sz in ("m2", "m2_5", "m3", "m4", "m5"):
  _PART_ALIASES[f"{_sz}_insert"] = f"heat_set_insert_{_sz}"
  _PART_ALIASES[f"insert_{_sz}"] = f"heat_set_insert_{_sz}"


def _normalize_id(text: str) -> str:
  return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def resolve_part_id(part_id: str) -> str | None:
  """Resolves an exact or aliased part_id into a canonical MAKER_PARTS key."""
  norm = _normalize_id(part_id)
  if norm in specs.MAKER_PARTS:
    return norm
  if norm in _PART_ALIASES:
    return _PART_ALIASES[norm]
  # Handle M2.5 style dots -> m2_5
  if norm.replace("_", "") in _PART_ALIASES:
    return _PART_ALIASES[norm.replace("_", "")]
  return None


def list_maker_parts(category: str | None = None) -> list[dict[str, Any]]:
  """Lists all registered maker_cots parts, optionally filtered by category."""
  cat_filter = category.strip().lower() if category else None
  results: list[dict[str, Any]] = []
  for spec in specs.MAKER_PARTS.values():
    if cat_filter and spec.category.lower() != cat_filter:
      continue
    results.append({
        "part_id": spec.part_id,
        "display_name": spec.display_name,
        "category": spec.category,
        "standard_or_manufacturer": spec.standard_or_manufacturer,
        "mass_g": spec.mass_g,
        "size_mm": [
            spec.bbox.size_x_mm,
            spec.bbox.size_y_mm,
            spec.bbox.size_z_mm,
        ],
        "summary": spec.summary,
    })
  return sorted(results, key=lambda r: (r["category"], r["part_id"]))


def search_maker_parts(
    query: str,
    *,
    category: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
  """Searches maker_cots parts by exact ID, alias, keyword, and token match."""
  q = (query or "").strip()
  if not q:
    return list_maker_parts(category=category)[: max(1, limit)]

  direct = resolve_part_id(q)
  cat_filter = category.strip().lower() if category else None
  tokens = [t for t in re.split(r"[^a-z0-9.]+", q.lower()) if t]

  scored: list[tuple[float, specs.MakerPartSpec]] = []
  for spec in specs.MAKER_PARTS.values():
    if cat_filter and spec.category.lower() != cat_filter:
      continue
    score = 0.0
    if direct and spec.part_id == direct:
      score += 100.0
    haystack_id = spec.part_id.lower()
    haystack_name = spec.display_name.lower()
    haystack_kw = " ".join(k.lower() for k in spec.keywords)
    haystack_all = (
        f"{haystack_id} {haystack_name} {spec.category.lower()} "
        f"{spec.summary.lower()} {haystack_kw}"
    )
    q_low = q.lower()
    if q_low in haystack_id:
      score += 40.0
    if q_low in haystack_name:
      score += 25.0
    for kw in spec.keywords:
      if kw.lower() == q_low:
        score += 35.0
      elif q_low in kw.lower():
        score += 15.0

    matched_tokens = 0
    for tok in tokens:
      tok_u = tok.replace(".", "_")
      if tok in haystack_id or tok_u in haystack_id:
        score += 12.0
        matched_tokens += 1
      elif tok in haystack_kw:
        score += 9.0
        matched_tokens += 1
      elif tok in haystack_all:
        score += 5.0
        matched_tokens += 1
    if tokens and matched_tokens == len(tokens):
      score += 15.0

    if score > 0.0:
      scored.append((score, spec))

  scored.sort(key=lambda item: (-item[0], item[1].part_id))
  out: list[dict[str, Any]] = []
  for score, spec in scored[: max(1, limit)]:
    d = spec.to_dict()
    d["match_score"] = round(score, 2)
    out.append(d)
  return out


def get_maker_part_spec(part_id: str) -> specs.MakerPartSpec:
  """Returns the datasheet-verified MakerPartSpec for a part ID or alias."""
  resolved = resolve_part_id(part_id)
  if resolved is None:
    raise KeyError(
        f"Unknown maker_cots part {part_id!r}. "
        f"Available: {sorted(specs.MAKER_PARTS.keys())}"
    )
  return specs.MAKER_PARTS[resolved]


def build_maker_part(
    part_id: str,
    *,
    output_step_path: str | None = None,
    clearance_mm: float = 0.0,
    length_mm: float | None = None,
    cutout_mode: bool = False,
    build_solid: bool = True,
) -> dict[str, Any]:
  """Builds spec, envelope, Build123d script, and optional B-Rep solid/STEP."""
  spec = get_maker_part_spec(part_id)
  envelope = geometry.compute_part_envelope(
      spec.part_id,
      clearance_mm=clearance_mm,
      length_mm=length_mm,
  )
  if build_solid:
    geom = geometry.try_build_solid_with_build123d(
        spec.part_id,
        clearance_mm=clearance_mm,
        length_mm=length_mm,
        cutout_mode=cutout_mode,
        output_step_path=output_step_path,
    )
  else:
    geom = {
        "solid_built": False,
        "build123d_available": False,
        "part": None,
        "step_path": None,
        "build123d_script": geometry.generate_build123d_script(
            spec.part_id,
            clearance_mm=clearance_mm,
            length_mm=length_mm,
            cutout_mode=cutout_mode,
            output_step_path=output_step_path,
        ),
    }

  return {
      "ok": True,
      "part_id": spec.part_id,
      "display_name": spec.display_name,
      "category": spec.category,
      "spec": spec.to_dict(),
      "envelope": envelope,
      "mounting_holes": envelope["mounting_holes"],
      "solid_built": geom["solid_built"],
      "build123d_available": geom["build123d_available"],
      "volume_mm3": geom.get("volume_mm3"),
      "step_path": geom.get("step_path"),
      "build123d_script": geom["build123d_script"],
  }
