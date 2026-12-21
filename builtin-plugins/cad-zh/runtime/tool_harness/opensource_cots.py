"""COTS multi-catalog search, CAD geometry, and datasheet engine for GemCAD.

Implements the 4-pillar Commercial Off-The-Shelf (COTS) subsystem delegated from
`opensource_cad_tools.OpenSourceCadStatefulSession.cots_search_and_fetch_part`:
  1. Local parametric libraries (`maker_cots`, `bd_warehouse`, local KiCad /
     FreeCAD libraries) and open GitHub/GitLab CAD repositories.
  2. User-configured official distributor APIs (DigiKey, Mouser, Nexar).
  3. Official distributor search URL guidance (no scraping).
  4. Explicit local `.STEP`/`.STL` and `.PDF` datasheet ingest.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import concurrent.futures
import hashlib
import http.client
import importlib
import json
import math
import os
import pathlib
import re
import shutil
import sys
import tempfile
import textwrap
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid


def _load_maker_cots_catalog() -> Any:
  """Loads optional `maker_cots.catalog` across Google3 and portable layouts."""
  try:
    from maker_cots import catalog  # pylint: disable=g-import-not-at-top

    return catalog
  except ImportError:
    try:
      return importlib.import_module("maker_cots.catalog")
    except ImportError:
      return None


_maker_cots_catalog: Any = _load_maker_cots_catalog()


def _load_cad_tools_helper(attr_name: str) -> Callable[..., Any]:
  """Lazily resolves a helper from `opensource_cad_tools` if not injected.

  Args:
    attr_name: Attribute name of the callable helper to resolve.

  Returns:
    The resolved callable helper from `opensource_cad_tools`.

  Raises:
    ImportError: If `opensource_cad_tools` cannot be imported or does not
      expose a callable attribute named `attr_name`.
  """
  for mod_name in (
      (
          "google3.learning.gemini.infotasks.physical_engineering."
          "tool_harness.opensource_cad_tools"
      ),
      "tool_harness.opensource_cad_tools",
      "tool_harness.opensource_cad_tools",
      "opensource_cad_tools",
  ):
    try:
      mod = importlib.import_module(mod_name)
    except ImportError:
      continue
    fn = getattr(mod, attr_name, None)
    if callable(fn):
      return fn
  raise ImportError(
      f"Could not resolve helper `{attr_name}` from opensource_cad_tools."
  )


COTS_CATALOG_REGISTRY: tuple[dict[str, Any], ...] = (
    {
        "id": "maker_cots",
        "name": (
            "GemCAD Built-In Apache-2.0 Maker & Robotics Parametric Library"
        ),
        "pillar": 1,
        "domain": "robotics_maker_mcad_ecad",
        "website": "",
        "categories": [
            "servos_sg90_mg996r",
            "motors_n20_cubemars_ak60_6",
            "belt_drive_gt2_20t",
            "bearings_608_625zz_6806_2rs",
            "iso_shcs_and_heat_set_inserts",
            "fdm_clearance_teardrop_snapfit_rules",
            "electronics_rpi5_d435i_xiao_buck_xt60_wh148_oled",
        ],
        "cad_formats": [".step", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Local Apache-2.0 datasheet-verified parametric specs,"
            " mounting hole patterns, FDM clearance rules, and Build123d B-Rep"
            " `.STEP`/`.STL` solid generation."
        ),
    },
    {
        "id": "iso_standards",
        "name": (
            "ISO / DIN / ASME / JEDEC Parametric Mechanical & ECAD Standards"
        ),
        "pillar": 1,
        "domain": "mcad_ecad_standards",
        "website": "https://www.iso.org",
        "categories": [
            "iso4762_socket_head_cap_screws",
            "iso7380_button_head_screws",
            "iso10642_countersunk_screws",
            "iso4017_hex_bolts",
            "iso4032_hex_nuts",
            "iso7089_washers",
            "heat_set_inserts_for_plastics",
            "hex_standoffs_and_spacers",
            "iso15_ball_and_roller_bearings",
            "iso3601_as568_o_rings",
            "din471_din472_retaining_rings",
            "jedec_ipc7351_ic_packages",
        ],
        "cad_formats": [".step", ".stl", ".kicad_mod"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Standards-based ISO/DIN/ASME/JEDEC parametric"
            " OpenCASCADE B-Rep generation (`bd_warehouse` + `build123d`) with"
            " mating hole callouts and IPC-7351 `.kicad_mod` synthesis."
        ),
    },
    {
        "id": "local_libraries",
        "name": "Local Installed KiCad & FreeCAD 3D Model Libraries",
        "pillar": 1,
        "domain": "ecad_mcad_local",
        "website": "",
        "categories": [
            "local_kicad_3dmodels",
            "local_freecad_parts_library",
            "user_configured_GEMCAD_LOCAL_COTS_DIRS",
        ],
        "cad_formats": [".step", ".stp", ".stl"],
        "datasheet_formats": [".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Zero-network lookup across locally installed KiCad"
            " (`KICAD*_3DMODEL_DIR`, `/usr/share/kicad/3dmodels`), FreeCAD,"
            " and `GEMCAD_LOCAL_COTS_DIRS` directories."
        ),
    },
    {
        "id": "misumi",
        "name": "MISUMI Configurable Factory Automation & Linear Motion",
        "pillar": 1,
        "domain": "mcad",
        "website": "https://us.misumi-ec.com",
        "categories": [
            "precision_linear_shafts",
            "linear_ball_bushings",
            "locating_pins",
            "hex_standoffs",
            "low_head_cap_screws",
            "aluminum_extrusions",
            "precision_bearings",
        ],
        "cad_formats": [".step", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1 + 3: Parametric ISO/DIN geometry (`build123d`) plus"
            " official MISUMI web search URL guidance (no scraping)."
        ),
    },
    {
        "id": "8020_openbuilds",
        "name": "80/20 Inc. & OpenBuilds Modular Framing & Motion",
        "pillar": 1,
        "domain": "mcad_mechatronics",
        "website": "https://8020.net",
        "categories": [
            "v_slot_and_t_slot_extrusions",
            "c_beam_linear_rails",
            "nema_17_23_stepper_motors",
            "flexible_shaft_couplers",
            "t_nuts_and_corner_brackets",
        ],
        "cad_formats": [".step", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Native `bd_warehouse.open_builds` + `build123d` B-Rep"
            " generation for rails (`15x15`..`80x80`) and NEMA 17/23 motors."
        ),
    },
    {
        "id": "sdpsi_khk",
        "name": "SDP/SI & KHK Precision Stock Gears, Pulleys & Sprockets",
        "pillar": 1,
        "domain": "mcad_power_transmission",
        "website": "https://www.sdp-si.com",
        "categories": [
            "spur_gears",
            "helical_gears",
            "bevel_and_miter_gears",
            "rack_and_pinion",
            "worm_gears",
        ],
        "cad_formats": [".step", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: True involute stock gear B-Rep generation"
            " (`bd_warehouse.gear`) with pitch diameter and center-distance"
            " specs."
        ),
    },
    {
        "id": "thorlabs",
        "name": "Thorlabs & Edmund Optics Optomechanical COTS",
        "pillar": 1,
        "domain": "optomechanics",
        "website": "https://www.thorlabs.com",
        "categories": [
            "tr_series_optical_posts",
            "ph_series_post_holders",
            "sm1_lens_tubes",
            "optical_breadboards",
            "kinematic_mirror_mounts",
        ],
        "cad_formats": [".step", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1 + 3: Optomechanical Ø12.7 mm post parametric B-Rep plus"
            " official Thorlabs web guidance."
        ),
    },
    {
        "id": "digikey",
        "name": "DigiKey Electronics Official Product Information API v4",
        "pillar": 2,
        "domain": "ecad",
        "website": "https://www.digikey.com",
        "categories": [
            "integrated_circuits",
            "microcontrollers_and_socs",
            "power_management_ics",
            "connectors_usb_jst_molex",
            "sensors_and_mems",
            "passives_resistors_capacitors_inductors",
        ],
        "cad_formats": [".step", ".stl", ".kicad_mod"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": True,
        "optional_env_keys": ["DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET"],
        "engine_mode": (
            "Pillar 2 + 3: Official DigiKey API v4 via"
            " `gemcad_service_connectors` or user credentials + JEDEC"
            " parametric fallback + official web search URL guidance."
        ),
    },
    {
        "id": "mouser",
        "name": "Mouser Electronics Official Search API",
        "pillar": 2,
        "domain": "ecad",
        "website": "https://www.mouser.com",
        "categories": [
            "semiconductors",
            "embedded_modules",
            "optoelectronics",
            "interconnects",
            "passive_components",
        ],
        "cad_formats": [".step", ".stl", ".kicad_mod"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": True,
        "optional_env_keys": ["MOUSER_API_KEY"],
        "engine_mode": (
            "Pillar 2 + 3: Official Mouser Search API via"
            " `gemcad_service_connectors` or `MOUSER_API_KEY` + JEDEC"
            " parametric fallback + official web search URL guidance."
        ),
    },
    {
        "id": "nexar_octopart",
        "name": "Nexar / Octopart Official Component GraphQL API",
        "pillar": 2,
        "domain": "ecad",
        "website": "https://octopart.com",
        "categories": [
            "cross_distributor_mpn_search",
            "manufacturer_datasheets",
            "ecad_package_metadata",
        ],
        "cad_formats": [".step", ".stl", ".kicad_mod"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": True,
        "optional_env_keys": [
            "NEXAR_CLIENT_ID",
            "NEXAR_CLIENT_SECRET",
            "OCTOPART_API_KEY",
        ],
        "engine_mode": (
            "Pillar 2 + 3: Official Nexar/Octopart API via"
            " `gemcad_service_connectors` or user credentials + official"
            " Octopart web search URL guidance."
        ),
    },
    {
        "id": "kicad_3d",
        "name": "KiCad Official 3D Packages & Footprints (`kicad-packages3D`)",
        "pillar": 1,
        "domain": "ecad_mcad",
        "website": "https://gitlab.com/kicad/libraries/kicad-packages3D",
        "categories": [
            "Connector_USB",
            "Connector_JST",
            "Connector_Molex",
            "Connector_PinHeader",
            "Package_SO_QFP_DFN_QFN_BGA",
            "Button_Switch_SMD_THT",
            "Battery_Holders",
            "Inductor_Crystal_Relay",
        ],
        "cad_formats": [".step", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Local KiCad 3D library lookup first, then official"
            " public GitLab API pull from"
            " `gitlab.com/kicad/libraries/kicad-packages3D`."
        ),
    },
    {
        "id": "adafruit",
        "name": "Adafruit Open-Source 3D CAD Parts (`Adafruit_CAD_Parts`)",
        "pillar": 1,
        "domain": "boards_sensors_mechatronics",
        "website": "https://github.com/adafruit/Adafruit_CAD_Parts",
        "categories": [
            "raspberry_pi_and_feather_boards",
            "stemma_qt_sensors",
            "oled_tft_displays",
            "micro_servos_and_motors",
            "lipo_batteries_and_holders",
        ],
        "cad_formats": [".step", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Public GitHub API pull from"
            " `github.com/adafruit/Adafruit_CAD_Parts`."
        ),
    },
    {
        "id": "sparkfun",
        "name": "SparkFun 3D Models Repository (`sparkfun/3D_Models`)",
        "pillar": 1,
        "domain": "boards_connectors_sensors",
        "website": "https://github.com/sparkfun/3D_Models",
        "categories": [
            "qwiic_breakout_boards",
            "audio_buzzers_and_mics",
            "db9_and_rf_connectors",
            "antennas_and_gps",
        ],
        "cad_formats": [".stl", ".step"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Public GitHub API pull from"
            " `github.com/sparkfun/3D_Models`."
        ),
    },
    {
        "id": "freecad_library",
        "name": "FreeCAD Official Parts Library (`FreeCAD/FreeCAD-library`)",
        "pillar": 1,
        "domain": "mcad_electrical_industrial",
        "website": "https://github.com/FreeCAD/FreeCAD-library",
        "categories": [
            "mechanical_fasteners_and_profiles",
            "dc_stepper_motors_and_servos",
            "dcdc_buck_modules",
            "din_rail_breakers_and_switches",
            "bearings_chains_and_pulleys",
        ],
        "cad_formats": [".step", ".fcstd", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 1: Local FreeCAD library lookup first, then public GitHub"
            " API pull from `github.com/FreeCAD/FreeCAD-library`."
        ),
    },
    {
        "id": "local_ingest",
        "name": "Explicit Local STEP / STL & Datasheet PDF Ingest",
        "pillar": 4,
        "domain": "user_supplied_cots",
        "website": "",
        "categories": ["vendor_downloaded_step", "vendor_downloaded_datasheet"],
        "cad_formats": [".step", ".stp", ".stl"],
        "datasheet_formats": [".pdf", ".json", ".md"],
        "requires_api_key": False,
        "engine_mode": (
            "Pillar 4: Ingest, B-Rep-verify, tessellate, and register local"
            " vendor `.step`/`.stl` and `.pdf` datasheet files supplied by the"
            " engineer (`action='ingest_local'`)."
        ),
    },
)

# Standard ISO metric thread & fastener engineering table (ISO 4762 / ISO 7380 /
# ISO 10642 / ISO 4017 / ISO 4032 / ISO 7089). Zero vendor SKU tables.
_METRIC_FASTENER_TABLE: dict[str, dict[str, Any]] = {
    "M1.6": {
        "size": "M1.6-0.35",
        "major_diam_mm": 1.6,
        "pitch_mm": 0.35,
        "head_dia_mm": 3.0,
        "head_h_mm": 1.6,
        "hex_key_mm": 1.5,
        "hex_head_af_mm": 3.2,
        "hex_head_h_mm": 1.1,
        "nut_af_mm": 3.2,
        "nut_h_mm": 1.3,
        "washer_od_mm": 4.0,
        "washer_t_mm": 0.3,
        "close_clearance_mm": 1.7,
        "normal_clearance_mm": 1.8,
        "tap_drill_mm": 1.25,
        "counterbore_diam_mm": 3.5,
        "counterbore_depth_mm": 1.6,
        "countersink_diam_mm": 3.5,
        "heat_set_bore_mm": 2.5,
        "heat_set_depth_mm": 3.0,
        "seating_torque_nm": 0.18,
        "proof_load_n": 760.0,
    },
    "M2": {
        "size": "M2-0.4",
        "major_diam_mm": 2.0,
        "pitch_mm": 0.4,
        "head_dia_mm": 3.8,
        "head_h_mm": 2.0,
        "hex_key_mm": 1.5,
        "hex_head_af_mm": 4.0,
        "hex_head_h_mm": 1.4,
        "nut_af_mm": 4.0,
        "nut_h_mm": 1.6,
        "washer_od_mm": 5.0,
        "washer_t_mm": 0.3,
        "close_clearance_mm": 2.2,
        "normal_clearance_mm": 2.4,
        "tap_drill_mm": 1.6,
        "counterbore_diam_mm": 4.4,
        "counterbore_depth_mm": 2.0,
        "countersink_diam_mm": 4.4,
        "heat_set_bore_mm": 3.2,
        "heat_set_depth_mm": 4.0,
        "seating_torque_nm": 0.35,
        "proof_load_n": 1240.0,
    },
    "M2.5": {
        "size": "M2.5-0.45",
        "major_diam_mm": 2.5,
        "pitch_mm": 0.45,
        "head_dia_mm": 4.5,
        "head_h_mm": 2.5,
        "hex_key_mm": 2.0,
        "hex_head_af_mm": 5.0,
        "hex_head_h_mm": 1.7,
        "nut_af_mm": 5.0,
        "nut_h_mm": 2.0,
        "washer_od_mm": 6.0,
        "washer_t_mm": 0.5,
        "close_clearance_mm": 2.7,
        "normal_clearance_mm": 2.9,
        "tap_drill_mm": 2.05,
        "counterbore_diam_mm": 5.4,
        "counterbore_depth_mm": 2.5,
        "countersink_diam_mm": 5.5,
        "heat_set_bore_mm": 4.0,
        "heat_set_depth_mm": 4.5,
        "seating_torque_nm": 0.72,
        "proof_load_n": 2030.0,
    },
    "M3": {
        "size": "M3-0.5",
        "major_diam_mm": 3.0,
        "pitch_mm": 0.5,
        "head_dia_mm": 5.5,
        "head_h_mm": 3.0,
        "hex_key_mm": 2.5,
        "hex_head_af_mm": 5.5,
        "hex_head_h_mm": 2.0,
        "nut_af_mm": 5.5,
        "nut_h_mm": 2.4,
        "washer_od_mm": 7.0,
        "washer_t_mm": 0.5,
        "close_clearance_mm": 3.2,
        "normal_clearance_mm": 3.4,
        "tap_drill_mm": 2.5,
        "counterbore_diam_mm": 6.5,
        "counterbore_depth_mm": 3.0,
        "countersink_diam_mm": 6.7,
        "heat_set_bore_mm": 4.0,
        "heat_set_depth_mm": 4.7,
        "seating_torque_nm": 1.28,
        "proof_load_n": 3020.0,
    },
    "M4": {
        "size": "M4-0.7",
        "major_diam_mm": 4.0,
        "pitch_mm": 0.7,
        "head_dia_mm": 7.0,
        "head_h_mm": 4.0,
        "hex_key_mm": 3.0,
        "hex_head_af_mm": 7.0,
        "hex_head_h_mm": 2.8,
        "nut_af_mm": 7.0,
        "nut_h_mm": 3.2,
        "washer_od_mm": 9.0,
        "washer_t_mm": 0.8,
        "close_clearance_mm": 4.3,
        "normal_clearance_mm": 4.5,
        "tap_drill_mm": 3.3,
        "counterbore_diam_mm": 8.0,
        "counterbore_depth_mm": 4.0,
        "countersink_diam_mm": 8.9,
        "heat_set_bore_mm": 5.6,
        "heat_set_depth_mm": 6.4,
        "seating_torque_nm": 2.9,
        "proof_load_n": 5260.0,
    },
    "M5": {
        "size": "M5-0.8",
        "major_diam_mm": 5.0,
        "pitch_mm": 0.8,
        "head_dia_mm": 8.5,
        "head_h_mm": 5.0,
        "hex_key_mm": 4.0,
        "hex_head_af_mm": 8.0,
        "hex_head_h_mm": 3.5,
        "nut_af_mm": 8.0,
        "nut_h_mm": 4.7,
        "washer_od_mm": 10.0,
        "washer_t_mm": 1.0,
        "close_clearance_mm": 5.3,
        "normal_clearance_mm": 5.5,
        "tap_drill_mm": 4.2,
        "counterbore_diam_mm": 9.5,
        "counterbore_depth_mm": 5.0,
        "countersink_diam_mm": 11.2,
        "heat_set_bore_mm": 6.4,
        "heat_set_depth_mm": 6.7,
        "seating_torque_nm": 5.9,
        "proof_load_n": 8520.0,
    },
    "M6": {
        "size": "M6-1",
        "major_diam_mm": 6.0,
        "pitch_mm": 1.0,
        "head_dia_mm": 10.0,
        "head_h_mm": 6.0,
        "hex_key_mm": 5.0,
        "hex_head_af_mm": 10.0,
        "hex_head_h_mm": 4.0,
        "nut_af_mm": 10.0,
        "nut_h_mm": 5.2,
        "washer_od_mm": 12.0,
        "washer_t_mm": 1.6,
        "close_clearance_mm": 6.4,
        "normal_clearance_mm": 6.6,
        "tap_drill_mm": 5.0,
        "counterbore_diam_mm": 11.0,
        "counterbore_depth_mm": 6.0,
        "countersink_diam_mm": 13.4,
        "heat_set_bore_mm": 8.0,
        "heat_set_depth_mm": 9.5,
        "seating_torque_nm": 10.1,
        "proof_load_n": 12060.0,
    },
    "M8": {
        "size": "M8-1.25",
        "major_diam_mm": 8.0,
        "pitch_mm": 1.25,
        "head_dia_mm": 13.0,
        "head_h_mm": 8.0,
        "hex_key_mm": 6.0,
        "hex_head_af_mm": 13.0,
        "hex_head_h_mm": 5.3,
        "nut_af_mm": 13.0,
        "nut_h_mm": 6.8,
        "washer_od_mm": 16.0,
        "washer_t_mm": 1.6,
        "close_clearance_mm": 8.4,
        "normal_clearance_mm": 9.0,
        "tap_drill_mm": 6.8,
        "counterbore_diam_mm": 14.5,
        "counterbore_depth_mm": 8.0,
        "countersink_diam_mm": 17.9,
        "heat_set_bore_mm": 9.6,
        "heat_set_depth_mm": 12.7,
        "seating_torque_nm": 24.5,
        "proof_load_n": 21960.0,
    },
    "M10": {
        "size": "M10-1.5",
        "major_diam_mm": 10.0,
        "pitch_mm": 1.5,
        "head_dia_mm": 16.0,
        "head_h_mm": 10.0,
        "hex_key_mm": 8.0,
        "hex_head_af_mm": 16.0,
        "hex_head_h_mm": 6.4,
        "nut_af_mm": 16.0,
        "nut_h_mm": 8.4,
        "washer_od_mm": 20.0,
        "washer_t_mm": 2.0,
        "close_clearance_mm": 10.5,
        "normal_clearance_mm": 11.0,
        "tap_drill_mm": 8.5,
        "counterbore_diam_mm": 17.5,
        "counterbore_depth_mm": 10.0,
        "countersink_diam_mm": 22.4,
        "heat_set_bore_mm": 12.0,
        "heat_set_depth_mm": 15.0,
        "seating_torque_nm": 48.0,
        "proof_load_n": 34800.0,
    },
    "M12": {
        "size": "M12-1.75",
        "major_diam_mm": 12.0,
        "pitch_mm": 1.75,
        "head_dia_mm": 18.0,
        "head_h_mm": 12.0,
        "hex_key_mm": 10.0,
        "hex_head_af_mm": 18.0,
        "hex_head_h_mm": 7.5,
        "nut_af_mm": 18.0,
        "nut_h_mm": 10.8,
        "washer_od_mm": 24.0,
        "washer_t_mm": 2.5,
        "close_clearance_mm": 13.0,
        "normal_clearance_mm": 13.5,
        "tap_drill_mm": 10.2,
        "counterbore_diam_mm": 20.0,
        "counterbore_depth_mm": 12.0,
        "countersink_diam_mm": 26.9,
        "heat_set_bore_mm": 14.5,
        "heat_set_depth_mm": 18.0,
        "seating_torque_nm": 84.0,
        "proof_load_n": 50600.0,
    },
    "M14": {
        "size": "M14-2",
        "major_diam_mm": 14.0,
        "pitch_mm": 2.0,
        "head_dia_mm": 21.0,
        "head_h_mm": 14.0,
        "hex_key_mm": 12.0,
        "hex_head_af_mm": 21.0,
        "hex_head_h_mm": 8.8,
        "nut_af_mm": 21.0,
        "nut_h_mm": 12.8,
        "washer_od_mm": 28.0,
        "washer_t_mm": 2.5,
        "close_clearance_mm": 15.0,
        "normal_clearance_mm": 15.5,
        "tap_drill_mm": 12.0,
        "counterbore_diam_mm": 23.0,
        "counterbore_depth_mm": 14.0,
        "countersink_diam_mm": 30.8,
        "heat_set_bore_mm": 16.8,
        "heat_set_depth_mm": 20.0,
        "seating_torque_nm": 134.0,
        "proof_load_n": 69000.0,
    },
    "M16": {
        "size": "M16-2",
        "major_diam_mm": 16.0,
        "pitch_mm": 2.0,
        "head_dia_mm": 24.0,
        "head_h_mm": 16.0,
        "hex_key_mm": 14.0,
        "hex_head_af_mm": 24.0,
        "hex_head_h_mm": 10.0,
        "nut_af_mm": 24.0,
        "nut_h_mm": 14.8,
        "washer_od_mm": 30.0,
        "washer_t_mm": 3.0,
        "close_clearance_mm": 17.0,
        "normal_clearance_mm": 17.5,
        "tap_drill_mm": 14.0,
        "counterbore_diam_mm": 26.0,
        "counterbore_depth_mm": 16.0,
        "countersink_diam_mm": 33.6,
        "heat_set_bore_mm": 19.0,
        "heat_set_depth_mm": 22.0,
        "seating_torque_nm": 208.0,
        "proof_load_n": 94200.0,
    },
    "M20": {
        "size": "M20-2.5",
        "major_diam_mm": 20.0,
        "pitch_mm": 2.5,
        "head_dia_mm": 30.0,
        "head_h_mm": 20.0,
        "hex_key_mm": 17.0,
        "hex_head_af_mm": 30.0,
        "hex_head_h_mm": 12.5,
        "nut_af_mm": 30.0,
        "nut_h_mm": 18.0,
        "washer_od_mm": 37.0,
        "washer_t_mm": 3.0,
        "close_clearance_mm": 21.0,
        "normal_clearance_mm": 22.0,
        "tap_drill_mm": 17.5,
        "counterbore_diam_mm": 33.0,
        "counterbore_depth_mm": 20.0,
        "countersink_diam_mm": 40.3,
        "heat_set_bore_mm": 23.5,
        "heat_set_depth_mm": 26.0,
        "seating_torque_nm": 406.0,
        "proof_load_n": 147000.0,
    },
    "M24": {
        "size": "M24-3",
        "major_diam_mm": 24.0,
        "pitch_mm": 3.0,
        "head_dia_mm": 36.0,
        "head_h_mm": 24.0,
        "hex_key_mm": 19.0,
        "hex_head_af_mm": 36.0,
        "hex_head_h_mm": 15.0,
        "nut_af_mm": 36.0,
        "nut_h_mm": 21.5,
        "washer_od_mm": 44.0,
        "washer_t_mm": 4.0,
        "close_clearance_mm": 25.0,
        "normal_clearance_mm": 26.0,
        "tap_drill_mm": 21.0,
        "counterbore_diam_mm": 39.0,
        "counterbore_depth_mm": 24.0,
        "countersink_diam_mm": 43.7,
        "heat_set_bore_mm": 28.0,
        "heat_set_depth_mm": 30.0,
        "seating_torque_nm": 702.0,
        "proof_load_n": 212000.0,
    },
}

# ISO 15 / ISO 355 standard rolling bearing nominal dimensions:
# trade_code -> (bore_d_mm, outer_D_mm, width_B_mm).
_ISO15_BEARING_TABLE: dict[str, tuple[float, float, float]] = {
    # Miniature 60x / 62x / 63x series
    "603": (3.0, 9.0, 3.0),
    "604": (4.0, 12.0, 4.0),
    "605": (5.0, 14.0, 5.0),
    "606": (6.0, 17.0, 6.0),
    "607": (7.0, 19.0, 6.0),
    "608": (8.0, 22.0, 7.0),
    "609": (9.0, 24.0, 7.0),
    "623": (3.0, 10.0, 4.0),
    "624": (4.0, 13.0, 5.0),
    "625": (5.0, 16.0, 5.0),
    "626": (6.0, 19.0, 6.0),
    "627": (7.0, 22.0, 7.0),
    "628": (8.0, 24.0, 8.0),
    "629": (9.0, 26.0, 8.0),
    "635": (5.0, 19.0, 6.0),
    "638": (8.0, 28.0, 9.0),
    # 6000 series (ISO dimension series 10)
    "6000": (10.0, 26.0, 8.0),
    "6001": (12.0, 28.0, 8.0),
    "6002": (15.0, 32.0, 9.0),
    "6003": (17.0, 35.0, 10.0),
    "6004": (20.0, 42.0, 12.0),
    "6005": (25.0, 47.0, 12.0),
    "6006": (30.0, 55.0, 13.0),
    "6007": (35.0, 62.0, 14.0),
    "6008": (40.0, 68.0, 15.0),
    "6009": (45.0, 75.0, 16.0),
    "6010": (50.0, 80.0, 16.0),
    "6011": (55.0, 90.0, 18.0),
    "6012": (60.0, 95.0, 18.0),
    # 6200 series (ISO dimension series 02)
    "6200": (10.0, 30.0, 9.0),
    "6201": (12.0, 32.0, 10.0),
    "6202": (15.0, 35.0, 11.0),
    "6203": (17.0, 40.0, 12.0),
    "6204": (20.0, 47.0, 14.0),
    "6205": (25.0, 52.0, 15.0),
    "6206": (30.0, 62.0, 16.0),
    "6207": (35.0, 72.0, 17.0),
    "6208": (40.0, 80.0, 18.0),
    "6209": (45.0, 85.0, 19.0),
    "6210": (50.0, 90.0, 20.0),
    "6211": (55.0, 100.0, 21.0),
    "6212": (60.0, 110.0, 22.0),
    # 6300 series (ISO dimension series 03)
    "6300": (10.0, 35.0, 11.0),
    "6301": (12.0, 37.0, 12.0),
    "6302": (15.0, 42.0, 13.0),
    "6303": (17.0, 47.0, 14.0),
    "6304": (20.0, 52.0, 15.0),
    "6305": (25.0, 62.0, 17.0),
    "6306": (30.0, 72.0, 19.0),
    "6307": (35.0, 80.0, 21.0),
    "6308": (40.0, 90.0, 23.0),
    "6309": (45.0, 100.0, 25.0),
    "6310": (50.0, 110.0, 27.0),
    "6311": (55.0, 120.0, 29.0),
    "6312": (60.0, 130.0, 31.0),
    # 6800 series (ISO dimension series 18 — extra-thin)
    "6800": (10.0, 19.0, 5.0),
    "6801": (12.0, 21.0, 5.0),
    "6802": (15.0, 24.0, 5.0),
    "6803": (17.0, 26.0, 5.0),
    "6804": (20.0, 32.0, 7.0),
    "6805": (25.0, 37.0, 7.0),
    "6806": (30.0, 42.0, 7.0),
    "6807": (35.0, 47.0, 7.0),
    "6808": (40.0, 52.0, 7.0),
    "6809": (45.0, 58.0, 7.0),
    "6810": (50.0, 65.0, 7.0),
    "6811": (55.0, 72.0, 9.0),
    "6812": (60.0, 78.0, 10.0),
    # 6900 series (ISO dimension series 19 — thin)
    "6900": (10.0, 22.0, 6.0),
    "6901": (12.0, 24.0, 6.0),
    "6902": (15.0, 28.0, 7.0),
    "6903": (17.0, 30.0, 7.0),
    "6904": (20.0, 37.0, 9.0),
    "6905": (25.0, 42.0, 9.0),
    "6906": (30.0, 47.0, 9.0),
    "6907": (35.0, 55.0, 10.0),
    "6908": (40.0, 62.0, 12.0),
    "6909": (45.0, 68.0, 12.0),
    "6910": (50.0, 72.0, 12.0),
    "6911": (55.0, 80.0, 13.0),
    "6912": (60.0, 85.0, 13.0),
    # 7200 series (angular contact ball bearings)
    "7200": (10.0, 30.0, 9.0),
    "7201": (12.0, 32.0, 10.0),
    "7202": (15.0, 35.0, 11.0),
    "7203": (17.0, 40.0, 12.0),
    "7204": (20.0, 47.0, 14.0),
    "7205": (25.0, 52.0, 15.0),
    "7206": (30.0, 62.0, 16.0),
    "7207": (35.0, 72.0, 17.0),
    "7208": (40.0, 80.0, 18.0),
    "7209": (45.0, 85.0, 19.0),
    "7210": (50.0, 90.0, 20.0),
    # 30200 / 30302 tapered roller bearings (ISO 355)
    "30203": (17.0, 40.0, 13.25),
    "30204": (20.0, 47.0, 15.25),
    "30205": (25.0, 52.0, 16.25),
    "30206": (30.0, 62.0, 17.25),
    "30207": (35.0, 72.0, 18.25),
    "30208": (40.0, 80.0, 19.75),
    "30209": (45.0, 85.0, 20.75),
    "30210": (50.0, 90.0, 21.75),
    "30302": (15.0, 42.0, 14.25),
}

_ISO15_BEARING_RE = re.compile(
    r"\b("
    r"6(?:0[3-9]|2[3-9]|3[58]|[02389](?:0[0-9]|1[0-2]))"
    r"|72(?:0[0-9]|10)"
    r"|302(?:0[3-9]|10)"
    r"|30302"
    r")(?:[- ]?(2rs\d*|rs\d*|zz|2z|z|open|becbp|j2))?\b",
    re.IGNORECASE,
)

_METRIC_SIZE_ANY_RE = re.compile(
    r"(?<![A-Za-z0-9.])(M\d+(?:\.\d+)?)(?![0-9.])",
    re.IGNORECASE,
)

_EXTRUSION_PROFILE_WXH_RE = re.compile(
    r"\b(15|20|30|40|45|60|80)\s*[x×]\s*(15|20|30|40|45|60|80)\b",
    re.IGNORECASE,
)

_EXTRUSION_COMPACT_MAP: dict[str, str] = {
    "1515": "15x15",
    "2020": "20x20",
    "2040": "20x40",
    "2060": "20x60",
    "2080": "20x80",
    "3030": "30x30",
    "3060": "30x60",
    "4040": "40x40",
    "4080": "40x80",
    "8080": "80x80",
}

_COTS_BATCH_PARAM_KEYS: tuple[str, ...] = (
    "length_mm",
    "length",
    "size",
    "module",
    "teeth",
    "tooth_count",
    "width_mm",
    "thickness_mm",
    "rail_size",
    "bore_mm",
    "od_mm",
    "pitch_mm",
    "stroke_mm",
    "flange",
    "head_type",
    "fastener_type",
    "seal_type",
)


def _escape_pdf_text(text: str) -> str:
  """Escapes parentheses and backslashes for PDF content streams."""
  cleaned = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in str(text))
  return cleaned.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _write_cots_engineering_datasheet_pdf(
    pdf_path: str,
    *,
    title: str,
    subtitle: str,
    specs: Mapping[str, Any],
    mating_specs: Mapping[str, Any],
    notes: Sequence[str],
) -> str:
  """Writes a self-contained, standards-compliant `%PDF-1.4` engineering datasheet."""
  lines: list[tuple[str, int, str]] = [
      ("F2", 14, f"GEMCAD COTS ENGINEERING DATASHEET // {title[:64]}"),
      ("F1", 10, subtitle[:92]),
      ("F1", 9, "-" * 94),
      ("F2", 11, "1. CATALOG IDENTIFICATION & SPECIFICATIONS"),
  ]
  for k, v in list(specs.items())[:18]:
    lines.append(("F1", 9, f"  {k}: {v}"[:96]))
  lines.append(("F1", 9, "-" * 94))
  lines.append(
      ("F2", 11, "2. MATING GEOMETRY, HOLE CALLOUTS & INTEGRATION SPECS")
  )
  for k, v in list(mating_specs.items())[:16]:
    lines.append(("F1", 9, f"  {k}: {v}"[:96]))
  if notes:
    lines.append(("F1", 9, "-" * 94))
    lines.append(("F2", 11, "3. DESIGN & SOURCING NOTES"))
    for note in list(notes)[:8]:
      lines.append(("F1", 9, f"  * {note}"[:96]))

  stream_cmds = ["BT", "42 752 Td"]
  first = True
  for font_key, pt_size, txt in lines[:48]:
    if not first:
      stream_cmds.append("0 -14 Td")
    first = False
    stream_cmds.append(f"/{font_key} {pt_size} Tf ({_escape_pdf_text(txt)}) Tj")
  stream_cmds.append("ET")
  stream_bytes = ("\n".join(stream_cmds) + "\n").encode(
      "latin-1", errors="ignore"
  )

  objs: list[bytes] = [
      b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
      b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
      (
          b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
          b" /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R"
          b" >>\nendobj\n"
      ),
      (
          b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica"
          b" >>\nendobj\n"
      ),
      (
          b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold"
          b" >>\nendobj\n"
      ),
      (
          f"6 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode(
              "ascii"
          )
          + stream_bytes
          + b"endstream\nendobj\n"
      ),
  ]
  buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
  offsets: list[int] = []
  for obj in objs:
    offsets.append(len(buf))
    buf.extend(obj)
  xref_pos = len(buf)
  buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
  for off in offsets:
    buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
  buf.extend(
      (
          f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
          f"startxref\n{xref_pos}\n%%EOF\n"
      ).encode("ascii")
  )
  pathlib.Path(pdf_path).write_bytes(bytes(buf))
  return pdf_path


def _discover_local_cots_library_dirs() -> list[tuple[str, pathlib.Path]]:
  """Discovers local installed KiCad/FreeCAD and user-configured COTS dirs."""
  found: list[tuple[str, pathlib.Path]] = []
  seen: set[str] = set()

  def _add(label: str, raw_p: str) -> None:
    if not raw_p:
      return
    p = pathlib.Path(raw_p).expanduser()
    try:
      rp = os.path.realpath(str(p))
    except OSError:
      return
    if rp in seen or not p.is_dir():
      return
    seen.add(rp)
    found.append((label, p))

  extra_dirs = os.environ.get("GEMCAD_LOCAL_COTS_DIRS", "").strip()
  if extra_dirs:
    for d in extra_dirs.split(os.pathsep):
      _add("user_local_cots", d.strip())
  for env_k in (
      "KICAD9_3DMODEL_DIR",
      "KICAD8_3DMODEL_DIR",
      "KICAD7_3DMODEL_DIR",
      "KICAD_3DMODEL_DIR",
  ):
    _add("kicad_local_3dmodels", os.environ.get(env_k, "").strip())

  home = pathlib.Path.home()
  for label, cand in (
      ("kicad_local_3dmodels", "/usr/share/kicad/3dmodels"),
      (
          "kicad_local_3dmodels",
          str(home / ".local" / "share" / "kicad" / "3dmodels"),
      ),
      (
          "freecad_local_library",
          str(home / ".local" / "share" / "FreeCAD" / "Mod" / "parts_library"),
      ),
      (
          "freecad_local_library",
          str(home / ".FreeCAD" / "Mod" / "parts_library"),
      ),
  ):
    _add(label, cand)
  return found


def _search_local_cad_libraries(
    query: str,
    *,
    part_number: str = "",
    max_results: int = 8,
) -> list[dict[str, Any]]:
  """Pillar 1: Searches locally installed KiCad/FreeCAD 3D STEP/STL libraries."""
  tokens = _tokenize_cots_query(f"{query} {part_number}")
  if not tokens and not part_number.strip():
    return []
  lib_dirs = _discover_local_cots_library_dirs()
  if not lib_dirs:
    return []
  scored: list[tuple[float, str, pathlib.Path, str]] = []
  max_files_per_root = 4000
  for label, root_dir in lib_dirs:
    scanned = 0
    for dirpath, _, filenames in os.walk(root_dir):
      for fname in filenames:
        low_f = fname.lower()
        if not low_f.endswith(_REMOTE_CAD_EXTS):
          continue
        scanned += 1
        if scanned > max_files_per_root:
          break
        full_p = pathlib.Path(dirpath) / fname
        rel_p = os.path.relpath(str(full_p), str(root_dir))
        sc = _score_repo_path(rel_p, tokens, exact_pn=part_number)
        if sc > 0.0:
          scored.append((sc, label, full_p, rel_p))
      if scanned > max_files_per_root:
        break
  scored.sort(key=lambda item: (-item[0], item[3]))
  results: list[dict[str, Any]] = []
  for sc, label, full_p, rel_p in scored[:max_results]:
    stem = full_p.stem
    ext = full_p.suffix.lower()
    results.append({
        "kind": "local_cad_library",
        "catalog": "local_libraries",
        "part_number": part_number or stem[:64],
        "mpn": stem,
        "title": f"Local {label}: {stem} ({ext.lstrip('.').upper()})",
        "manufacturer": label,
        "category": "local_library_3d_cad",
        "local_cad_path": str(full_p),
        "local_format": ext.lstrip(".") or "step",
        "repo_path": rel_p,
        "match_score": round(sc, 3),
        "material": "Local Library Native 3D CAD",
        "specs": {
            "catalog": "local_libraries",
            "library_source": label,
            "local_cad_path": str(full_p),
            "relative_path": rel_p,
            "cad_format": ext,
        },
        "mating_specs": {
            "note": (
                "Exact B-Rep bounding box & mounting clearances are extracted"
                " on fetch from the local STEP/STL asset."
            ),
        },
    })
  return results


_REMOTE_REPO_TREE_CACHE: dict[str, tuple[float, list[str]]] = {}
_REMOTE_REPO_CACHE_TTL_S = 900.0
_REMOTE_CAD_EXTS: tuple[str, ...] = (".step", ".stp", ".stl")
_GITHUB_OPEN_CAD_REPOS: dict[str, tuple[str, str]] = {
    "adafruit": ("adafruit", "Adafruit_CAD_Parts"),
    "sparkfun": ("sparkfun", "3D_Models"),
    "freecad_library": ("FreeCAD", "FreeCAD-library"),
}
_COTS_STOP_WORDS: frozenset[str] = frozenset({
    "the",
    "for",
    "with",
    "and",
    "step",
    "stl",
    "cad",
    "3d",
    "model",
    "part",
    "parts",
    "search",
    "find",
    "fetch",
    "get",
    "mm",
})
_KICAD_DIR_HINTS: dict[str, tuple[str, ...]] = {
    "usb": ("Connector_USB",),
    "usbc": ("Connector_USB",),
    "usb4085": ("Connector_USB",),
    "usb4105": ("Connector_USB",),
    "jst": ("Connector_JST",),
    "qwiic": ("Connector_JST",),
    "molex": ("Connector_Molex",),
    "header": ("Connector_PinHeader_2.54mm", "Connector_PinHeader_1.27mm"),
    "qfn": ("Package_DFN_QFN",),
    "dfn": ("Package_DFN_QFN",),
    "soic": ("Package_SO",),
    "sop": ("Package_SO",),
    "qfp": ("Package_QFP",),
    "bga": ("Package_BGA",),
    "switch": ("Button_Switch_SMD", "Button_Switch_THT"),
    "tactile": ("Button_Switch_SMD", "Button_Switch_THT"),
    "button": ("Button_Switch_SMD", "Button_Switch_THT"),
    "inductor": ("Inductor_SMD", "Inductor_THT"),
    "crystal": ("Crystal",),
    "relay": ("Relay_THT", "Relay_SMD"),
    "battery": ("Battery",),
    "led": ("LED_SMD", "LED_THT"),
}


def _http_get_json_cots(url: str, timeout_s: float = 8.0) -> Any:
  """Performs a live zero-key HTTPS JSON GET for public COTS repo search."""
  try:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "GemCAD-COTS/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
      if getattr(resp, "status", 200) != 200:
        return None
      return json.loads(resp.read().decode("utf-8", errors="ignore"))
  except (
      urllib.error.URLError,
      http.client.HTTPException,
      TimeoutError,
      ValueError,
      OSError,
  ):
    return None


def _tokenize_cots_query(raw_text: str) -> list[str]:
  """Splits a query/part number into meaningful lowercase search tokens."""
  tokens: list[str] = []
  for tok in re.split(r"[^a-zA-Z0-9]+", raw_text.lower()):
    if len(tok) >= 2 and tok not in _COTS_STOP_WORDS and tok not in tokens:
      tokens.append(tok)
  return tokens


def _score_repo_path(
    path_str: str,
    tokens: Sequence[str],
    exact_pn: str = "",
) -> float:
  """Scores a repository CAD file path against query tokens using token boundaries."""
  path_low = path_str.lower()
  base_low = os.path.basename(path_low)
  path_tokens = {t for t in re.split(r"[^a-z0-9]+", path_low) if t}
  base_tokens = {t for t in re.split(r"[^a-z0-9]+", base_low) if t}
  exact_low = exact_pn.strip().lower()
  bonus = 10.0 if (exact_low and exact_low in base_low) else 0.0

  alpha_query_tokens = [t for t in tokens if any(ch.isalpha() for ch in t)]
  matched_score = 0.0
  matched_count = 0
  alpha_matched = False

  for tok in tokens:
    if tok in base_tokens:
      matched_score += 3.0
      matched_count += 1
      if any(ch.isalpha() for ch in tok):
        alpha_matched = True
    elif tok in path_tokens:
      matched_score += 1.5
      matched_count += 1
      if any(ch.isalpha() for ch in tok):
        alpha_matched = True
    elif len(tok) >= 4 and not tok.isdigit() and tok in path_low:
      matched_score += 1.5 if tok in base_low else 0.75
      matched_count += 1
      alpha_matched = True

  if not matched_count and not bonus:
    return 0.0
  if alpha_query_tokens and not alpha_matched and not bonus:
    return 0.0
  if (
      tokens
      and len(tokens) >= 2
      and matched_count < min(2, len(tokens))
      and not bonus
  ):
    return 0.0

  score = (matched_score / max(len(tokens), 1)) + bonus
  if path_low.endswith((".step", ".stp")):
    score += 0.4
  elif path_low.endswith(".stl"):
    score += 0.1
  return score


_COTS_REMOTE_SEARCH_BUDGET_S = 90.0


def _remaining_remote_timeout(
    base_timeout_s: float, deadline_monotonic: float | None
) -> float | None:
  """Returns bounded HTTP timeout remaining before `deadline_monotonic`, or None."""
  if deadline_monotonic is None:
    return base_timeout_s
  remaining = deadline_monotonic - time.monotonic()
  if remaining <= 0.5:
    return None
  return min(base_timeout_s, max(1.0, remaining))


def _fetch_github_cad_tree(
    repo_id: str,
    *,
    deadline_monotonic: float | None = None,
) -> list[str]:
  """Fetches cached `.step`/`.stp`/`.stl` paths from a public GitHub repo."""
  now = time.monotonic()
  cached = _REMOTE_REPO_TREE_CACHE.get(repo_id)
  if cached is not None and (now - cached[0]) < _REMOTE_REPO_CACHE_TTL_S:
    return cached[1]
  req_timeout = _remaining_remote_timeout(10.0, deadline_monotonic)
  if req_timeout is None:
    return []
  owner_repo = _GITHUB_OPEN_CAD_REPOS.get(repo_id)
  if owner_repo is None:
    return []
  owner, repo = owner_repo
  url = (
      f"https://api.github.com/repos/{owner}/{repo}/git/trees/HEAD?recursive=1"
  )
  data = _http_get_json_cots(url, timeout_s=req_timeout)
  if not isinstance(data, Mapping):
    return []
  paths: list[str] = []
  for item in data.get("tree") or []:
    if not isinstance(item, Mapping) or item.get("type") != "blob":
      continue
    p = str(item.get("path") or "")
    if p.lower().endswith(_REMOTE_CAD_EXTS):
      paths.append(p)
  if paths:
    _REMOTE_REPO_TREE_CACHE[repo_id] = (now, paths)
  return paths


def _fetch_kicad_matching_paths(
    tokens: Sequence[str],
    exact_pn: str = "",
    *,
    deadline_monotonic: float | None = None,
) -> list[str]:
  """Searches `kicad-packages3D` folders on GitLab and returns matching `.step` paths."""
  now = time.monotonic()
  cached_dirs = _REMOTE_REPO_TREE_CACHE.get("kicad_3d_dirs")
  dirs: list[str] = []
  if (
      cached_dirs is not None
      and (now - cached_dirs[0]) < _REMOTE_REPO_CACHE_TTL_S
  ):
    dirs = cached_dirs[1]
  else:
    proj = "kicad%2Flibraries%2Fkicad-packages3D"
    dirs_timed_out = False
    for page in (1, 2, 3):
      req_timeout = _remaining_remote_timeout(8.0, deadline_monotonic)
      if req_timeout is None:
        dirs_timed_out = True
        break
      url = (
          f"https://gitlab.com/api/v4/projects/{proj}/repository/tree"
          f"?per_page=100&page={page}"
      )
      items = _http_get_json_cots(url, timeout_s=req_timeout)
      if items is None:
        dirs_timed_out = True
        break
      if not isinstance(items, list) or not items:
        break
      for entry in items:
        if isinstance(entry, Mapping) and entry.get("type") == "tree":
          d_name = str(entry.get("name") or "")
          if d_name.endswith(".3dshapes"):
            dirs.append(d_name)
      if len(items) < 100:
        break
    if dirs and not dirs_timed_out:
      _REMOTE_REPO_TREE_CACHE["kicad_3d_dirs"] = (now, dirs)

  if not dirs:
    return []

  hint_names: set[str] = set()
  for tok in tokens:
    for h_dir in _KICAD_DIR_HINTS.get(tok, ()):
      hint_names.add(h_dir.lower())
  scored_dirs: list[tuple[float, str]] = []
  for d_name in dirs:
    d_low = d_name.lower()
    sc = sum(2.0 for t in tokens if t in d_low)
    if any(h in d_low for h in hint_names):
      sc += 3.0
    if sc > 0:
      scored_dirs.append((sc, d_name))
  scored_dirs.sort(key=lambda item: item[0], reverse=True)
  target_dirs = [d for _, d in scored_dirs[:3]]
  if not target_dirs and exact_pn:
    target_dirs = dirs[:2]

  out_paths: list[str] = []
  proj = "kicad%2Flibraries%2Fkicad-packages3D"

  for d_name in target_dirs:
    cache_key = f"kicad_3d_dir:{d_name}"
    c_sub = _REMOTE_REPO_TREE_CACHE.get(cache_key)
    if c_sub is not None and (now - c_sub[0]) < _REMOTE_REPO_CACHE_TTL_S:
      sub_paths = c_sub[1]
    else:
      q_dir = urllib.parse.quote(d_name, safe="")
      sub_paths = []
      sub_timed_out = False
      for page in (1, 2):
        req_timeout = _remaining_remote_timeout(8.0, deadline_monotonic)
        if req_timeout is None:
          sub_timed_out = True
          break
        s_url = (
            f"https://gitlab.com/api/v4/projects/{proj}/repository/tree"
            f"?path={q_dir}&per_page=100&page={page}"
        )
        s_items = _http_get_json_cots(s_url, timeout_s=req_timeout)
        if s_items is None:
          sub_timed_out = True
          break
        if not isinstance(s_items, list) or not s_items:
          break
        for entry in s_items:
          if isinstance(entry, Mapping) and entry.get("type") == "blob":
            ep = str(entry.get("path") or "")
            if ep.lower().endswith((".step", ".stp")):
              sub_paths.append(ep)
        if len(s_items) < 100:
          break
      if sub_paths and not sub_timed_out:
        _REMOTE_REPO_TREE_CACHE[cache_key] = (now, sub_paths)
    out_paths.extend(sub_paths)
  return out_paths


def _search_remote_cad_repo(
    repo_id: str,
    query: str,
    part_number: str,
    max_results: int = 8,
    *,
    deadline_monotonic: float | None = None,
) -> list[dict[str, Any]]:
  """Searches live public CAD repositories (`adafruit`, `sparkfun`, `freecad_library`, `kicad_3d`)."""
  tokens = _tokenize_cots_query(f"{query} {part_number}")
  exact_pn = part_number.strip()
  if not tokens and not exact_pn:
    return []

  if repo_id == "kicad_3d":
    raw_paths = _fetch_kicad_matching_paths(
        tokens, exact_pn=exact_pn, deadline_monotonic=deadline_monotonic
    )
    raw_prefix = (
        "https://gitlab.com/kicad/libraries/kicad-packages3D/-/raw/master/"
    )
  elif repo_id in _GITHUB_OPEN_CAD_REPOS:
    raw_paths = _fetch_github_cad_tree(
        repo_id, deadline_monotonic=deadline_monotonic
    )
    owner, repo = _GITHUB_OPEN_CAD_REPOS[repo_id]
    raw_prefix = f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/"
  else:
    return []

  scored: list[tuple[float, str]] = []
  for p in raw_paths:
    sc = _score_repo_path(p, tokens, exact_pn=exact_pn)
    if sc > 0:
      scored.append((sc, p))
  scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))

  results: list[dict[str, Any]] = []
  for sc, p in scored[:max_results]:
    bname = os.path.basename(p)
    stem = os.path.splitext(bname)[0]
    ext = os.path.splitext(bname)[1].lower()
    raw_url = raw_prefix + urllib.parse.quote(p, safe="/")
    pn_val = exact_pn or stem
    results.append({
        "kind": "remote_step_repo",
        "catalog": repo_id,
        "part_number": pn_val,
        "mpn": stem,
        "title": f"{repo_id}: {p}",
        "manufacturer": repo_id.upper(),
        "category": "open_repository_3d_cad",
        "remote_step_url": raw_url,
        "remote_format": ext.lstrip(".") or "step",
        "repo_path": p,
        "match_score": round(sc, 3),
        "material": "Repository Native 3D CAD",
        "specs": {
            "catalog": repo_id,
            "part_number": pn_val,
            "repository_path": p,
            "source_repository_url": raw_url,
            "cad_format": ext,
        },
        "mating_specs": {
            "note": (
                "Exact B-Rep bounding box & mounting clearances are extracted"
                " on fetch from the downloaded STEP/STL geometry."
            ),
        },
    })
  return results


# Standard IC family -> JEDEC package hint table (zero third-party distributor
# SKUs).
_STANDARD_IC_PACKAGE_HINTS: dict[str, tuple[str, str]] = {
    "mt6701": ("SOIC-8", "MagnTek"),
    "as5600": ("SOIC-8", "ams OSRAM"),
    "ne555": ("SOIC-8", "Texas Instruments"),
    "stm32f103": ("LQFP-48", "STMicroelectronics"),
    "stm32": ("LQFP-48", "STMicroelectronics"),
    "esp32": ("QFN-48", "Espressif"),
    "rp2040": ("QFN-56", "Raspberry Pi"),
    "tps5430": ("SOIC-8", "Texas Instruments"),
    "tps54": ("SOIC-8", "Texas Instruments"),
    "lm2596": ("SOT-223", "Texas Instruments"),
    "ams1117": ("SOT-223", "Advanced Monolithic Systems"),
    "ads1115": ("MSOP-10", "Texas Instruments"),
    "bmi270": ("DFN-14", "Bosch Sensortec"),
    "bno055": ("DFN-28", "Bosch Sensortec"),
    "ch340": ("SOIC-16", "WCH"),
    "ws2812": ("QFN-4", "Worldsemi"),
}

_EXPLICIT_ECAD_PKG_RE = re.compile(
    r"\b(?:ufqfpn|qfpn|wqfn|vqfn|uqfn|qfn|udfn|tdfn|dfn|wson|son|lga|mlf|"
    r"lqfp|tqfp|pqfp|qfp|tssop|vssop|msop|qsop|ssop|soic|sop|"
    r"sot[-_ ]?\d+|to[-_ ]?252|dpak|d2pak|sc[-_ ]?70|"
    r"fbga|tfbga|ufbga|lfbga|vfbga|wlcsp|dsbga|bga|csp)(?:[-_ ]?\d{1,3})?\b",
    re.IGNORECASE,
)


def _extract_pkg_family_bucket(text: str) -> str:
  """Classifies an explicit package token into a coarse JEDEC family bucket."""
  low = text.lower()
  if re.search(
      r"\b(?:ufqfpn|qfpn|wqfn|vqfn|uqfn|qfn|lga|mlf)(?:[-_ ]?\d{1,3})?\b", low
  ):
    return "qfn"
  if re.search(r"\b(?:udfn|tdfn|dfn|wson|son)(?:[-_ ]?\d{1,3})?\b", low):
    return "dfn"
  if re.search(r"\b(?:lqfp|tqfp|pqfp|qfp)(?:[-_ ]?\d{1,3})?\b", low):
    return "qfp"
  if re.search(
      r"\b(?:fbga|tfbga|ufbga|lfbga|vfbga|wlcsp|dsbga|bga|csp)(?:[-_"
      r" ]?\d{1,3})?\b",
      low,
  ):
    return "bga"
  if re.search(r"\b(?:sot[-_ ]?223|to[-_ ]?252|dpak|d2pak)\b", low):
    return "sot223"
  if re.search(r"\b(?:sot[-_ ]?(?:23|323|363|563)|sc[-_ ]?70)\b", low):
    return "sot23"
  if re.search(r"\b(?:tssop)(?:[-_ ]?\d{1,3})?\b", low):
    return "tssop"
  if re.search(r"\b(?:msop|vssop)(?:[-_ ]?\d{1,3})?\b", low):
    return "msop"
  if re.search(r"\b(?:ssop|qsop)(?:[-_ ]?\d{1,3})?\b", low):
    return "ssop"
  if re.search(r"\b(?:soic|sop)(?:[-_ ]?\d{1,3})?\b", low):
    return "soic"
  return ""


def _match_known_ecad_mpn_default(raw_text: str) -> tuple[str, str, str]:
  """Matches `_STANDARD_IC_PACKAGE_HINTS` without hijacking sub-MPNs/packages.

  Args:
    raw_text: Raw query or part description string to inspect.

  Returns:
    A `("", default_pkg, default_mfg)` tuple with zero distributor SKU codes.
  """
  low = (raw_text or "").lower()
  explicit_bucket = _extract_pkg_family_bucket(low)
  for mpn_tok, (pkg_h, mfg_h) in _STANDARD_IC_PACKAGE_HINTS.items():
    if mpn_tok not in low:
      continue
    if mpn_tok == "stm32" and re.search(r"\bstm32(?!f103\b)[a-z]\d", low):
      return ("", "", mfg_h)
    if mpn_tok == "esp32" and re.search(r"\besp32[-_ ]?[a-z]\d", low):
      return ("", "", mfg_h)
    if mpn_tok == "tps54" and re.search(r"\btps54(?!30\b)\d", low):
      return ("", "", mfg_h)
    default_bucket = _extract_pkg_family_bucket(pkg_h)
    if explicit_bucket and default_bucket and explicit_bucket != default_bucket:
      if mpn_tok == "mt6701" and explicit_bucket == "qfn":
        return ("", "QFN-16", mfg_h)
      return ("", "", mfg_h)
    if mpn_tok == "mt6701" and "qfn" in low:
      return ("", "QFN-16", mfg_h)
    return ("", "" if explicit_bucket else pkg_h, mfg_h)
  return ("", "", "")


_EIA_CHIP_PASSIVE_DIMS_MM: dict[str, tuple[float, float, float, float]] = {
    "0201": (0.60, 0.30, 0.26, 0.15),
    "0402": (1.00, 0.50, 0.35, 0.25),
    "0603": (1.60, 0.80, 0.45, 0.35),
    "0805": (2.00, 1.25, 0.60, 0.45),
    "1206": (3.20, 1.60, 0.80, 0.55),
    "1210": (3.20, 2.50, 0.95, 0.60),
    "2010": (5.00, 2.50, 0.80, 0.65),
    "2512": (6.30, 3.20, 0.95, 0.75),
}


def _infer_ecad_jedec_package_spec(
    raw_text: str,
    pkg_hint: str = "",
    params_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Infers JEDEC 3D package dimensions, pin count, pitch, and courtyard metadata."""
  params = dict(params_override or {})
  explicit_pkg = str(params.get("package") or pkg_hint or "").strip()
  combined = f"{explicit_pkg} {raw_text}".strip()
  low = combined.lower()

  # Apply known MPN package hints only when no explicit package token was supplied.
  if not explicit_pkg and not _EXPLICIT_ECAD_PKG_RE.search(low):
    _, default_pkg, _ = _match_known_ecad_mpn_default(low)
    if default_pkg:
      explicit_pkg = default_pkg
      combined = f"{explicit_pkg} {combined}".strip()
      low = combined.lower()

  dim_m = re.search(
      r"(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)(?:\s*[xX×]\s*(\d+(?:\.\d+)?))?\s*(?:mm)?",
      combined,
  )
  pitch_m = re.search(
      r"(?:\bp\s*=?\s*|\bpitch\s*=?\s*)(\d+(?:\.\d+)?)\s*(?:mm)?",
      low,
  )

  def _parse_pin_count(prefix_regex: str, default_n: int) -> int:
    if params.get("pin_count") is not None:
      return max(2, int(params["pin_count"]))
    # Prefer authoritative `explicit_pkg` before scanning the full query string.
    if explicit_pkg:
      m_exp = re.search(
          r"\b" + prefix_regex + r"[-_ ]?(\d{1,3})\b", explicit_pkg.lower()
      )
      if m_exp:
        return max(2, int(m_exp.group(1)))
    m_p = re.search(r"\b" + prefix_regex + r"[-_ ]?(\d{1,3})\b", low)
    if m_p:
      return max(2, int(m_p.group(1)))
    m_any = re.search(
        r"\b(\d{1,3})\s*(?:pin|pins|lead|leads|ball|balls)\b", low
    )
    if m_any:
      return max(2, int(m_any.group(1)))
    return default_n

  has_ic_pkg_tok = bool(_EXPLICIT_ECAD_PKG_RE.search(low))

  # 1. Shielded SMD power inductor
  if not has_ic_pkg_tok and any(
      kw in low
      for kw in (
          "inductor",
          "choke",
          "ihlp",
          "xal",
          "cdrh",
          "srn",
          "nr30",
          "nr40",
          "nr50",
          "nr60",
      )
  ):
    if "0630" in low:
      body_l, body_w, body_h = 6.6, 6.4, 3.0
    elif "1040" in low:
      body_l, body_w, body_h = 11.0, 10.0, 4.0
    elif dim_m:
      body_l = float(dim_m.group(1))
      body_w = float(dim_m.group(2))
      body_h = (
          float(dim_m.group(3)) if dim_m.group(3) else max(1.8, body_l * 0.45)
      )
    else:
      body_l, body_w, body_h = 4.0, 4.0, 2.0
    pad_w = round(max(0.8, body_l * 0.26), 3)
    pad_h = round(body_w * 0.82, 3)
    pitch = round(body_l - pad_w, 3)
    pkg_code = explicit_pkg or f"IND-SMD-{body_l:g}x{body_w:g}"
    span_x, span_y = body_l + 0.5, body_w
    return {
        "package_family": "SMD_INDUCTOR",
        "package_code": pkg_code,
        "package_assumed_fallback": False,
        "pin_count": 2,
        "pad_pitch_mm": pitch,
        "body_l_mm": round(body_l, 3),
        "body_w_mm": round(body_w, 3),
        "body_h_mm": round(body_h, 3),
        "pad_len_mm": pad_w,
        "pad_width_mm": pad_h,
        "span_x_mm": round(span_x, 3),
        "span_y_mm": round(span_y, 3),
        "body_size_lxwxh_mm": [
            round(body_l, 3),
            round(body_w, 3),
            round(body_h, 3),
        ],
        "courtyard_size_mm": [round(span_x + 0.5, 3), round(span_y + 0.5, 3)],
    }

  # 2. 2-terminal EIA SMD chip passives (0201..2512)
  eia_match = re.search(r"\b(0201|0402|0603|0805|1206|1210|2010|2512)\b", low)
  if not has_ic_pkg_tok and (
      eia_match
      or any(
          kw in low
          for kw in ("resistor", "capacitor", "mlcc", "ferrite", "diode", "tvs")
      )
  ):
    eia_code = eia_match.group(1) if eia_match else "0603"
    body_l, body_w, body_h, endcap = _EIA_CHIP_PASSIVE_DIMS_MM.get(
        eia_code, _EIA_CHIP_PASSIVE_DIMS_MM["0603"]
    )
    pitch = round(body_l - endcap * 0.6, 3)
    pad_len = round(endcap + 0.35, 3)
    pad_wid = round(body_w + 0.15, 3)
    span_x = pitch + pad_len
    span_y = max(body_w, pad_wid)
    return {
        "package_family": "CHIP_PASSIVE",
        "package_code": f"EIA-{eia_code}",
        "package_assumed_fallback": False,
        "eia_code": eia_code,
        "pin_count": 2,
        "pad_pitch_mm": pitch,
        "body_l_mm": body_l,
        "body_w_mm": body_w,
        "body_h_mm": body_h,
        "endcap_len_mm": endcap,
        "pad_len_mm": pad_len,
        "pad_width_mm": pad_wid,
        "span_x_mm": round(span_x, 3),
        "span_y_mm": round(span_y, 3),
        "body_size_lxwxh_mm": [body_l, body_w, body_h],
        "courtyard_size_mm": [round(span_x + 0.4, 3), round(span_y + 0.4, 3)],
    }

  # 3. BGA / WLCSP (supports both hyphenated `BGA-256` and non-hyphenated `BGA256`)
  if re.search(
      r"\b(?:fbga|tfbga|ufbga|lfbga|vfbga|wlcsp|dsbga|bga|csp)(?:[-_"
      r" ]?\d{1,3})?\b",
      low,
  ):
    is_wlcsp = "wlcsp" in low or "dsbga" in low
    pin_count = _parse_pin_count(
        r"(?:fbga|tfbga|ufbga|lfbga|vfbga|wlcsp|dsbga|bga|csp)",
        16 if is_wlcsp else 64,
    )
    grid_n = max(2, int(math.ceil(math.sqrt(pin_count))))
    if pitch_m:
      default_bga_pitch = float(pitch_m.group(1))
    elif is_wlcsp:
      default_bga_pitch = 0.4
    elif "ufbga" in low or "tfbga" in low:
      default_bga_pitch = 0.5
    else:
      default_bga_pitch = 0.8
    pitch = float(
        params.get("pad_pitch_mm")
        or params.get("pitch_mm")
        or default_bga_pitch
    )
    default_sq = max(1.6, (grid_n - 1) * pitch + (0.6 if is_wlcsp else 1.4))
    body_l = float(
        params.get("body_length_mm")
        or (dim_m.group(1) if dim_m else default_sq)
    )
    body_w = float(
        params.get("body_width_mm") or (dim_m.group(2) if dim_m else default_sq)
    )
    body_h = float(params.get("body_height_mm") or (0.55 if is_wlcsp else 1.05))
    ball_d = round(min(pitch * 0.55, 0.45), 3)
    pkg_code = explicit_pkg or f"{'WLCSP' if is_wlcsp else 'BGA'}-{pin_count}"
    return {
        "package_family": "BGA",
        "package_code": pkg_code,
        "package_assumed_fallback": False,
        "pin_count": pin_count,
        "grid_n": grid_n,
        "pad_pitch_mm": round(pitch, 3),
        "ball_diam_mm": ball_d,
        "body_l_mm": round(body_l, 3),
        "body_w_mm": round(body_w, 3),
        "body_h_mm": round(body_h, 3),
        "span_x_mm": round(body_l, 3),
        "span_y_mm": round(body_w, 3),
        "body_size_lxwxh_mm": [
            round(body_l, 3),
            round(body_w, 3),
            round(body_h, 3),
        ],
        "courtyard_size_mm": [round(body_l + 0.6, 3), round(body_w + 0.6, 3)],
    }

  # 4. SOT-223 / TO-252
  if re.search(r"\b(?:sot[-_ ]?223|to[-_ ]?252|dpak|d2pak)\b", low):
    body_l = float(params.get("body_length_mm") or 6.5)
    body_w = float(params.get("body_width_mm") or 3.5)
    body_h = float(params.get("body_height_mm") or 1.65)
    pitch = float(params.get("pad_pitch_mm") or 2.3)
    span_y = 7.0
    return {
        "package_family": "SOT-223",
        "package_code": explicit_pkg or "SOT-223-4",
        "package_assumed_fallback": False,
        "pin_count": 4,
        "pad_pitch_mm": round(pitch, 3),
        "body_l_mm": round(body_l, 3),
        "body_w_mm": round(body_w, 3),
        "body_h_mm": round(body_h, 3),
        "span_x_mm": round(body_l, 3),
        "span_y_mm": round(span_y, 3),
        "body_size_lxwxh_mm": [
            round(body_l, 3),
            round(body_w, 3),
            round(body_h, 3),
        ],
        "courtyard_size_mm": [round(body_l + 0.6, 3), round(span_y + 0.8, 3)],
    }

  # 5. SOT-23 / SOT-323 / SC-70
  if re.search(r"\b(?:sot[-_ ]?(?:23|323|363|563)|sc[-_ ]?70)\b", low):
    if re.search(r"sot[-_ ]?23[-_ ]?6|sot[-_ ]?(?:363|563)", low):
      pin_count = 6
    elif re.search(r"sot[-_ ]?23[-_ ]?5", low):
      pin_count = 5
    else:
      pin_count = int(params.get("pin_count") or 3)
    is_small = bool(re.search(r"sot[-_ ]?(?:323|363|563)|sc[-_ ]?70", low))
    body_l = float(params.get("body_length_mm") or (2.0 if is_small else 2.9))
    body_w = float(params.get("body_width_mm") or (1.25 if is_small else 1.6))
    body_h = float(params.get("body_height_mm") or (0.95 if is_small else 1.1))
    pitch = float(params.get("pad_pitch_mm") or (0.65 if is_small else 0.95))
    span_y = 2.1 if is_small else 2.8
    return {
        "package_family": "SOT-23",
        "package_code": (
            explicit_pkg
            or (f"SOT-23-{pin_count}" if pin_count != 3 else "SOT-23")
        ),
        "package_assumed_fallback": False,
        "pin_count": pin_count,
        "pad_pitch_mm": round(pitch, 3),
        "body_l_mm": round(body_l, 3),
        "body_w_mm": round(body_w, 3),
        "body_h_mm": round(body_h, 3),
        "span_x_mm": round(body_l, 3),
        "span_y_mm": round(span_y, 3),
        "body_size_lxwxh_mm": [
            round(body_l, 3),
            round(body_w, 3),
            round(body_h, 3),
        ],
        "courtyard_size_mm": [round(body_l + 0.5, 3), round(span_y + 0.6, 3)],
    }

  # 6. QFN / UFQFPN / DFN / WSON / LGA (supports hyphenated & non-hyphenated tokens)
  if re.search(
      r"\b(?:ufqfpn|qfpn|wqfn|vqfn|uqfn|qfn|udfn|tdfn|dfn|wson|son|lga|mlf)(?:[-_"
      r" ]?\d{1,3})?\b",
      low,
  ):
    is_dfn = bool(
        re.search(r"\b(?:udfn|tdfn|dfn|wson|son)(?:[-_ ]?\d{1,3})?\b", low)
    )
    raw_pins = _parse_pin_count(
        r"(?:ufqfpn|qfpn|wqfn|vqfn|uqfn|qfn|udfn|tdfn|dfn|wson|son|lga|mlf)",
        8 if is_dfn else 16,
    )
    sides = 2 if is_dfn else 4
    pin_count = max(sides * 2, ((raw_pins + sides - 1) // sides) * sides)
    pins_per_side = pin_count // sides
    pitch = float(
        params.get("pad_pitch_mm")
        or params.get("pitch_mm")
        or (pitch_m.group(1) if pitch_m else (0.4 if pin_count > 48 else 0.5))
    )
    if dim_m:
      body_l = float(dim_m.group(1))
      body_w = float(dim_m.group(2))
    else:
      default_span = max(
          2.0, (pins_per_side + (0 if is_dfn else 1)) * pitch + 0.5
      )
      body_l = float(params.get("body_length_mm") or default_span)
      body_w = float(
          params.get("body_width_mm")
          or (
              max(2.0, default_span)
              if not is_dfn
              else max(2.0, default_span + 0.5)
          )
      )
    body_h = float(params.get("body_height_mm") or 0.85)
    pad_len_mm = 0.45
    ep_l = round(
        max(0.4, min(body_l * 0.54, body_l - 2.0 * pad_len_mm - 0.3)), 3
    )
    ep_w = round(
        max(0.4, min(body_w * 0.54, body_w - 2.0 * pad_len_mm - 0.3)), 3
    )
    fam = "DFN" if is_dfn else "QFN"
    pkg_code = (
        explicit_pkg
        or f"{fam}-{pin_count}_{body_l:g}x{body_w:g}mm_P{pitch:g}mm"
    )
    return {
        "package_family": fam,
        "package_code": pkg_code,
        "package_assumed_fallback": False,
        "sides": sides,
        "pin_count": pin_count,
        "pad_pitch_mm": round(pitch, 3),
        "body_l_mm": round(body_l, 3),
        "body_w_mm": round(body_w, 3),
        "body_h_mm": round(body_h, 3),
        "exposed_thermal_pad_mm": [ep_l, ep_w],
        "pad_len_mm": pad_len_mm,
        "pad_width_mm": round(min(0.28, pitch * 0.52), 3),
        "span_x_mm": round(body_l + 0.2, 3),
        "span_y_mm": round(body_w + 0.2, 3),
        "body_size_lxwxh_mm": [
            round(body_l, 3),
            round(body_w, 3),
            round(body_h, 3),
        ],
        "courtyard_size_mm": [round(body_l + 0.7, 3), round(body_w + 0.7, 3)],
    }

  # 7. LQFP / TQFP / QFP (4-sided gull-wing; supports hyphenated & non-hyphenated)
  if re.search(r"\b(?:lqfp|tqfp|pqfp|qfp)(?:[-_ ]?\d{1,3})?\b", low):
    raw_pins = _parse_pin_count(r"(?:lqfp|tqfp|pqfp|qfp)", 48)
    pin_count = max(16, ((raw_pins + 3) // 4) * 4)
    pins_per_side = pin_count // 4
    if pitch_m:
      default_qfp_pitch = float(pitch_m.group(1))
    elif pin_count == 32:
      default_qfp_pitch = 0.8
    elif pin_count >= 144:
      default_qfp_pitch = 0.4
    else:
      default_qfp_pitch = 0.5
    pitch = float(
        params.get("pad_pitch_mm")
        or params.get("pitch_mm")
        or default_qfp_pitch
    )
    default_sq = max(5.0, (pins_per_side - 1) * pitch + 1.5)
    body_l = float(
        params.get("body_length_mm")
        or (dim_m.group(1) if dim_m else default_sq)
    )
    body_w = float(
        params.get("body_width_mm") or (dim_m.group(2) if dim_m else default_sq)
    )
    body_h = float(
        params.get("body_height_mm") or (1.0 if "tqfp" in low else 1.4)
    )
    span_x = body_l + 2.0
    span_y = body_w + 2.0
    fam = "TQFP" if "tqfp" in low else "LQFP"
    return {
        "package_family": fam,
        "package_code": explicit_pkg or f"{fam}-{pin_count}",
        "package_assumed_fallback": False,
        "sides": 4,
        "pin_count": pin_count,
        "pad_pitch_mm": round(pitch, 3),
        "body_l_mm": round(body_l, 3),
        "body_w_mm": round(body_w, 3),
        "body_h_mm": round(body_h, 3),
        "lead_width_mm": round(min(0.27, pitch * 0.48), 3),
        "span_x_mm": round(span_x, 3),
        "span_y_mm": round(span_y, 3),
        "body_size_lxwxh_mm": [
            round(body_l, 3),
            round(body_w, 3),
            round(body_h, 3),
        ],
        "courtyard_size_mm": [round(span_x + 0.7, 3), round(span_y + 0.7, 3)],
    }

  # 8. Dual gull-wing (SOIC / SOP / TSSOP / MSOP / VSSOP / SSOP) & generic IC fallback
  assumed_fallback = False
  if re.search(r"\btssop(?:[-_ ]?\d{1,3})?\b", low):
    fam, def_pitch, def_bw, def_span, def_bh = "TSSOP", 0.65, 4.4, 6.4, 1.05
    def_pins = 16
  elif re.search(r"\b(?:msop|vssop)(?:[-_ ]?\d{1,3})?\b", low):
    fam, def_pitch, def_bw, def_span, def_bh = "MSOP", 0.50, 3.0, 4.9, 0.95
    def_pins = 8
  elif re.search(r"\b(?:ssop|qsop)(?:[-_ ]?\d{1,3})?\b", low):
    fam, def_pitch, def_bw, def_span, def_bh = "SSOP", 0.65, 5.3, 7.8, 1.70
    def_pins = 16
  elif re.search(r"\b(?:soic|sop)(?:[-_ ]?\d{1,3})?\b", low):
    fam, def_pitch, def_bw, def_span, def_bh = "SOIC", 1.27, 3.9, 6.0, 1.55
    def_pins = 8
  else:
    fam, def_pitch, def_bw, def_span, def_bh = (
        "GENERIC_IC",
        1.27,
        3.9,
        6.0,
        1.55,
    )
    def_pins = 8
    assumed_fallback = True

  raw_pins = _parse_pin_count(
      r"(?:tssop|vssop|msop|qsop|ssop|soic|sop|dip|ic)", def_pins
  )
  pin_count = max(4, ((raw_pins + 1) // 2) * 2)
  pins_per_side = pin_count // 2
  pitch = float(
      params.get("pad_pitch_mm")
      or params.get("pitch_mm")
      or (pitch_m.group(1) if pitch_m else def_pitch)
  )
  def_bl = max(3.0, (pins_per_side - 1) * pitch + 1.1)
  body_l = float(
      params.get("body_length_mm") or (dim_m.group(1) if dim_m else def_bl)
  )
  body_w = float(
      params.get("body_width_mm") or (dim_m.group(2) if dim_m else def_bw)
  )
  body_h = float(params.get("body_height_mm") or def_bh)
  span_y = max(
      body_w + 1.8, def_span if abs(body_w - def_bw) < 0.2 else body_w + 2.1
  )
  pkg_code = (
      explicit_pkg or f"{'SOIC' if fam == 'GENERIC_IC' else fam}-{pin_count}"
  )
  return {
      "package_family": fam,
      "package_code": pkg_code,
      "package_assumed_fallback": assumed_fallback,
      "sides": 2,
      "pin_count": pin_count,
      "pad_pitch_mm": round(pitch, 3),
      "body_l_mm": round(body_l, 3),
      "body_w_mm": round(body_w, 3),
      "body_h_mm": round(body_h, 3),
      "lead_width_mm": round(min(0.42, pitch * 0.45), 3),
      "span_x_mm": round(body_l, 3),
      "span_y_mm": round(span_y, 3),
      "body_size_lxwxh_mm": [
          round(body_l, 3),
          round(body_w, 3),
          round(body_h, 3),
      ],
      "courtyard_size_mm": [round(body_l + 0.6, 3), round(span_y + 0.7, 3)],
  }


def _synthesize_jedec_kicad_mod(
    jedec: Mapping[str, Any],
    *,
    footprint_name: str,
    part_id: str,
    mpn: str,
    step_path: str,
    output_kicad_mod_path: str,
) -> dict[str, Any]:
  """Synthesizes a JEDEC-compliant KiCad `.kicad_mod` SMD footprint when vendor shapes are absent."""
  fam = str(jedec.get("package_family") or "SOIC")
  pin_count = int(jedec.get("pin_count") or 8)
  pitch = float(jedec.get("pad_pitch_mm") or 1.27)
  body_l = float(jedec.get("body_l_mm") or 4.9)
  body_w = float(jedec.get("body_w_mm") or 3.9)
  pad_lines: list[str] = []
  xs: list[float] = [-body_l * 0.5, body_l * 0.5]
  ys: list[float] = [-body_w * 0.5, body_w * 0.5]
  layers_smd = '"F.Cu" "F.Paste" "F.Mask"'

  def _add_pad(
      num: str, px: float, py: float, pw: float, ph: float, shape: str = "rect"
  ) -> None:
    xs.extend([px - pw * 0.5, px + pw * 0.5])
    ys.extend([py - ph * 0.5, py + ph * 0.5])
    pad_lines.append(
        f'  (pad "{num}" smd {shape} (at {px:.4f} {py:.4f})'
        f" (size {pw:.4f} {ph:.4f}) (layers {layers_smd}))"
    )

  if fam in ("CHIP_PASSIVE", "SMD_INDUCTOR"):
    pw = float(jedec.get("pad_len_mm") or 0.8)
    ph = float(jedec.get("pad_width_mm") or 0.9)
    half_dx = max(0.25, pitch * 0.5)
    _add_pad("1", -half_dx, 0.0, pw, ph)
    _add_pad("2", half_dx, 0.0, pw, ph)
  elif fam == "BGA":
    grid_n = max(2, int(jedec.get("grid_n") or round(math.sqrt(pin_count))))
    ball_d = max(0.22, float(jedec.get("ball_diam_mm") or 0.4) * 0.85)
    row_letters = "ABCDEFGHJKLMNPRTUVWY"
    idx = 0
    for r in range(grid_n):
      for c in range(grid_n):
        if idx >= pin_count:
          break
        px = (c - (grid_n - 1) * 0.5) * pitch
        py = (r - (grid_n - 1) * 0.5) * pitch
        r_lbl = row_letters[r] if r < len(row_letters) else f"R{r + 1}"
        _add_pad(f"{r_lbl}{c + 1}", px, py, ball_d, ball_d, shape="circle")
        idx += 1
  elif fam == "SOT-223":
    span_y = float(jedec.get("span_y_mm") or 7.0)
    y_pad = (span_y - 1.5) * 0.5
    for i in range(3):
      _add_pad(str(i + 1), (i - 1) * pitch, y_pad, 0.75, 1.5)
    _add_pad("4", 0.0, -y_pad, 3.1, 1.6)
  elif fam == "SOT-23":
    span_y = float(jedec.get("span_y_mm") or 2.8)
    y_pad = (span_y - 0.9) * 0.5
    if pin_count == 3:
      _add_pad("1", -pitch, y_pad, 0.6, 1.0)
      _add_pad("2", pitch, y_pad, 0.6, 1.0)
      _add_pad("3", 0.0, -y_pad, 0.6, 1.0)
    elif pin_count == 5:
      for i in range(3):
        _add_pad(str(i + 1), (i - 1) * pitch, y_pad, 0.6, 1.0)
      _add_pad("4", pitch, -y_pad, 0.6, 1.0)
      _add_pad("5", -pitch, -y_pad, 0.6, 1.0)
    else:
      for i in range(3):
        _add_pad(str(i + 1), (i - 1) * pitch, y_pad, 0.6, 1.0)
      for i in range(3):
        _add_pad(str(4 + i), (1 - i) * pitch, -y_pad, 0.6, 1.0)
  elif fam in ("QFN", "DFN"):
    sides = int(jedec.get("sides") or (2 if fam == "DFN" else 4))
    pps = max(1, pin_count // sides)
    plen = float(jedec.get("pad_len_mm") or 0.55)
    pwid = float(jedec.get("pad_width_mm") or 0.28)
    pnum = 1
    if sides == 2:
      y_off = body_w * 0.5
      for i in range(pps):
        _add_pad(str(pnum), (i - (pps - 1) * 0.5) * pitch, y_off, pwid, plen)
        pnum += 1
      for i in range(pps):
        _add_pad(str(pnum), ((pps - 1) * 0.5 - i) * pitch, -y_off, pwid, plen)
        pnum += 1
    else:
      x_off = body_l * 0.5
      y_off = body_w * 0.5
      for i in range(pps):
        _add_pad(str(pnum), -x_off, (i - (pps - 1) * 0.5) * pitch, plen, pwid)
        pnum += 1
      for i in range(pps):
        _add_pad(str(pnum), (i - (pps - 1) * 0.5) * pitch, y_off, pwid, plen)
        pnum += 1
      for i in range(pps):
        _add_pad(str(pnum), x_off, ((pps - 1) * 0.5 - i) * pitch, plen, pwid)
        pnum += 1
      for i in range(pps):
        _add_pad(str(pnum), ((pps - 1) * 0.5 - i) * pitch, -y_off, pwid, plen)
        pnum += 1
    ep = jedec.get("exposed_thermal_pad_mm")
    if isinstance(ep, Sequence) and len(ep) >= 2:
      _add_pad(str(pin_count + 1), 0.0, 0.0, float(ep[0]), float(ep[1]))
  elif int(jedec.get("sides") or 2) == 4:
    pps = max(1, pin_count // 4)
    pwid = float(jedec.get("lead_width_mm") or 0.27)
    plen = 1.25
    x_off = (float(jedec.get("span_x_mm") or body_l + 2.0) - plen) * 0.5
    y_off = (float(jedec.get("span_y_mm") or body_w + 2.0) - plen) * 0.5
    pnum = 1
    for i in range(pps):
      _add_pad(str(pnum), -x_off, (i - (pps - 1) * 0.5) * pitch, plen, pwid)
      pnum += 1
    for i in range(pps):
      _add_pad(str(pnum), (i - (pps - 1) * 0.5) * pitch, y_off, pwid, plen)
      pnum += 1
    for i in range(pps):
      _add_pad(str(pnum), x_off, ((pps - 1) * 0.5 - i) * pitch, plen, pwid)
      pnum += 1
    for i in range(pps):
      _add_pad(str(pnum), ((pps - 1) * 0.5 - i) * pitch, -y_off, pwid, plen)
      pnum += 1
  else:
    pps = max(1, pin_count // 2)
    pwid = float(jedec.get("lead_width_mm") or 0.42)
    plen = 1.35
    y_off = (float(jedec.get("span_y_mm") or body_w + 2.0) - plen) * 0.5
    pnum = 1
    for i in range(pps):
      _add_pad(str(pnum), (i - (pps - 1) * 0.5) * pitch, y_off, pwid, plen)
      pnum += 1
    for i in range(pps):
      _add_pad(str(pnum), ((pps - 1) * 0.5 - i) * pitch, -y_off, pwid, plen)
      pnum += 1

  min_x, max_x = min(xs) - 0.25, max(xs) + 0.25
  min_y, max_y = min(ys) - 0.25, max(ys) + 0.25
  clean_fp = re.sub(
      r"[^a-zA-Z0-9_.-]+", "_", footprint_name or mpn or part_id or "JEDEC_SMD"
  )
  model_block = ""
  if step_path:
    model_block = (
        f'\n  (model "{step_path}"\n'
        "    (offset (xyz 0 0 0))\n"
        "    (scale (xyz 1 1 1))\n"
        "    (rotate (xyz 0 0 0))\n"
        "  )"
    )
  fab_rect = (
      f"  (fp_rect (start {-body_l * 0.5:.4f} {-body_w * 0.5:.4f})"
      f" (end {body_l * 0.5:.4f} {body_w * 0.5:.4f})"
      ' (stroke (width 0.1) (type solid)) (fill none) (layer "F.Fab"))'
  )
  crt_rect = (
      f"  (fp_rect (start {min_x:.4f} {min_y:.4f}) (end {max_x:.4f}"
      f" {max_y:.4f}) (stroke (width 0.05) (type solid)) (fill none) (layer"
      ' "F.CrtYd"))'
  )
  mod_text = (
      f'(footprint "{clean_fp}" (version 20221018) (generator "gemcad_cots")\n '
      f' (layer "F.Cu")\n  (descr "{mpn} ({part_id}) — JEDEC'
      f' {jedec.get("package_code", clean_fp)}")\n  (tags "COTS JEDEC {part_id}'
      f' {mpn}")\n  (attr smd)\n  (fp_text reference "REF**" (at 0'
      f' {min_y - 0.9:.3f}) (layer "F.SilkS") (effects (font (size 1 1)'
      f' (thickness 0.15))))\n  (fp_text value "{clean_fp}" (at 0'
      f' {max_y + 0.9:.3f}) (layer "F.Fab") (effects (font (size 1 1)'
      " (thickness 0.15))))\n"
      + "\n".join([crt_rect, fab_rect] + pad_lines)
      + model_block
      + "\n)\n"
  )
  pathlib.Path(output_kicad_mod_path).write_text(mod_text, encoding="utf-8")
  return {
      "kicad_mod_path": output_kicad_mod_path,
      "footprint_name": clean_fp,
      "pad_count": len(pad_lines),
      "courtyard_size_mm": [round(max_x - min_x, 3), round(max_y - min_y, 3)],
      "attribution": "GemCAD JEDEC IPC-7351 Parametric Footprint",
  }


def _match_maker_cots_spec(
    query: str,
    part_number: str,
    *,
    explicit_catalog: bool,
    params_override: Mapping[str, Any],
) -> dict[str, Any] | None:
  """Pillar 1: Matches built-in Apache-2.0 `maker_cots` robotics/maker parts."""
  if _maker_cots_catalog is None:
    return None
  raw = f"{query} {part_number}".strip()
  if not raw:
    return None
  # Distinct maker/robotics part IDs and required model-identifying tokens for
  # auto-routing when catalog="auto". Never match generic category words alone
  # (e.g. "BLDC torque motor" must NOT falsely match `cubemars_ak60_6`).
  auto_maker_distinctive_tokens: dict[str, tuple[str, ...]] = {
      "sg90": ("sg90", "towerpro sg90"),
      "mg996r": ("mg996", "mg995", "towerpro mg996"),
      "n20_gearmotor": ("n20", "ga12-n20", "ga12_n20"),
      "gt2_20t_pulley": ("gt2",),
      "cubemars_ak60_6": ("cubemars", "ak60"),
      "raspberrypi_pi_5": (
          "raspberry pi 5",
          "raspberrypi_pi_5",
          "rpi5",
          "pi 5",
          "pi5",
      ),
      "realsense_d435i": ("realsense", "d435"),
      "xiao_esp32s3_sense": ("xiao", "esp32s3", "esp32-s3"),
      "buck_5v5a": ("buck_5v5a", "xl4015", "5v5a"),
      "xt60e_m": ("xt60",),
      "potentiometer_wh148": ("wh148",),
      "oled_1_3_i2c": (
          "sh1106",
          "oled_1_3",
          "1.3 oled",
          '1.3" oled',
          "1.3in oled",
      ),
      "fdm_clearance_rules": ("fdm_clearance", "fdm clearance", "fdm_rules"),
  }
  auto_maker_ids = frozenset(auto_maker_distinctive_tokens.keys())
  resolved = _maker_cots_catalog.resolve_part_id(
      part_number or query
  ) or _maker_cots_catalog.resolve_part_id(raw)
  matched_id: str | None = None
  raw_low = raw.lower()
  if resolved:
    if explicit_catalog or resolved in auto_maker_ids:
      matched_id = resolved
  else:
    hits = _maker_cots_catalog.search_maker_parts(raw, limit=5)
    for h in hits:
      pid = str(h.get("part_id") or "")
      sc = float(h.get("match_score") or 0.0)
      if explicit_catalog and sc >= 9.0:
        matched_id = pid
        break
      if (not explicit_catalog) and pid in auto_maker_ids and sc >= 18.0:
        req_tokens = auto_maker_distinctive_tokens.get(pid, ())
        if any(tok in raw_low for tok in req_tokens):
          matched_id = pid
          break
  if not matched_id:
    return None
  clearance_mm = float(params_override.get("clearance_mm") or 0.0)
  length_mm = (
      float(params_override["length_mm"])
      if params_override.get("length_mm") is not None
      else None
  )
  cutout_mode = bool(params_override.get("cutout_mode", False))
  built = _maker_cots_catalog.build_maker_part(
      matched_id,
      clearance_mm=clearance_mm,
      length_mm=length_mm,
      cutout_mode=cutout_mode,
      build_solid=False,
  )
  spec_d = built["spec"]
  return {
      "kind": "maker_cots",
      "maker_part_id": matched_id,
      "catalog": "maker_cots",
      "part_number": part_number or matched_id,
      "mpn": matched_id.upper(),
      "title": spec_d["display_name"],
      "manufacturer": spec_d["standard_or_manufacturer"],
      "category": spec_d["category"],
      "clearance_mm": clearance_mm,
      "length_mm": length_mm,
      "cutout_mode": cutout_mode,
      "maker_cots_script": built["build123d_script"],
      "distributor_url": spec_d.get("official_reference_url", ""),
      "specs": {
          "part_id": matched_id,
          "mass_g": spec_d["mass_g"],
          "bbox_mm": spec_d["bbox"],
          **dict(spec_d.get("dimensions_mm") or {}),
          **dict(spec_d.get("electrical_or_mechanical") or {}),
      },
      "mating_specs": {
          "mounting_holes": built["mounting_holes"],
          "clearances_mm": spec_d.get("clearances_mm", {}),
          "notes": spec_d.get("notes", []),
      },
  }


def _parse_cots_query_spec(
    query: str,
    catalog: str,
    part_number: str,
    params_override: Mapping[str, Any],
    *,
    remote_deadline_monotonic: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
  """Resolves a natural-language query or part number into a normalized kosher COTS spec."""
  raw = f"{query} {part_number}".strip()
  low = raw.lower()
  cat_norm = (catalog or "auto").strip().lower()
  # Legacy aliases map cleanly to kosher catalogs without vendor SKU tables.
  is_legacy_ecad_alias = cat_norm in ("lcsc_easyeda", "lcsc", "easyeda")
  if is_legacy_ecad_alias:
    cat_norm = "iso_standards"

  # 0. Pillar 1a: Built-in Apache-2.0 `maker_cots` robotics/maker library
  if cat_norm in ("maker_cots", "maker", "auto"):
    maker_hit = _match_maker_cots_spec(
        query=query,
        part_number=part_number,
        explicit_catalog=(cat_norm in ("maker_cots", "maker")),
        params_override=params_override,
    )
    if maker_hit is not None:
      return maker_hit
    if cat_norm in ("maker_cots", "maker"):
      return {
          "kind": "not_found",
          "catalog": "maker_cots",
          "part_number": part_number or query.strip(),
          "searched_scopes": ["maker_cots"],
      }

  # 1. Pillar 1b: Explicit local installed KiCad/FreeCAD libraries
  if cat_norm == "local_libraries":
    local_hits = _search_local_cad_libraries(
        query=query, part_number=part_number, max_results=8
    )
    if local_hits:
      top = dict(local_hits[0])
      top["remote_candidates"] = local_hits
      return top
    return {
        "kind": "not_found",
        "catalog": "local_libraries",
        "part_number": part_number or query.strip(),
        "searched_scopes": ["local_libraries"],
    }

  # 1b. Public open-source 3D CAD repo catalogs (`kicad_3d`, GitHub CAD libs)
  if cat_norm in ("kicad_3d", "adafruit", "sparkfun", "freecad_library"):
    if cat_norm in ("kicad_3d", "freecad_library"):
      local_hits = _search_local_cad_libraries(
          query=query, part_number=part_number, max_results=4
      )
      if local_hits:
        top = dict(local_hits[0])
        top["remote_candidates"] = local_hits
        return top
    repo_hits = _search_remote_cad_repo(
        cat_norm,
        query=query,
        part_number=part_number,
        max_results=8,
        deadline_monotonic=remote_deadline_monotonic,
    )
    if repo_hits:
      top = dict(repo_hits[0])
      top["remote_candidates"] = repo_hits
      return top
    return {
        "kind": "not_found",
        "catalog": cat_norm,
        "part_number": part_number or query.strip(),
        "searched_scopes": [cat_norm],
    }

  # 2. ECAD official distributor / JEDEC package queries
  ecad_keywords = (
      "ne555",
      "mt6701",
      "as5600",
      "stm32",
      "esp32",
      "rp2040",
      "tps54",
      "tps62",
      "lm2596",
      "ams1117",
      "ads1115",
      "bmi270",
      "bno055",
      "usb-c",
      "usbc",
      "usb4085",
      "usb4105",
      "jst",
      "molex",
      "soic",
      "tssop",
      "vssop",
      "msop",
      "ssop",
      "qsop",
      "ufqfpn",
      "qfpn",
      "qfn",
      "wqfn",
      "vqfn",
      "uqfn",
      "dfn",
      "udfn",
      "tdfn",
      "wson",
      "lqfp",
      "tqfp",
      "qfp",
      "bga",
      "fbga",
      "tfbga",
      "ufbga",
      "wlcsp",
      "sot-23",
      "sot23",
      "sot-223",
      "sot223",
      "0201",
      "0402",
      "0603",
      "0805",
      "1206",
      "1210",
      "ch340",
      "ws2812",
      "mosfet",
      "opamp",
      "resistor",
      "capacitor",
      "mlcc",
      "inductor",
      "diode",
      "digikey",
      "mouser",
      "octopart",
      "nexar",
  )

  has_explicit_pkg_override = bool(
      str(params_override.get("package") or "").strip()
  )
  if (
      cat_norm in ("digikey", "mouser", "nexar_octopart", "octopart", "nexar")
      or is_legacy_ecad_alias
      or has_explicit_pkg_override
      or (
          cat_norm in ("auto", "iso_standards")
          and any(k in low for k in ecad_keywords)
      )
  ):
    _, matched_pkg, matched_mfg = _match_known_ecad_mpn_default(raw)
    default_pkg = matched_pkg
    default_mfg = matched_mfg or "JEDEC / Official Distributor"
    jedec_spec = _infer_ecad_jedec_package_spec(
        raw, pkg_hint=default_pkg, params_override=params_override
    )
    pn_resolved = (
        part_number.strip() or query.strip() or jedec_spec["package_code"]
    )
    mpn_resolved = (
        query.strip() or part_number.strip() or jedec_spec["package_code"]
    )
    eff_ecad_cat = (
        "nexar_octopart"
        if cat_norm in ("octopart", "nexar")
        else ("iso_standards" if cat_norm == "auto" else cat_norm)
    )
    return {
        "kind": "ecad_component",
        "catalog": eff_ecad_cat,
        "search_keyword": query or part_number,
        "part_number": pn_resolved,
        "mpn": mpn_resolved,
        "title": f"{default_mfg} {mpn_resolved} ({jedec_spec['package_code']})",
        "manufacturer": default_mfg,
        "category": "electronic_component",
        "jedec_package": jedec_spec,
        "specs": {
            "part_number": pn_resolved,
            "mpn": mpn_resolved,
            "package": jedec_spec["package_code"],
            "package_family": jedec_spec["package_family"],
            "pin_count": jedec_spec["pin_count"],
            "pad_pitch_mm": jedec_spec["pad_pitch_mm"],
            "body_size_lxwxh_mm": jedec_spec["body_size_lxwxh_mm"],
        },
        "mating_specs": {
            "package_family": jedec_spec["package_family"],
            "package_code": jedec_spec["package_code"],
            "pin_count": jedec_spec["pin_count"],
            "pad_pitch_mm": jedec_spec["pad_pitch_mm"],
            "body_size_lxwxh_mm": jedec_spec["body_size_lxwxh_mm"],
            "courtyard_size_mm": jedec_spec["courtyard_size_mm"],
            **(
                {"exposed_thermal_pad_mm": jedec_spec["exposed_thermal_pad_mm"]}
                if "exposed_thermal_pad_mm" in jedec_spec
                else {}
            ),
        },
    }

  # 2b. Parse metric size M1.6..M24 (tracking unsupported M<N>) and length.
  unsupported_metric_key: str | None = None
  m_match = _METRIC_SIZE_ANY_RE.search(raw)
  metric_key = "M3"
  if m_match:
    cand_m = m_match.group(1).upper()
    if cand_m in _METRIC_FASTENER_TABLE:
      metric_key = cand_m
    else:
      unsupported_metric_key = cand_m
  if "size" in params_override and params_override["size"] is not None:
    raw_sz_full = str(params_override["size"]).strip().upper()
    if raw_sz_full.startswith("M") and raw_sz_full.count("-") <= 1:
      raw_sz = raw_sz_full.split("-")[0]
      if raw_sz in _METRIC_FASTENER_TABLE:
        metric_key = raw_sz
        unsupported_metric_key = None
      elif re.fullmatch(r"M\d+(?:\.\d+)?", raw_sz):
        unsupported_metric_key = raw_sz
  m_info = _METRIC_FASTENER_TABLE[metric_key]
  std_cat = "iso_standards" if cat_norm in ("auto", "mcmaster") else cat_norm

  def _unsupported_metric_spec() -> dict[str, Any]:
    return {
        "kind": "unsupported_metric_size",
        "catalog": std_cat,
        "part_number": part_number or query.strip(),
        "requested_metric_size": unsupported_metric_key or "",
        "supported_metric_sizes": list(_METRIC_FASTENER_TABLE.keys()),
        "error_code": "unsupported_metric_thread_size",
        "error": (
            "Unsupported metric fastener thread size"
            f" {unsupported_metric_key!r}. Supported ISO metric sizes:"
            f" {', '.join(_METRIC_FASTENER_TABLE.keys())}."
        ),
    }

  len_match = re.search(
      r"(?:(?:\bx|(?<=\d)x)\s*|\bL\s*=?\s*|\blength\s*=?\s*)(\d+(?:\.\d+)?)\s*(?:mm)?\b",
      raw,
      re.IGNORECASE,
  )
  if not len_match:
    len_match = re.search(r"\b(\d+(?:\.\d+)?)\s*mm\b", raw, re.IGNORECASE)
  length_mm = float(
      params_override.get("length_mm")
      or params_override.get("length")
      or (len_match.group(1) if len_match else 10.0)
  )

  # 3. Standard mechanical hardware (strictly ISO/DIN/ASME designations, zero
  # vendor SKU tables).
  if "heat-set" in low or "heat set" in low or "insert" in low:
    if unsupported_metric_key is not None:
      return _unsupported_metric_spec()
    insert_pn = part_number or f"HEATSET-{metric_key}"
    return {
        "kind": "heat_set_insert",
        "catalog": std_cat,
        "part_number": insert_pn,
        "mpn": f"BRASS-INSERT-{metric_key}",
        "title": (
            f"{insert_pn} — {metric_key}x{m_info['pitch_mm']} Tapered Brass"
            " Heat-Set Insert for Thermoplastics"
        ),
        "manufacturer": "Standard Brass Heat-Set Insert",
        "category": "heat_set_insert",
        "metric_key": metric_key,
        "bd_size": (
            f"{m_info['size']}-Standard"
            if metric_key in ("M2", "M3")
            else "M3-0.5-Standard"
        ),
        "material": "360 Free-Machining Brass",
        "youngs_modulus_mpa": 97000.0,
        "density_kg_m3": 8490.0,
        "specs": {
            "standard_designation": insert_pn,
            "internal_thread": m_info["size"],
            "installed_length_mm": m_info["heat_set_depth_mm"],
            "material": "360 Brass",
            "rohs_compliant": True,
        },
        "mating_specs": {
            "mounting_hole_diameter_mm": m_info["heat_set_bore_mm"],
            "min_hole_depth_mm": round(m_info["heat_set_depth_mm"] + 1.0, 2),
            "min_boss_outer_diameter_mm": round(
                m_info["heat_set_bore_mm"] * 2.0, 2
            ),
            "soldering_iron_tip_temp_c": (
                "210-235 C (PLA/PETG) / 260-280 C (ABS/PC)"
            ),
        },
    }

  if "standoff" in low or "spacer" in low:
    if unsupported_metric_key is not None:
      return _unsupported_metric_spec()
    af_mm = {
        "M2.5": 4.5,
    }.get(metric_key, float(m_info["nut_af_mm"]))
    standoff_pn = part_number or f"STANDOFF-{metric_key}x{int(length_mm)}"
    return {
        "kind": "hex_standoff",
        "catalog": std_cat,
        "part_number": standoff_pn,
        "mpn": f"HEX-STANDOFF-{metric_key}x{int(length_mm)}",
        "title": (
            f"{standoff_pn} — {metric_key}x{m_info['pitch_mm']} Female-Female"
            f" Hex Standoff ({length_mm:.1f} mm Length, {af_mm:.1f} mm Hex)"
        ),
        "manufacturer": "ISO / DIN Standard Hardware",
        "category": "standoff",
        "metric_key": metric_key,
        "length_mm": max(4.0, length_mm),
        "across_flats_mm": af_mm,
        "bore_diam_mm": m_info["tap_drill_mm"],
        "material": "18-8 Stainless Steel / 360 Brass",
        "youngs_modulus_mpa": 193000.0,
        "density_kg_m3": 7930.0,
        "specs": {
            "standard_designation": standoff_pn,
            "thread_size": m_info["size"],
            "body_length_mm": max(4.0, length_mm),
            "hex_width_across_flats_mm": af_mm,
            "material": "18-8 Stainless Steel",
        },
        "mating_specs": {
            "mating_screw_size": m_info["size"],
            "chassis_clearance_hole_mm": m_info["close_clearance_mm"],
            "recommended_screw_engagement_mm": round(
                min(length_mm * 0.45, m_info["major_diam_mm"] * 1.5), 2
            ),
            "seating_torque_nm": m_info["seating_torque_nm"],
        },
    }

  is_non_standard_bearing = any(
      kw in low
      for kw in (
          "crossed roller",
          "cross roller",
          "cross-roller",
          "crossed-roller",
          "wave generator",
          "thin section",
          "thin-section",
          "rb3010",
          "rb4010",
          "rb5013",
          "ra5008",
      )
  )
  if any(
      kw in low
      for kw in (
          "retaining ring",
          "snap ring",
          "circlip",
          "din471",
          "din472",
      )
  ):
    is_internal = (
        "internal" in low
        or "bore" in low
        or "housing" in low
        or "din472" in low
    )
    ring_diam_match = re.search(r"\b(\d{1,3})\s*mm\b", low) or re.search(
        r"\b(\d{1,3})\b",
        re.sub(r"\b(?:din|iso)\s*47[12]\b", "", low),
    )
    ring_size = str(
        params_override.get("size")
        or (ring_diam_match.group(1) if ring_diam_match else "22")
    )
    ring_cls = "InternalSnapRing" if is_internal else "ExternalSnapRing"
    return {
        "kind": "retaining_ring",
        "ring_class": ring_cls,
        "catalog": std_cat,
        "part_number": (
            part_number
            or f"{'DIN472' if is_internal else 'DIN471'}-{ring_size}"
        ),
        "mpn": f"{'DIN472' if is_internal else 'DIN471'}-{ring_size}",
        "title": (
            f"DIN {'472 Internal' if is_internal else '471 External'} Snap Ring"
            f" (Nominal Size {ring_size} mm)"
        ),
        "manufacturer": "DIN 471/472 (`bd_warehouse.retaining_ring`)",
        "category": "retaining_ring",
        "bd_size": ring_size,
        "material": "Spring Steel SAE 1070-1090",
        "youngs_modulus_mpa": 205000.0,
        "density_kg_m3": 7850.0,
        "specs": {
            "standard": "DIN 472 (bore)" if is_internal else "DIN 471 (shaft)",
            "nominal_size_mm": ring_size,
            "bd_warehouse_class": ring_cls,
        },
        "mating_specs": {
            "groove_helper": "bd_warehouse.retaining_ring.RetainingRingGroove",
        },
    }

  iso_brg_m = None if is_non_standard_bearing else _ISO15_BEARING_RE.search(raw)
  iso_brg_code = (
      iso_brg_m.group(1)
      if (iso_brg_m and iso_brg_m.group(1) in _ISO15_BEARING_TABLE)
      else ""
  )
  iso_brg_suffix = (
      (iso_brg_m.group(2) or "").upper() if iso_brg_code and iso_brg_m else ""
  )
  if not is_non_standard_bearing and (
      "bearing" in low
      or bool(iso_brg_code)
      or any(
          kw in low
          for kw in (
              "angular contact",
              "cylindrical roller",
              "tapered roller",
              "deep groove",
          )
      )
  ):
    seal_override = str(params_override.get("seal_type") or "").strip().upper()
    if seal_override:
      seal_type = seal_override
    elif iso_brg_suffix in ("2RS", "2RS1", "2RSH", "RS", "RS1"):
      seal_type = "2RS"
    elif iso_brg_suffix in ("ZZ", "2Z", "Z"):
      seal_type = "ZZ"
    elif "2rs" in low or "sealed" in low or "capped" in low:
      seal_type = "2RS"
    elif "zz" in low or "2z" in low or "shielded" in low:
      seal_type = "ZZ"
    else:
      seal_type = "open"

    if "angular" in low or iso_brg_code.startswith("72"):
      brg_cls = "SingleRowAngularContactBallBearing"
      default_sz, default_desig = "M10-30-9", "7200 BECBP"
    elif "cylindrical" in low or "nj " in low or "nj2" in low:
      brg_cls = "SingleRowCylindricalRollerBearing"
      default_sz, default_desig = "M15-35-11", "NJ 202 ECP"
    elif (
        "tapered" in low
        or iso_brg_code.startswith("302")
        or iso_brg_code.startswith("303")
        or "3030" in low
        or "3020" in low
    ):
      brg_cls = "SingleRowTaperedRollerBearing"
      default_sz, default_desig = "M15-42-14.25", "30302 J2"
    elif seal_type in ("2RS", "ZZ") or "608" in low:
      brg_cls = "SingleRowCappedDeepGrooveBallBearing"
      default_sz, default_desig = "M8-22-7", "608-2RS"
      if seal_type == "open":
        seal_type = "2RS"
    else:
      brg_cls = "SingleRowDeepGrooveBallBearing"
      default_sz, default_desig = "M8-22-7", "608"

    size_dim_m = re.search(
        r"\bm?(\d+(?:\.\d+)?)\s*[-x]\s*(\d+(?:\.\d+)?)\s*[-x]\s*(\d+(?:\.\d+)?)",
        low,
    )
    if params_override.get("size"):
      brg_code = str(params_override["size"])
    elif (
        params_override.get("bore_mm") is not None
        and params_override.get("od_mm") is not None
    ):
      ov_d = float(params_override["bore_mm"])
      ov_od = float(params_override["od_mm"])
      ov_b = float(
          params_override.get("width_mm")
          or max(4.0, round(0.5 * (ov_od - ov_d), 2))
      )
      brg_code = f"M{ov_d:g}-{ov_od:g}-{ov_b:g}"
      default_desig = brg_code
    elif size_dim_m:
      d_s, dd_s, b_s = size_dim_m.groups()
      brg_code = f"M{d_s}-{dd_s}-{b_s}"
    elif iso_brg_code:
      d_val, od_val, b_val = _ISO15_BEARING_TABLE[iso_brg_code]
      brg_code = f"M{d_val:g}-{od_val:g}-{b_val:g}"
      if iso_brg_suffix:
        default_desig = f"{iso_brg_code}-{iso_brg_suffix}"
      elif seal_type in ("2RS", "ZZ") and not iso_brg_code.startswith(
          ("72", "302", "303")
      ):
        default_desig = f"{iso_brg_code}-{seal_type}"
      else:
        default_desig = iso_brg_code
    elif "5mm" in low or re.search(r"\bm5\b", low):
      brg_code, default_desig = "M5-16-5", "625-2RS"
    elif "3mm" in low or re.search(r"\bm3\b", low):
      brg_code, default_desig = "M3-10-4", "623-2RS"
    elif "4mm" in low or re.search(r"\bm4\b", low):
      brg_code, default_desig = "M4-13-5", "624-2RS"
    elif "6mm" in low or re.search(r"\bm6\b", low):
      brg_code, default_desig = "M6-19-6", "626-2RS"
    else:
      brg_code = default_sz

    parts_num = [float(x) for x in brg_code.lstrip("Mm").split("-") if x]
    id_mm = parts_num[0] if len(parts_num) >= 1 else 8.0
    od_mm = parts_num[1] if len(parts_num) >= 2 else 22.0
    b_mm = parts_num[2] if len(parts_num) >= 3 else 7.0
    return {
        "kind": "ball_bearing",
        "bearing_class": brg_cls,
        "seal_type": seal_type,
        "catalog": std_cat,
        "part_number": (
            part_number or (default_desig if iso_brg_code else brg_code)
        ),
        "mpn": f"ISO15-{default_desig}",
        "title": (
            f"ISO 15 Rolling Bearing {brg_cls} ({brg_code} / {default_desig})"
        ),
        "manufacturer": "ISO 15 / DIN 625 (`bd_warehouse.bearing`)",
        "category": "bearing",
        "bd_size": brg_code,
        "id_mm": id_mm,
        "od_mm": od_mm,
        "width_mm": b_mm,
        "material": "52100 Chrome Bearing Steel",
        "youngs_modulus_mpa": 210000.0,
        "density_kg_m3": 7810.0,
        "specs": {
            "standard_designation": (
                part_number or (default_desig if iso_brg_code else brg_code)
            ),
            "bearing_trade_number": default_desig,
            "bd_warehouse_class": brg_cls,
            "seal_type": seal_type,
            "bore_diameter_d_mm": id_mm,
            "outer_diameter_D_mm": od_mm,
            "width_B_mm": b_mm,
        },
        "mating_specs": {
            "press_fit_helper": (
                "bd_warehouse.bearing.PressFitHole(bearing=...)"
            ),
            "shaft_diameter_k5_mm": f"{id_mm:.3f} (+0.007 / +0.001 mm)",
            "housing_bore_H7_mm": f"{od_mm:.3f} (+0.021 / -0.000 mm)",
            "shaft_shoulder_min_od_mm": round(id_mm + 2.0, 2),
            "housing_shoulder_max_id_mm": round(od_mm - 2.0, 2),
        },
    }

  is_strain_wave_query = any(
      kw in low
      for kw in (
          "strain wave",
          "strain-wave",
          "harmonic",
          "flexspline",
          "wave generator",
      )
  )
  if not is_strain_wave_query and (
      "gear" in low or "sdpsi" in cat_norm or "khk" in cat_norm
  ):
    mod_match = re.search(r"(?:module|mod|\bm)\s*=?\s*(\d+(?:\.\d+)?)", low)
    teeth_match = re.search(r"(\d+)\s*(?:t|teeth|tooth)\b", low)
    mod_val = float(
        params_override.get("module")
        or (mod_match.group(1) if mod_match else 1.0)
    )
    teeth_val = int(
        params_override.get("teeth")
        or params_override.get("tooth_count")
        or (teeth_match.group(1) if teeth_match else 20)
    )
    thick_val = float(
        params_override.get("thickness_mm")
        or params_override.get("width_mm")
        or 6.0
    )
    gear_sub = (
        "helical"
        if "helical" in low
        else ("bevel" if "bevel" in low or "miter" in low else "spur")
    )
    pitch_d = round(mod_val * teeth_val, 3)
    outer_d = round(mod_val * (teeth_val + 2), 3)
    return {
        "kind": "gear",
        "gear_subtype": gear_sub,
        "catalog": "sdpsi_khk" if cat_norm == "auto" else cat_norm,
        "part_number": part_number or f"ISO53-M{mod_val:g}-Z{teeth_val}",
        "mpn": f"SS{mod_val:g}-{teeth_val}",
        "title": (
            f"ISO 53 Precision {gear_sub.capitalize()} Gear (Module"
            f" {mod_val:g}, {teeth_val} Teeth, PD={pitch_d} mm)"
        ),
        "manufacturer": "ISO 53 / KHK / SDP-SI Standard Profile",
        "category": "gear",
        "module": mod_val,
        "tooth_count": teeth_val,
        "thickness_mm": thick_val,
        "pressure_angle_deg": 20.0,
        "material": "S45C Carbon Steel",
        "youngs_modulus_mpa": 205000.0,
        "density_kg_m3": 7850.0,
        "specs": {
            "standard_designation": (
                part_number or f"ISO53-M{mod_val:g}-Z{teeth_val}"
            ),
            "module_m": mod_val,
            "number_of_teeth_z": teeth_val,
            "pressure_angle_deg": 20.0,
            "pitch_diameter_mm": pitch_d,
            "outside_diameter_mm": outer_d,
            "face_width_mm": thick_val,
        },
        "mating_specs": {
            "standard_center_distance_with_identical_gear_mm": pitch_d,
            "recommended_backlash_mm": round(0.04 * mod_val, 3),
            "mating_module_requirement": mod_val,
        },
    }

  if (
      "nema" in low
      or "stepper" in low
      or "42bygh" in low
      or "17hs" in low
      or "57bygh" in low
  ):
    m_type = "Nema23" if "23" in low else "Nema17"
    m_len = float(
        params_override.get("length_mm")
        or (40.0 if m_type == "Nema17" else 56.0)
    )
    return {
        "kind": "stepper_motor",
        "catalog": "8020_openbuilds" if cat_norm == "auto" else cat_norm,
        "part_number": part_number or f"NEMA-{m_type.upper()}-{int(m_len)}",
        "mpn": (
            f"17HS4401-{int(m_len)}" if m_type == "Nema17" else "23HS22-2804S"
        ),
        "title": (
            f"NEMA ICS 16 {m_type} Bipolar Stepper Motor ({m_len:.0f} mm Body,"
            " 1.8 deg Step Angle)"
        ),
        "manufacturer": "NEMA Standard / OpenBuilds",
        "category": "motor",
        "motor_type": m_type,
        "motor_length": m_len,
        "material": "Silicon Steel Stator / Aluminum Endbell Assembly",
        "youngs_modulus_mpa": 68900.0,
        "density_kg_m3": 4800.0,
        "specs": {
            "frame_size": (
                "42.3 x 42.3 mm (NEMA 17)"
                if m_type == "Nema17"
                else "56.4 x 56.4 mm (NEMA 23)"
            ),
            "body_length_mm": m_len,
            "shaft_diameter_mm": 5.0 if m_type == "Nema17" else 6.35,
            "holding_torque_nm": 0.42 if m_type == "Nema17" else 1.26,
            "rated_current_a": 1.7 if m_type == "Nema17" else 2.8,
        },
        "mating_specs": {
            "bolt_hole_spacing_mm": (
                "31.0 x 31.0 mm (4x M3)"
                if m_type == "Nema17"
                else "47.14 x 47.14 mm (4x M5)"
            ),
            "pilot_boss_diameter_mm": 22.0 if m_type == "Nema17" else 38.1,
            "pilot_boss_clearance_hole_mm": (
                22.5 if m_type == "Nema17" else 38.5
            ),
        },
    }

  ext_compact_m = re.search(
      r"\b(1515|2020|2040|2060|2080|3030|3060|4040|4080|8080)\b", low
  )
  ext_wxh_m = _EXTRUSION_PROFILE_WXH_RE.search(raw)
  if (
      "extrusion" in low
      or "v-slot" in low
      or "vslot" in low
      or "t-slot" in low
      or "tslot" in low
      or "aluminum profile" in low
      or "aluminium profile" in low
      or bool(ext_compact_m)
  ):
    if params_override.get("rail_size"):
      r_size = (
          str(params_override["rail_size"]).strip().lower().replace("×", "x")
      )
    elif ext_wxh_m:
      w_tok, h_tok = int(ext_wxh_m.group(1)), int(ext_wxh_m.group(2))
      r_size = f"{min(w_tok, h_tok)}x{max(w_tok, h_tok)}"
    elif ext_compact_m:
      r_size = _EXTRUSION_COMPACT_MAP[ext_compact_m.group(1)]
    else:
      r_size = "20x20"

    ext_len_text = _EXTRUSION_PROFILE_WXH_RE.sub(" ", raw)
    ext_len_text = re.sub(
        r"\b(?:1515|2020|2040|2060|2080|3030|3060|4040|4080|8080)\b",
        " ",
        ext_len_text,
    )
    ext_len_m = re.search(
        r"(?:\bL\s*=?\s*|\blength\s*=?\s*|(?:\bx|(?<=\d)x)\s*)(\d+(?:\.\d+)?)\s*(?:mm)?\b",
        ext_len_text,
        re.IGNORECASE,
    ) or re.search(r"\b(\d+(?:\.\d+)?)\s*mm\b", ext_len_text, re.IGNORECASE)
    if params_override.get("length_mm") is not None:
      ext_len = max(20.0, float(params_override["length_mm"]))
    elif params_override.get("length") is not None:
      ext_len = max(20.0, float(params_override["length"]))
    elif ext_len_m:
      ext_len = max(20.0, float(ext_len_m.group(1)))
    else:
      ext_len = 120.0

    prof_dims = [int(v) for v in r_size.split("x") if v.isdigit()]
    series_mm = prof_dims[0] if prof_dims else 20
    if series_mm <= 15:
      slot_w_mm, bore_d_mm, end_tap, tnut_lbl = (
          3.4,
          3.3,
          "M4-0.7",
          "15-Series M3 T-Nut",
      )
    elif series_mm <= 20:
      slot_w_mm, bore_d_mm, end_tap, tnut_lbl = (
          6.0,
          4.2,
          "M5-0.8",
          "20-Series M3 / M4 / M5 Drop-In T-Nut",
      )
    elif series_mm <= 30:
      slot_w_mm, bore_d_mm, end_tap, tnut_lbl = (
          8.0,
          6.8,
          "M8-1.25",
          "30-Series M5 / M6 / M8 Drop-In T-Nut",
      )
    else:
      slot_w_mm, bore_d_mm, end_tap, tnut_lbl = (
          8.0,
          6.8,
          "M8-1.25",
          "40-Series M6 / M8 Drop-In T-Nut",
      )
    return {
        "kind": "extrusion",
        "catalog": "8020_openbuilds" if cat_norm == "auto" else cat_norm,
        "part_number": part_number or f"TSLOT-{r_size}-{int(ext_len)}",
        "mpn": f"VSLOT-{r_size}-{int(ext_len)}MM",
        "title": (
            f"Metric {r_size} mm T-Slot / V-Slot Aluminum Extrusion"
            f" ({ext_len:.0f} mm)"
        ),
        "manufacturer": "80/20 Inc. / OpenBuilds / MISUMI Standard Profile",
        "category": "extrusion",
        "rail_size": r_size,
        "length_mm": ext_len,
        "material": "6063-T5 Clear Anodized Aluminum",
        "youngs_modulus_mpa": 68900.0,
        "density_kg_m3": 2700.0,
        "specs": {
            "profile_cross_section_mm": r_size,
            "length_mm": ext_len,
            "slot_width_mm": slot_w_mm,
            "center_bore_diameter_mm": bore_d_mm,
            "material": "6063-T5 Aluminum",
        },
        "mating_specs": {
            "end_tap_thread": end_tap,
            "compatible_t_nut": tnut_lbl,
            "through_hole_clearance_mm": round(bore_d_mm + 1.3, 1),
        },
    }

  if (
      "thorlabs" in low
      or "optical post" in low
      or re.search(r"\btr[1234]\b", low)
  ):
    post_h = (
        76.2
        if "tr3" in low or "75" in low
        else (50.8 if "tr2" in low or "50" in low else 50.8)
    )
    pn = "TR3" if post_h > 60 else "TR2"
    return {
        "kind": "thorlabs_post",
        "catalog": "thorlabs" if cat_norm == "auto" else cat_norm,
        "part_number": part_number or pn,
        "mpn": f"THORLABS-{pn}",
        "title": (
            f'Thorlabs {pn} Ø1/2" (12.7 mm) x {post_h:.1f} mm Stainless Steel'
            ' Optical Post (#8-32 Stud / 1/4"-20 Tap)'
        ),
        "manufacturer": "Thorlabs",
        "category": "optomechanics",
        "post_diameter_mm": 12.7,
        "post_length_mm": post_h,
        "material": "303 Stainless Steel",
        "youngs_modulus_mpa": 193000.0,
        "density_kg_m3": 8000.0,
        "specs": {
            "standard_designation": part_number or pn,
            "outer_diameter_mm": 12.7,
            "post_length_mm": post_h,
            "top_thread": "#8-32 (M4-0.7 metric version TR-M)",
            "bottom_tap": '1/4"-20 (M6-1.0 metric version TR-M)',
            "cross_hole_diameter_mm": 4.8,
        },
        "mating_specs": {
            "post_holder_bore_mm": 12.75,
            "breadboard_grid_bolt": (
                '1/4"-20 on 1.0 in centers (or M6 on 25 mm centers)'
            ),
            "top_mount_clearance_hole_mm": 4.5,
        },
    }

  if "o-ring" in low or "oring" in low or "as568" in low or "iso3601" in low:
    dash_match = re.search(r"(?:dash[- ]?|size\s*|as568[- ]?)(\d{3})\b", low)
    dash_code = dash_match.group(1) if dash_match else "012"
    return {
        "kind": "o_ring",
        "catalog": std_cat,
        "part_number": part_number or f"AS568-{dash_code}",
        "mpn": f"AS568-{dash_code}",
        "title": f"AS568-{dash_code} (ISO 3601) Buna-N O-Ring",
        "manufacturer": "ISO 3601 / AS568 Standard",
        "category": "o_ring",
        "bd_size": (
            dash_code
            if dash_code in ("006", "008", "010", "012", "014", "016")
            else "012"
        ),
        "material": "Buna-N (NBR) 70A Durometer",
        "youngs_modulus_mpa": 10.0,
        "density_kg_m3": 1250.0,
        "specs": {
            "standard_designation": part_number or f"AS568-{dash_code}",
            "dash_number": dash_code,
            "durometer_shore_a": "70A",
            "temperature_range_c": "-35 C to +120 C",
        },
        "mating_specs": {
            "static_face_seal_compression_pct": "15% to 25%",
            "gland_fill_factor_pct": "75% max",
        },
    }

  if "nut" in low and "heat" not in low:
    if unsupported_metric_key is not None:
      return _unsupported_metric_spec()
    nut_pn = part_number or f"ISO4032-{metric_key}"
    return {
        "kind": "hex_nut",
        "catalog": std_cat,
        "part_number": nut_pn,
        "mpn": f"ISO4032-{metric_key}-A2",
        "title": (
            f"{nut_pn} — {metric_key}x{m_info['pitch_mm']} 18-8 Stainless Steel"
            " Hex Nut (ISO 4032)"
        ),
        "manufacturer": "ISO 4032 / DIN 934 Standard",
        "category": "fastener",
        "metric_key": metric_key,
        "bd_size": m_info["size"],
        "major_diam_mm": m_info["major_diam_mm"],
        "nut_af_mm": m_info["nut_af_mm"],
        "nut_h_mm": m_info["nut_h_mm"],
        "material": "18-8 Stainless Steel (A2-70)",
        "youngs_modulus_mpa": 193000.0,
        "density_kg_m3": 7930.0,
        "specs": {
            "standard_designation": nut_pn,
            "thread_size": m_info["size"],
            "across_flats_mm": m_info["nut_af_mm"],
            "nut_height_mm": m_info["nut_h_mm"],
            "standard": "ISO 4032 / DIN 934",
            "material": "18-8 Stainless Steel",
        },
        "mating_specs": {
            "mating_bolt_thread": m_info["size"],
            "seating_torque_nm": m_info["seating_torque_nm"],
            "proof_load_n": m_info["proof_load_n"],
        },
    }

  if "washer" in low:
    if unsupported_metric_key is not None:
      return _unsupported_metric_spec()
    washer_pn = part_number or f"ISO7089-{metric_key}"
    return {
        "kind": "washer",
        "catalog": std_cat,
        "part_number": washer_pn,
        "mpn": f"ISO7089-{metric_key}-A2",
        "title": (
            f"{washer_pn} — {metric_key} 18-8 Stainless Steel Flat Washer"
            " (ISO 7089)"
        ),
        "manufacturer": "ISO 7089 / DIN 125 Standard",
        "category": "fastener",
        "metric_key": metric_key,
        "bd_size": metric_key,
        "inner_diam_mm": m_info["close_clearance_mm"],
        "washer_od_mm": m_info["washer_od_mm"],
        "washer_t_mm": m_info["washer_t_mm"],
        "material": "18-8 Stainless Steel",
        "youngs_modulus_mpa": 193000.0,
        "density_kg_m3": 7930.0,
        "specs": {
            "standard_designation": washer_pn,
            "screw_size": metric_key,
            "inner_diameter_mm": m_info["close_clearance_mm"],
            "outer_diameter_mm": m_info["washer_od_mm"],
            "thickness_mm": m_info["washer_t_mm"],
            "standard": "ISO 7089 / DIN 125",
        },
        "mating_specs": {
            "mating_screw_size": m_info["size"],
            "counterbore_clearance_diameter_mm": round(
                m_info["counterbore_diam_mm"] + 1.0, 2
            ),
        },
    }

  # 4. Standard ISO screws ONLY when fastener signals match
  fastener_signals = (
      "screw",
      "bolt",
      "shcs",
      "bhcs",
      "fhcs",
      "cap head",
      "button head",
      "countersunk",
      "flat head",
      "hex head",
      "fastener",
      "iso4762",
      "iso7380",
      "iso10642",
      "iso4017",
      "iso4014",
      "din912",
      "din933",
      "din931",
      "din7991",
      "cbe",
  )
  is_fastener_query = any(k in low for k in fastener_signals) or bool(
      re.search(
          r"(?<![a-z0-9.])m\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?\s*x\s*\d+",
          low,
      )
  )
  if is_fastener_query:
    if unsupported_metric_key is not None:
      return _unsupported_metric_spec()
    head_override = (
        str(
            params_override.get("head_type")
            or params_override.get("fastener_type")
            or ""
        )
        .strip()
        .lower()
    )
    head_style = "shcs"
    if (
        head_override in ("bhcs", "button", "iso7380")
        or "button" in low
        or "bhcs" in low
        or "iso7380" in low
    ):
      head_style = "bhcs"
    elif (
        head_override in ("fhcs", "countersunk", "flat", "iso10642")
        or "countersunk" in low
        or "flat head" in low
        or "fhcs" in low
        or "iso10642" in low
    ):
      head_style = "fhcs"
    elif (
        head_override in ("hex", "hex_head", "iso4017", "iso4014")
        or "hex bolt" in low
        or "hex head" in low
        or "hex cap" in low
        or "iso4017" in low
        or "iso4014" in low
        or "din933" in low
        or "din931" in low
    ):
      head_style = "hex"

    std_map = {
        "shcs": ("ISO 4762 / DIN 912", "Socket Head Cap Screw"),
        "bhcs": ("ISO 7380", "Button Head Hex Drive Screw"),
        "fhcs": ("ISO 10642 / DIN 7991", "Flat Head Countersunk Screw"),
        "hex": ("ISO 4017 / DIN 933", "Hex Head Bolt"),
    }
    std_name, style_label = std_map[head_style]
    iso_tag = std_name.split("/")[0].strip().replace(" ", "")
    chosen_pn = part_number or (
        f"CBE{metric_key[1:]}-{int(length_mm)}"
        if cat_norm == "misumi"
        else f"{iso_tag}-{metric_key}x{int(length_mm)}"
    )
    screw_spec: dict[str, Any] = {
        "kind": "screw",
        "head_style": head_style,
        "catalog": "misumi" if cat_norm == "misumi" else std_cat,
        "part_number": chosen_pn,
        "mpn": f"{iso_tag}-{metric_key}x{int(length_mm)}-A2",
        "title": (
            f"{chosen_pn} — {metric_key}x{m_info['pitch_mm']} x"
            f" {length_mm:.0f} mm 18-8 Stainless Steel {style_label}"
            f" ({std_name})"
        ),
        "manufacturer": (
            "MISUMI" if cat_norm == "misumi" else f"{std_name} Standard"
        ),
        "category": "fastener",
        "metric_key": metric_key,
        "bd_size": m_info["size"],
        "length_mm": max(4.0, length_mm),
        "major_diam_mm": m_info["major_diam_mm"],
        "head_dia_mm": m_info["head_dia_mm"],
        "head_h_mm": m_info["head_h_mm"],
        "hex_key_mm": m_info["hex_key_mm"],
        "hex_head_af_mm": m_info["hex_head_af_mm"],
        "hex_head_h_mm": m_info["hex_head_h_mm"],
        "material": "18-8 Stainless Steel (ISO A2-70)",
        "youngs_modulus_mpa": 193000.0,
        "density_kg_m3": 7930.0,
        "specs": {
            "standard_designation": chosen_pn,
            "thread_designation": m_info["size"],
            "nominal_length_mm": max(4.0, length_mm),
            "major_diameter_mm": m_info["major_diam_mm"],
            "thread_pitch_mm": m_info["pitch_mm"],
            "head_diameter_mm": (
                m_info["hex_head_af_mm"]
                if head_style == "hex"
                else m_info["head_dia_mm"]
            ),
            "head_height_mm": (
                m_info["hex_head_h_mm"]
                if head_style == "hex"
                else m_info["head_h_mm"]
            ),
            "hex_key_mm": m_info["hex_key_mm"],
            "standard": std_name,
            "material": "18-8 Stainless Steel (A2-70)",
            "tensile_strength_mpa": 700.0,
            "yield_strength_mpa": 450.0,
            "rohs_compliant": True,
        },
        "mating_specs": {
            "close_fit_clearance_hole_mm": m_info["close_clearance_mm"],
            "normal_fit_clearance_hole_mm": m_info["normal_clearance_mm"],
            "tap_drill_hole_mm": m_info["tap_drill_mm"],
            "counterbore_diameter_mm": m_info["counterbore_diam_mm"],
            "counterbore_depth_mm": m_info["counterbore_depth_mm"],
            "countersink_diameter_mm": m_info["countersink_diam_mm"],
            "countersink_angle_deg": 90.0,
            "recommended_seating_torque_nm": m_info["seating_torque_nm"],
            "axial_proof_load_n": m_info["proof_load_n"],
        },
    }
    if "threaded" in params_override:
      screw_spec["threaded"] = bool(params_override["threaded"])
    if "simple" in params_override:
      screw_spec["simple"] = bool(params_override["simple"])
    return screw_spec

  # 5. Pillar 1b (local installed libraries) + open-source Git CAD repos in
  # "auto".
  searched_scopes: list[str] = ["maker_cots", "iso_standards"]
  if cat_norm == "auto" and raw:
    searched_scopes.append("local_libraries")
    local_hits = _search_local_cad_libraries(
        query=query, part_number=part_number, max_results=4
    )
    if local_hits:
      top = dict(local_hits[0])
      top["remote_candidates"] = local_hits
      return top

    all_remote: list[dict[str, Any]] = []
    for repo_id in ("adafruit", "freecad_library", "sparkfun", "kicad_3d"):
      if _remaining_remote_timeout(1.0, remote_deadline_monotonic) is None:
        break
      searched_scopes.append(repo_id)
      hits = _search_remote_cad_repo(
          repo_id,
          query=query,
          part_number=part_number,
          max_results=4,
          deadline_monotonic=remote_deadline_monotonic,
      )
      all_remote.extend(hits)
    if all_remote:
      all_remote.sort(
          key=lambda c: (
              -float(c.get("match_score") or 0.0),
              str(c.get("title") or ""),
          )
      )
      top = dict(all_remote[0])
      top["remote_candidates"] = all_remote[:8]
      return top

    # Pillar 2: Check user-configured official distributor APIs (DigiKey,
    # Mouser, Nexar) ONLY when the user has configured official credentials via
    # gemcad_service_connectors or env vars — zero undocumented scraping
    # endpoints!
    official_hit = _query_official_distributor_apis(
        query=query,
        part_number=part_number,
        catalog="auto",
        deadline_monotonic=remote_deadline_monotonic,
        cancel_event=cancel_event,
    )
    if official_hit.get("queried_providers"):
      searched_scopes.extend(official_hit["queried_providers"])
    if official_hit.get("found"):
      matched_mpn = str(official_hit.get("mpn") or part_number or query).strip()
      matched_mfg = str(
          official_hit.get("manufacturer") or "Official Distributor"
      ).strip()
      matched_pkg = str(official_hit.get("package") or "").strip()
      jedec_spec = _infer_ecad_jedec_package_spec(
          f"{raw} {matched_pkg}".strip(),
          pkg_hint=matched_pkg,
          params_override=params_override,
      )
      return {
          "kind": "ecad_component",
          "catalog": str(official_hit.get("provider") or "digikey"),
          "search_keyword": matched_mpn,
          "part_number": str(official_hit.get("part_number") or matched_mpn),
          "mpn": matched_mpn,
          "title": (
              f"{matched_mfg} {matched_mpn} ({jedec_spec['package_code']})"
          ),
          "manufacturer": matched_mfg,
          "category": "electronic_component",
          "jedec_package": jedec_spec,
          "distributor_url": str(official_hit.get("distributor_url") or ""),
          "official_api_result": official_hit,
          "specs": {
              "part_number": str(
                  official_hit.get("part_number") or matched_mpn
              ),
              "mpn": matched_mpn,
              "package": jedec_spec["package_code"],
              "package_family": jedec_spec["package_family"],
              "pin_count": jedec_spec["pin_count"],
              "pad_pitch_mm": jedec_spec["pad_pitch_mm"],
              "body_size_lxwxh_mm": jedec_spec["body_size_lxwxh_mm"],
              **dict(official_hit.get("detail_specs") or {}),
          },
          "mating_specs": {
              "package_family": jedec_spec["package_family"],
              "package_code": jedec_spec["package_code"],
              "pin_count": jedec_spec["pin_count"],
              "pad_pitch_mm": jedec_spec["pad_pitch_mm"],
              "body_size_lxwxh_mm": jedec_spec["body_size_lxwxh_mm"],
              "courtyard_size_mm": jedec_spec["courtyard_size_mm"],
          },
      }

  return {
      "kind": "not_found",
      "catalog": cat_norm,
      "part_number": part_number or query.strip(),
      "searched_scopes": searched_scopes,
  }


def _normalize_mpn_token(value: str) -> str:
  """Returns uppercase alphanumeric-only MPN key for exact match verification."""
  return re.sub(r"[^A-Za-z0-9]+", "", str(value or "")).upper()


def _is_mpn_like_token(token: str) -> bool:
  """Returns True if `token` looks like a concrete manufacturer part number."""
  t = str(token or "").strip()
  if not t or re.search(r"\s", t):
    return False
  if re.fullmatch(
      r"m\d+(?:\.\d+)?(?:[-x]\d+(?:\.\d+)?)?(?:mm)?", t, re.IGNORECASE
  ):
    return False
  if re.fullmatch(r"\d+(?:\.\d+)?x\d+(?:\.\d+)?(?:mm)?", t, re.IGNORECASE):
    return False
  norm = _normalize_mpn_token(t)
  return (
      len(norm) >= 4
      and bool(re.search(r"[A-Z]", norm))
      and bool(re.search(r"\d", norm))
  )


def _load_optional_service_connectors() -> Any:
  """Lazily imports optional `gemcad_service_connectors` if installed."""
  for mod_name in (
      (
          "google3.learning.gemini.infotasks.physical_engineering.gemcad."
          "gemcad_service_connectors"
      ),
      "gemcad_service_connectors",
  ):
    try:
      return importlib.import_module(mod_name)
    except ImportError:
      continue
  return None


def _build_official_distributor_search_urls(
    query: str,
    part_number: str = "",
    catalog: str = "auto",
) -> dict[str, str]:
  """Pillar 3: Builds official browser-open search URLs (zero scraping)."""
  term = (part_number or query or "").strip()
  if not term:
    return {}
  q_enc = urllib.parse.quote_plus(term)
  urls: dict[str, str] = {
      "digikey": f"https://www.digikey.com/en/products/result?keywords={q_enc}",
      "mouser": f"https://www.mouser.com/c/?q={q_enc}",
      "octopart": f"https://octopart.com/search?q={q_enc}",
      "mcmaster": f"https://www.mcmaster.com/products/?searchTerm={q_enc}",
      "misumi": f"https://us.misumi-ec.com/vona2/result/?Keyword={q_enc}",
      "thorlabs": f"https://www.thorlabs.com/search.cfm?search={q_enc}",
      "lcsc": f"https://www.lcsc.com/search?q={q_enc}",
  }
  cat_low = (catalog or "auto").strip().lower()
  if cat_low in urls:
    primary = urls[cat_low]
    return {cat_low: primary, **{k: v for k, v in urls.items() if k != cat_low}}
  return urls


def _cots_batch_is_aborted(
    batch_cancel_ev: threading.Event | None,
    batch_deadline_monotonic: float | None,
) -> bool:
  """Returns True when a COTS batch worker is cancelled or past its deadline."""
  if batch_cancel_ev is not None and batch_cancel_ev.is_set():
    return True
  if (
      batch_deadline_monotonic is not None
      and (batch_deadline_monotonic - time.monotonic()) <= 0.05
  ):
    return True
  return False


def _cots_clamp_timeout(
    default_s: float,
    batch_cancel_ev: threading.Event | None,
    batch_deadline_monotonic: float | None,
) -> float | None:
  """Clamps a network timeout to the batch deadline, or None when aborted."""
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return None
  if batch_deadline_monotonic is None:
    return default_s
  rem = batch_deadline_monotonic - time.monotonic()
  if rem <= 0.05:
    return None
  return min(default_s, rem)


def _query_official_distributor_apis(
    query: str,
    part_number: str = "",
    catalog: str = "auto",
    *,
    deadline_monotonic: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
  """Pillar 2: Queries ONLY user-configured official distributor APIs.

  Checks optional `gemcad_service_connectors` first, then official user
  environment credentials for DigiKey API v4, Mouser Search API v1, and
  Nexar/Octopart GraphQL API. Performs ZERO undocumented scraping calls.

  Args:
    query: Free-text component search query.
    part_number: Optional explicit manufacturer or distributor part number.
    catalog: Target catalog filter (e.g., `"auto"`, `"digikey"`, `"mouser"`,
      `"nexar"`).
    deadline_monotonic: Optional monotonic deadline to clamp HTTP timeouts.
    cancel_event: Optional cancellation event checked before each API request.

  Returns:
    Dictionary containing `"found"` status, `"queried_providers"`, and matching
    part metadata/candidates when available.
  """
  term = (part_number or query or "").strip()
  if not term or _cots_batch_is_aborted(cancel_event, deadline_monotonic):
    return {"found": False, "queried_providers": [], "candidates": []}

  cat_low = (catalog or "auto").strip().lower()
  queried: list[str] = []

  # 1. Delegate to `gemcad_service_connectors` if available and configured.
  connectors = _load_optional_service_connectors()
  if (
      connectors is not None
      and hasattr(connectors, "search_cots_part")
      and not _cots_batch_is_aborted(cancel_event, deadline_monotonic)
  ):
    try:
      conn_res = connectors.search_cots_part(query=term, catalog=cat_low)
      if isinstance(conn_res, Mapping) and conn_res.get("found"):
        return dict(conn_res)
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  # 2. Official DigiKey Product Information API v4 (user OAuth2 credentials).
  dk_id = os.environ.get("DIGIKEY_CLIENT_ID", "").strip()
  dk_secret = os.environ.get("DIGIKEY_CLIENT_SECRET", "").strip()
  if dk_id and dk_secret and cat_low in ("auto", "digikey", "iso_standards"):
    tok_to = _cots_clamp_timeout(8.0, cancel_event, deadline_monotonic)
    if tok_to is None:
      return {"found": False, "queried_providers": queried, "candidates": []}
    queried.append("digikey")
    try:
      tok_body = urllib.parse.urlencode({
          "client_id": dk_id,
          "client_secret": dk_secret,
          "grant_type": "client_credentials",
      }).encode("utf-8")
      tok_req = urllib.request.Request(
          "https://api.digikey.com/v1/oauth2/token",
          data=tok_body,
          headers={"Content-Type": "application/x-www-form-urlencoded"},
      )
      with urllib.request.urlopen(tok_req, timeout=tok_to) as tresp:
        access_token = str(
            json.loads(tresp.read().decode("utf-8", errors="ignore")).get(
                "access_token"
            )
            or ""
        )
      if access_token:
        s_to = _cots_clamp_timeout(10.0, cancel_event, deadline_monotonic)
        if s_to is None:
          return {
              "found": False,
              "queried_providers": queried,
              "candidates": [],
          }
        s_body = json.dumps({"Keywords": term, "Limit": 5}).encode("utf-8")
        s_req = urllib.request.Request(
            "https://api.digikey.com/products/v4/search/keyword",
            data=s_body,
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-DIGIKEY-Client-Id": dk_id,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(s_req, timeout=s_to) as sresp:
          payload = json.loads(sresp.read().decode("utf-8", errors="ignore"))
        prods = payload.get("Products") or []
        if prods:
          p0 = prods[0]
          mpn = str(p0.get("ManufacturerProductNumber") or term)
          mfg = str(
              (p0.get("Manufacturer") or {}).get("Name") or "DigiKey Verified"
          )
          pkg = ""
          for param in p0.get("Parameters") or []:
            if "package" in str(param.get("ParameterText") or "").lower():
              pkg = str(param.get("ValueText") or "")
              break
          return {
              "found": True,
              "provider": "digikey",
              "queried_providers": queried,
              "part_number": mpn,
              "mpn": mpn,
              "manufacturer": mfg,
              "package": pkg,
              "datasheet_pdf_url": str(p0.get("DatasheetUrl") or ""),
              "distributor_url": str(p0.get("ProductUrl") or ""),
              "detail_specs": {
                  "description": str(
                      (p0.get("Description") or {}).get("ProductDescription")
                      or ""
                  ),
                  "quantity_available": int(p0.get("QuantityAvailable") or 0),
              },
              "candidates": [],
          }
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  # 3. Official Mouser Search API v1 (user `MOUSER_API_KEY`).
  mouser_key = os.environ.get("MOUSER_API_KEY", "").strip()
  if mouser_key and cat_low in ("auto", "mouser", "iso_standards"):
    m_to = _cots_clamp_timeout(10.0, cancel_event, deadline_monotonic)
    if m_to is None:
      return {"found": False, "queried_providers": queried, "candidates": []}
    queried.append("mouser")
    try:
      m_url = (
          "https://api.mouser.com/api/v1/search/partnumber?apiKey="
          + urllib.parse.quote_plus(mouser_key)
      )
      m_body = json.dumps(
          {"SearchByPartRequest": {"mouserPartNumber": term}}
      ).encode("utf-8")
      m_req = urllib.request.Request(
          m_url,
          data=m_body,
          headers={
              "Content-Type": "application/json",
              "Accept": "application/json",
          },
      )
      with urllib.request.urlopen(m_req, timeout=m_to) as mresp:
        mpay = json.loads(mresp.read().decode("utf-8", errors="ignore"))
      parts = (mpay.get("SearchResults") or {}).get("Parts") or []
      if parts:
        p0 = parts[0]
        mpn = str(p0.get("ManufacturerPartNumber") or term)
        mfg = str(p0.get("Manufacturer") or "Mouser Verified")
        return {
            "found": True,
            "provider": "mouser",
            "queried_providers": queried,
            "part_number": str(p0.get("MouserPartNumber") or mpn),
            "mpn": mpn,
            "manufacturer": mfg,
            "package": str(p0.get("Description") or ""),
            "datasheet_pdf_url": str(p0.get("DataSheetUrl") or ""),
            "distributor_url": str(p0.get("ProductDetailUrl") or ""),
            "detail_specs": {
                "description": str(p0.get("Description") or ""),
                "availability": str(p0.get("Availability") or ""),
            },
            "candidates": [],
        }
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  # 4. Official Nexar / Octopart GraphQL API (user OAuth2 credentials).
  nx_id = os.environ.get("NEXAR_CLIENT_ID", "").strip()
  nx_secret = os.environ.get("NEXAR_CLIENT_SECRET", "").strip()
  if (
      nx_id
      and nx_secret
      and cat_low in (
          "auto",
          "nexar_octopart",
          "octopart",
          "nexar",
          "iso_standards",
      )
  ):
    ntok_to = _cots_clamp_timeout(8.0, cancel_event, deadline_monotonic)
    if ntok_to is None:
      return {"found": False, "queried_providers": queried, "candidates": []}
    queried.append("nexar_octopart")
    try:
      ntok_body = urllib.parse.urlencode({
          "grant_type": "client_credentials",
          "client_id": nx_id,
          "client_secret": nx_secret,
          "scope": "supply.domain",
      }).encode("utf-8")
      ntok_req = urllib.request.Request(
          "https://identity.nexar.com/connect/token",
          data=ntok_body,
          headers={"Content-Type": "application/x-www-form-urlencoded"},
      )
      with urllib.request.urlopen(ntok_req, timeout=ntok_to) as ntresp:
        ntoken = str(
            json.loads(ntresp.read().decode("utf-8", errors="ignore")).get(
                "access_token"
            )
            or ""
        )
      if ntoken:
        g_to = _cots_clamp_timeout(10.0, cancel_event, deadline_monotonic)
        if g_to is None:
          return {
              "found": False,
              "queried_providers": queried,
              "candidates": [],
          }
        gql = {
            "query": (
                "query($q: String!) { supSearchMpn(q: $q, limit: 3) {"
                " results { part { mpn shortDescription manufacturer { name }"
                " bestDatasheet { url } octopartUrl } } } }"
            ),
            "variables": {"q": term},
        }
        greq = urllib.request.Request(
            "https://api.nexar.com/graphql",
            data=json.dumps(gql).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {ntoken}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(greq, timeout=g_to) as gresp:
          gpay = json.loads(gresp.read().decode("utf-8", errors="ignore"))
        rows = ((gpay.get("data") or {}).get("supSearchMpn") or {}).get(
            "results"
        ) or []
        if rows and isinstance(rows[0], Mapping) and rows[0].get("part"):
          pt = rows[0]["part"]
          mpn = str(pt.get("mpn") or term)
          mfg = str((pt.get("manufacturer") or {}).get("name") or "Nexar")
          return {
              "found": True,
              "provider": "nexar_octopart",
              "queried_providers": queried,
              "part_number": mpn,
              "mpn": mpn,
              "manufacturer": mfg,
              "package": str(pt.get("shortDescription") or ""),
              "datasheet_pdf_url": str(
                  (pt.get("bestDatasheet") or {}).get("url") or ""
              ),
              "distributor_url": str(pt.get("octopartUrl") or ""),
              "detail_specs": {
                  "description": str(pt.get("shortDescription") or ""),
              },
              "candidates": [],
          }
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  return {"found": False, "queried_providers": queried, "candidates": []}


def _enrich_ecad_via_official_api(
    spec: Mapping[str, Any],
    work_dir: str,
    slug: str,
    *,
    fetch_footprint: bool = True,
    batch_deadline_monotonic: float | None = None,
    batch_cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
  """Enriches an ECAD component using Pillar 2 official APIs and JEDEC footprints."""
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return {
        "found": False,
        "aborted": True,
        "queried_providers": [],
        "candidates": [],
    }
  pre = spec.get("official_api_result")
  if isinstance(pre, Mapping) and pre.get("found"):
    api_res = dict(pre)
  else:
    api_res = _query_official_distributor_apis(
        query=str(spec.get("search_keyword") or spec.get("mpn") or ""),
        part_number=str(spec.get("part_number") or ""),
        catalog=str(spec.get("catalog") or "auto"),
        deadline_monotonic=batch_deadline_monotonic,
        cancel_event=batch_cancel_ev,
    )

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return {
        "found": False,
        "aborted": True,
        "queried_providers": api_res.get("queried_providers", []),
        "candidates": [],
    }

  if not api_res.get("found"):
    return {
        "found": False,
        "queried_providers": api_res.get("queried_providers", []),
        "candidates": [],
    }

  pdf_url = str(api_res.get("datasheet_pdf_url") or "")
  pdf_path = os.path.join(work_dir, f"{slug}_datasheet.pdf")
  downloaded_pdf = False
  if pdf_url:
    pdf_timeout_s = _cots_clamp_timeout(
        10.0, batch_cancel_ev, batch_deadline_monotonic
    )
    if pdf_timeout_s is not None:
      try:
        req_pdf = urllib.request.Request(
            pdf_url, headers={"User-Agent": "GemCAD-COTS/1.0"}
        )
        with urllib.request.urlopen(req_pdf, timeout=pdf_timeout_s) as presp:
          pdf_bytes = presp.read()
        if pdf_bytes.startswith(b"%PDF") and not _cots_batch_is_aborted(
            batch_cancel_ev, batch_deadline_monotonic
        ):
          pathlib.Path(pdf_path).write_bytes(pdf_bytes)
          downloaded_pdf = True
      except (OSError, ValueError):
        downloaded_pdf = False

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return {
        "found": False,
        "aborted": True,
        "queried_providers": api_res.get("queried_providers", []),
        "candidates": [],
    }

  mpn_val = str(api_res.get("mpn") or spec.get("mpn") or "")
  pkg_val = str(api_res.get("package") or "")
  jedec_resolved = _infer_ecad_jedec_package_spec(
      f"{mpn_val} {spec.get('search_keyword', '')} {pkg_val}",
      pkg_hint=pkg_val,
  )
  footprint_meta: dict[str, Any] = {}
  if fetch_footprint:
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return {
          "found": False,
          "aborted": True,
          "queried_providers": api_res.get("queried_providers", []),
          "candidates": [],
      }
    step_path = os.path.join(work_dir, f"{slug}.step")
    kicad_mod_path = os.path.join(work_dir, f"{slug}.kicad_mod")
    footprint_meta = _synthesize_jedec_kicad_mod(
        jedec_resolved,
        footprint_name=jedec_resolved["package_code"],
        part_id=str(api_res.get("part_number") or mpn_val),
        mpn=mpn_val,
        step_path=step_path,
        output_kicad_mod_path=kicad_mod_path,
    )

  return {
      "found": True,
      "provider": str(api_res.get("provider") or ""),
      "queried_providers": api_res.get("queried_providers", []),
      "part_number": str(api_res.get("part_number") or mpn_val),
      "mpn": mpn_val,
      "manufacturer": str(
          api_res.get("manufacturer") or "Official Distributor"
      ),
      "package": pkg_val or jedec_resolved["package_code"],
      "jedec_package": jedec_resolved,
      "datasheet_pdf_url": pdf_url,
      "distributor_url": str(api_res.get("distributor_url") or ""),
      "downloaded_manufacturer_pdf": downloaded_pdf,
      "pdf_path": pdf_path if downloaded_pdf else "",
      "footprint": footprint_meta,
      "detail_specs": dict(api_res.get("detail_specs") or {}),
      "candidates": list(api_res.get("candidates") or []),
  }


_COTS_CACHE_WRITE_LOCK = threading.Lock()


def _resolve_cots_cache_root() -> str:
  """Resolves persistent content-addressed COTS cache directory (respecting `TEST_TMPDIR`)."""
  env_dir = os.environ.get("GEMCAD_COTS_CACHE_DIR", "").strip()
  if env_dir.lower() in ("0", "false", "off", "none", "disable", "disabled"):
    return ""
  if env_dir:
    return os.path.abspath(os.path.expanduser(env_dir))
  test_tmp = os.environ.get("TEST_TMPDIR", "").strip()
  if test_tmp:
    return os.path.join(test_tmp, "gemcad_cots_cache")
  return os.path.join(os.path.expanduser("~"), ".cache", "gemcad", "cots_cache")


def _compute_cots_cache_key(
    *,
    query: str,
    catalog: str,
    part_number: str,
    params_override: Mapping[str, Any],
    export_formats: str,
    render_preview: bool,
) -> str:
  """Computes a deterministic SHA-256 cache key for a COTS fetch request."""
  norm_formats = ",".join(
      sorted(
          f.strip().lower()
          for f in (export_formats or "").split(",")
          if f.strip()
      )
  )
  key_payload = {
      "v": 3,
      "query": " ".join((query or "").strip().lower().split()),
      "catalog": (catalog or "auto").strip().lower(),
      "part_number": (part_number or "").strip().lower(),
      "params": dict(params_override),
      "formats": norm_formats,
      "render_preview": bool(render_preview),
  }
  canonical = json.dumps(key_payload, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _try_restore_cots_from_cache(
    *,
    cache_entry_dir: str,
    session: Any,
    act: str,
    query: str,
    work_dir: str,
    slug_override: str,
    render_preview: bool,
    slug_suffix: str = "",
    batch_deadline_monotonic: float | None = None,
    batch_cancel_ev: threading.Event | None = None,
) -> dict[str, Any] | None:
  """Restores cached COTS `.step`/`.stl`/`.kicad_mod`/`.pdf`/`.json` artifacts in `<20 ms`."""
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return None
  with _COTS_CACHE_WRITE_LOCK:
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return None
    meta_file = os.path.join(cache_entry_dir, "entry_meta.json")
    cached_stl = os.path.join(cache_entry_dir, "part.stl")
    if not (os.path.isfile(meta_file) and os.path.isfile(cached_stl)):
      return None
    try:
      meta = json.loads(pathlib.Path(meta_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
      return None
    if not isinstance(meta, Mapping):
      return None

    spec = dict(meta.get("spec") or {})
    has_step = bool(meta.get("has_step", False))
    cached_step = os.path.join(cache_entry_dir, "part.step")
    if has_step and not os.path.isfile(cached_step):
      return None

    if slug_override:
      slug = slug_override
    else:
      base_slug = (
          re.sub(
              r"[^a-zA-Z0-9_-]+",
              "_",
              f"cots_{spec.get('catalog', 'part')}_{spec.get('part_number', 'item')}",
          )
          .strip("_")
          .lower()[:56]
      )
      slug = f"{base_slug}{slug_suffix}" if slug_suffix else base_slug
    step_path = os.path.join(work_dir, f"{slug}.step")
    stl_path = os.path.join(work_dir, f"{slug}.stl")
    pdf_path = os.path.join(work_dir, f"{slug}_datasheet.pdf")
    views_png_path = os.path.join(work_dir, f"{slug}_views.png")
    datasheet_json_path = os.path.join(work_dir, f"{slug}_datasheet.json")
    datasheet_md_path = os.path.join(work_dir, f"{slug}_datasheet.md")

    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return None
    try:
      shutil.copyfile(cached_stl, stl_path)
      if has_step:
        shutil.copyfile(cached_step, step_path)
      cached_pdf = os.path.join(cache_entry_dir, "datasheet.pdf")
      if os.path.isfile(cached_pdf):
        shutil.copyfile(cached_pdf, pdf_path)
      cached_png = os.path.join(cache_entry_dir, "views.png")
      if render_preview and os.path.isfile(cached_png):
        shutil.copyfile(cached_png, views_png_path)
      kicad_mod_path = ""
      cached_mod = os.path.join(cache_entry_dir, "part.kicad_mod")
      if os.path.isfile(cached_mod):
        kicad_mod_path = os.path.join(work_dir, f"{slug}.kicad_mod")
        mod_txt = pathlib.Path(cached_mod).read_text(encoding="utf-8")
        if has_step:
          mod_txt = re.sub(
              r'\(model\s+"[^"]*"',
              lambda _m: f'(model "{step_path}"',
              mod_txt,
              count=1,
          )
        pathlib.Path(kicad_mod_path).write_text(mod_txt, encoding="utf-8")
    except OSError:
      return None

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return None
  eff_step_path = step_path if (has_step and os.path.isfile(step_path)) else ""
  step_sz = os.path.getsize(eff_step_path) if eff_step_path else 0
  stl_sz = os.path.getsize(stl_path)
  pdf_sz = os.path.getsize(pdf_path) if os.path.isfile(pdf_path) else 0
  cad_source_mode = str(
      meta.get("cad_source_mode") or "parametric_brep_bd_warehouse"
  )
  brep_meta = dict(meta.get("brep_meta") or {})
  stl_meta = dict(meta.get("stl_meta") or {})
  mating_specs = dict(spec.get("mating_specs") or {})
  if kicad_mod_path:
    mating_specs["kicad_mod_path"] = kicad_mod_path
  spec["mating_specs"] = mating_specs
  candidates = list(meta.get("candidates") or [])
  downloaded_pdf = bool(meta.get("downloaded_manufacturer_pdf", False))
  eff_views = views_png_path if os.path.isfile(views_png_path) else ""
  pkg_assumed = bool(meta.get("package_assumed_fallback", False))
  cached_warnings = list(meta.get("warnings") or [])

  datasheet_payload = {
      "catalog": spec.get("catalog"),
      "part_number": spec.get("part_number"),
      "mpn": spec.get("mpn"),
      "title": spec.get("title"),
      "manufacturer": spec.get("manufacturer"),
      "category": spec.get("category"),
      "cad_source_mode": cad_source_mode,
      "step_path": eff_step_path,
      "stl_path": stl_path,
      "kicad_mod_path": kicad_mod_path,
      "datasheet_pdf_path": pdf_path,
      "downloaded_manufacturer_pdf": downloaded_pdf,
      "viewport_png": eff_views,
      "brep_metrology": brep_meta,
      "mesh_metrology": stl_meta,
      "specifications": spec.get("specs", {}),
      "mating_and_integration_specs": mating_specs,
  }
  pathlib.Path(datasheet_json_path).write_text(
      json.dumps(datasheet_payload, indent=2) + "\n", encoding="utf-8"
  )
  md_lines = [
      f"# {spec.get('title')}",
      "",
      f"- **Catalog**: `{spec.get('catalog')}`",
      f"- **Part Number**: `{spec.get('part_number')}`",
      f"- **Manufacturer Part Number (MPN)**: `{spec.get('mpn')}`",
      f"- **Manufacturer**: {spec.get('manufacturer')}",
      f"- **CAD Source Mode**: `{cad_source_mode}`",
      (
          f"- **3D STEP Model**: `{eff_step_path}` (`{step_sz}` bytes)"
          if eff_step_path
          else "- **3D STEP Model**: none (STL-only asset)"
      ),
      f"- **3D STL Mesh**: `{stl_path}` (`{stl_sz}` bytes)",
      f"- **Datasheet PDF**: `{pdf_path}` (`{pdf_sz}` bytes)",
  ]
  if kicad_mod_path:
    md_lines.append(f"- **KiCad Footprint**: `{kicad_mod_path}`")
  pathlib.Path(datasheet_md_path).write_text(
      "\n".join(md_lines) + "\n", encoding="utf-8"
  )

  with session._state_lock:  # pylint: disable=protected-access
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return None
    session.active_step_path = eff_step_path
    session.active_stl_path = stl_path
    if eff_views:
      session.active_render_png_path = eff_views
    session.jobs_completed += 1

  res_out: dict[str, Any] = {
      "status": "ok",
      "kernel": "opencascade_cots_catalog",
      "action": act,
      "query": query,
      "cache_hit": True,
      "cache_dir": cache_entry_dir,
      "catalog": spec.get("catalog"),
      "part_number": spec.get("part_number"),
      "mpn": spec.get("mpn"),
      "title": spec.get("title"),
      "manufacturer": spec.get("manufacturer"),
      "category": spec.get("category"),
      "cad_source_mode": cad_source_mode,
      "package_assumed_fallback": pkg_assumed,
      "step_path": eff_step_path,
      "step_size_bytes": step_sz,
      "stl_path": stl_path,
      "stl_size_bytes": stl_sz,
      "kicad_mod_path": kicad_mod_path,
      "datasheet_pdf_path": pdf_path,
      "datasheet_pdf_size_bytes": pdf_sz,
      "downloaded_manufacturer_pdf": downloaded_pdf,
      "datasheet_json_path": datasheet_json_path,
      "datasheet_md_path": datasheet_md_path,
      "viewport_png": eff_views,
      "multiview_6angle_png": eff_views,
      "files": {
          "step_path": eff_step_path,
          "stl_path": stl_path,
          "kicad_mod_path": kicad_mod_path,
          "datasheet_pdf_path": pdf_path,
          "datasheet_json_path": datasheet_json_path,
          "datasheet_md_path": datasheet_md_path,
          "views_png_path": eff_views,
      },
      "brep_metrology": brep_meta,
      "mesh_metrology": stl_meta,
      "specifications": spec.get("specs", {}),
      "mating_and_integration_specs": mating_specs,
      "candidates": candidates,
  }
  if cached_warnings:
    res_out["warnings"] = cached_warnings
  return res_out


def _store_cots_to_cache(
    *,
    cache_entry_dir: str,
    spec: Mapping[str, Any],
    cad_source_mode: str,
    step_path: str,
    stl_path: str,
    kicad_mod_path: str,
    pdf_path: str,
    views_png_path: str,
    brep_meta: Mapping[str, Any],
    stl_meta: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    downloaded_manufacturer_pdf: bool,
    package_assumed_fallback: bool = False,
    warnings: Sequence[str] = (),
) -> None:
  """Persists generated COTS artifacts into `<cache_root>/<sha256>/` atomically."""
  if not cache_entry_dir or not os.path.isfile(stl_path):
    return
  parent_root = os.path.dirname(cache_entry_dir)
  try:
    with _COTS_CACHE_WRITE_LOCK:
      os.makedirs(parent_root, exist_ok=True)
      stage_dir = tempfile.mkdtemp(prefix=".tmp_cots_", dir=parent_root)
      try:
        has_step = bool(step_path and os.path.isfile(step_path))
        if has_step:
          shutil.copyfile(step_path, os.path.join(stage_dir, "part.step"))
        shutil.copyfile(stl_path, os.path.join(stage_dir, "part.stl"))
        if kicad_mod_path and os.path.isfile(kicad_mod_path):
          shutil.copyfile(
              kicad_mod_path, os.path.join(stage_dir, "part.kicad_mod")
          )
        if pdf_path and os.path.isfile(pdf_path):
          shutil.copyfile(pdf_path, os.path.join(stage_dir, "datasheet.pdf"))
        if views_png_path and os.path.isfile(views_png_path):
          shutil.copyfile(views_png_path, os.path.join(stage_dir, "views.png"))
        meta_obj = {
            "spec": dict(spec),
            "cad_source_mode": cad_source_mode,
            "has_step": has_step,
            "brep_meta": dict(brep_meta),
            "stl_meta": dict(stl_meta),
            "candidates": [dict(c) for c in candidates],
            "downloaded_manufacturer_pdf": bool(downloaded_manufacturer_pdf),
            "package_assumed_fallback": bool(package_assumed_fallback),
            "warnings": list(warnings),
        }
        pathlib.Path(os.path.join(stage_dir, "entry_meta.json")).write_text(
            json.dumps(meta_obj, indent=2), encoding="utf-8"
        )
        if os.path.isdir(cache_entry_dir):
          shutil.rmtree(cache_entry_dir, ignore_errors=True)
        os.replace(stage_dir, cache_entry_dir)
      finally:
        if os.path.isdir(stage_dir):
          shutil.rmtree(stage_dir, ignore_errors=True)
  except OSError:
    pass


_COTS_3D_FORMAT_TOKENS: frozenset[str] = frozenset({"step", "stl", "3d", "cad"})
_COTS_FOOTPRINT_FORMAT_TOKENS: frozenset[str] = frozenset(
    {"footprint", "kicad", "kicad_mod"}
)
_COTS_SETUP_REMEDIATION = (
    'gemcad_setup(adapter="opensource", '
    "install_missing_packages=True, skip_apt=True)"
)


def _cots_requests_3d_geometry(
    export_formats: str, require_3d_geometry: bool | None
) -> bool:
  """Returns whether the COTS request requires 3D STEP/STL geometry output."""
  if require_3d_geometry is not None:
    return bool(require_3d_geometry)
  tokens = {
      tok.strip().lower()
      for tok in str(export_formats or "").split(",")
      if tok.strip()
  }
  if not tokens:
    return True
  return bool(tokens & _COTS_3D_FORMAT_TOKENS)


def _cots_requests_footprint(export_formats: str, *, needs_3d: bool) -> bool:
  """Returns whether the COTS request expects a KiCad footprint artifact."""
  if needs_3d:
    return True
  tokens = {
      tok.strip().lower()
      for tok in str(export_formats or "").split(",")
      if tok.strip()
  }
  if not tokens:
    return True
  return bool(tokens & _COTS_FOOTPRINT_FORMAT_TOKENS)


def _cots_distributor_url(
    spec: Mapping[str, Any], ecad_live_info: Mapping[str, Any]
) -> str:
  """Returns an official distributor or repository URL for a matched COTS spec (no scraping)."""
  explicit = str(
      spec.get("distributor_url")
      or spec.get("remote_step_url")
      or ecad_live_info.get("distributor_url")
      or ""
  ).strip()
  if explicit:
    return explicit
  term = str(
      spec.get("mpn") or spec.get("part_number") or spec.get("title") or ""
  ).strip()
  if not term:
    return ""
  cat = str(spec.get("catalog") or "").strip().lower()
  urls = _build_official_distributor_search_urls(term, catalog=cat)
  if cat in urls:
    return urls[cat]
  if spec.get("kind") == "ecad_component":
    return urls.get("digikey", "")
  return urls.get("mcmaster", "")


def _execute_local_cots_ingest(
    *,
    session: Any,
    query: str,
    part_number: str,
    work_dir: str,
    local_step_path: str,
    local_datasheet_path: str,
    render_preview: bool,
    timeout_s: float | None,
    batch_deadline_monotonic: float | None = None,
    batch_cancel_ev: threading.Event | None = None,
    parse_stl_triangles_and_metrology: Callable[..., Any] | None = None,
    render_multiview_triangles_png: Callable[..., Any] | None = None,
) -> dict[str, Any]:
  """Pillar 4: Ingests user-supplied local STEP/STL and/or PDF datasheet."""

  def _aborted_ingest() -> dict[str, Any]:
    return {
        "status": "error",
        "tool": "cots_search_and_fetch_part",
        "kernel": "opencascade_cots_catalog",
        "action": "ingest_local",
        "query": query,
        "timed_out": True,
        "error_code": "cots_batch_item_timeout",
        "error": (
            f"COTS batch budget exhausted during local ingest for {query!r}."
        ),
    }

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _aborted_ingest()
  src_cad = (
      os.path.abspath(os.path.expanduser(local_step_path.strip()))
      if local_step_path.strip()
      else ""
  )
  src_pdf = (
      os.path.abspath(os.path.expanduser(local_datasheet_path.strip()))
      if local_datasheet_path.strip()
      else ""
  )
  if not src_cad and not src_pdf:
    return {
        "status": "error",
        "kernel": "opencascade_cots_catalog",
        "action": "ingest_local",
        "error_code": "missing_local_ingest_paths",
        "error": (
            "Provide `local_step_path` (`.step`/`.stp`/`.stl`) and/or"
            " `local_datasheet_path` (`.pdf`) for `action='ingest_local'`."
        ),
    }
  if src_cad and not os.path.isfile(src_cad):
    return {
        "status": "error",
        "kernel": "opencascade_cots_catalog",
        "action": "ingest_local",
        "error": f"Local CAD file not found: {src_cad!r}.",
    }
  if src_pdf and not os.path.isfile(src_pdf):
    return {
        "status": "error",
        "kernel": "opencascade_cots_catalog",
        "action": "ingest_local",
        "error": f"Local datasheet PDF not found: {src_pdf!r}.",
    }

  base_label = (
      part_number.strip()
      or query.strip()
      or (pathlib.Path(src_cad).stem if src_cad else pathlib.Path(src_pdf).stem)
  )
  slug = (
      re.sub(r"[^a-zA-Z0-9_-]+", "_", f"cots_local_{base_label}")
      .strip("_")
      .lower()[:56]
  )
  out_step = ""
  out_stl = ""
  out_pdf = ""
  brep_meta: dict[str, Any] = {}
  stl_meta: dict[str, Any] = {}
  views_png = ""

  if src_cad:
    ext = pathlib.Path(src_cad).suffix.lower()
    if ext in (".step", ".stp"):
      hdr = pathlib.Path(src_cad).read_bytes()[:512]
      if b"ISO-10303-21" not in hdr:
        return {
            "status": "error",
            "kernel": "opencascade_cots_catalog",
            "action": "ingest_local",
            "error": (
                "File does not appear to be a valid ISO-10303-21 STEP file:"
                f" {src_cad!r}."
            ),
        }
      out_step = os.path.join(work_dir, f"{slug}.step")
      if os.path.abspath(src_cad) != os.path.abspath(out_step):
        shutil.copy2(src_cad, out_step)
    elif ext == ".stl":
      out_stl = os.path.join(work_dir, f"{slug}.stl")
      if os.path.abspath(src_cad) != os.path.abspath(out_stl):
        shutil.copy2(src_cad, out_stl)
    else:
      return {
          "status": "error",
          "kernel": "opencascade_cots_catalog",
          "action": "ingest_local",
          "error": (
              f"Unsupported CAD extension {ext!r}; expected .step, .stp, or"
              " .stl."
          ),
      }

  if src_pdf:
    pdf_hdr = pathlib.Path(src_pdf).read_bytes()[:16]
    if not pdf_hdr.startswith(b"%PDF"):
      return {
          "status": "error",
          "kernel": "opencascade_cots_catalog",
          "action": "ingest_local",
          "error": f"File does not have a valid %PDF header: {src_pdf!r}.",
      }
    out_pdf = os.path.join(work_dir, f"{slug}_datasheet.pdf")
    if os.path.abspath(src_pdf) != os.path.abspath(out_pdf):
      shutil.copy2(src_pdf, out_pdf)

  if out_step:
    py_bin = session._find_python_with_module("build123d")  # pylint: disable=protected-access
    if py_bin:
      cand_stl = os.path.join(work_dir, f"{slug}.stl")
      brep_json = os.path.join(work_dir, f"{slug}_brep.json")
      drv = os.path.join(work_dir, f"_{slug}_ingest_verify.py")
      drv_code = textwrap.dedent(f"""\
          import json
          from build123d import export_stl, import_step
          shp = import_step({out_step!r})
          export_stl(shp, {cand_stl!r})
          bb = shp.bounding_box()
          meta = {{
              "volume_mm3": round(float(shp.volume), 4),
              "area_mm2": round(float(shp.area), 4),
              "bbox_mm": [round(float(bb.size.X), 4), round(float(bb.size.Y), 4), round(float(bb.size.Z), 4)],
              "solid_count": len(shp.solids()),
              "face_count": len(shp.faces()),
          }}
          with open({brep_json!r}, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)
          """)
      if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
        return _aborted_ingest()
      eff_ingest_to = timeout_s
      if batch_deadline_monotonic is not None:
        rem_ing = batch_deadline_monotonic - time.monotonic()
        if rem_ing <= 0.05:
          return _aborted_ingest()
        eff_ingest_to = (
            min(float(eff_ingest_to), rem_ing)
            if (eff_ingest_to is not None and float(eff_ingest_to) > 0)
            else rem_ing
        )
      pathlib.Path(drv).write_text(drv_code, encoding="utf-8")
      ingest_cmd_kwargs: dict[str, Any] = {
          "tool_name": "cots_search_and_fetch_part",
          "timeout_s": eff_ingest_to,
          "stage": "cots_local_ingest_verify",
      }
      if batch_cancel_ev is not None:
        ingest_cmd_kwargs["cancel_event"] = batch_cancel_ev
      proc, to_err = session.run_cmd_checked([py_bin, drv], **ingest_cmd_kwargs)
      if to_err is None and proc is not None and proc.returncode == 0:
        if os.path.isfile(cand_stl):
          out_stl = cand_stl
        if os.path.isfile(brep_json):
          try:
            brep_meta = json.loads(pathlib.Path(brep_json).read_text("utf-8"))
          except ValueError:
            brep_meta = {}

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _aborted_ingest()
  if out_stl and os.path.isfile(out_stl):
    parse_stl_fn = parse_stl_triangles_and_metrology or _load_cad_tools_helper(
        "parse_stl_triangles_and_metrology"
    )
    render_png_fn = render_multiview_triangles_png or _load_cad_tools_helper(
        "render_multiview_triangles_png"
    )
    stl_tris, stl_meta = parse_stl_fn(out_stl)
    if (
        render_preview
        and stl_tris
        and not _cots_batch_is_aborted(
            batch_cancel_ev, batch_deadline_monotonic
        )
    ):
      views_png = os.path.join(work_dir, f"{slug}_views.png")
      render_png_fn(stl_tris, views_png)

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _aborted_ingest()
  ds_json = os.path.join(work_dir, f"{slug}_datasheet.json")
  ds_md = os.path.join(work_dir, f"{slug}_datasheet.md")
  payload = {
      "catalog": "local_ingest",
      "part_number": part_number or base_label,
      "mpn": base_label,
      "title": f"Local Ingested COTS Asset: {base_label}",
      "cad_source_mode": "local_user_ingest",
      "step_path": out_step,
      "stl_path": out_stl,
      "datasheet_pdf_path": out_pdf,
      "brep_metrology": brep_meta,
      "mesh_metrology": stl_meta,
  }
  pathlib.Path(ds_json).write_text(
      json.dumps(payload, indent=2) + "\n", encoding="utf-8"
  )
  pathlib.Path(ds_md).write_text(
      f"# Local Ingested COTS Asset: {base_label}\n\n"
      f"- **STEP**: `{out_step}`\n"
      f"- **STL**: `{out_stl}`\n"
      f"- **Datasheet PDF**: `{out_pdf}`\n",
      encoding="utf-8",
  )
  with session._state_lock:  # pylint: disable=protected-access
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return _aborted_ingest()
    if out_step:
      session.active_step_path = out_step
    if out_stl:
      session.active_stl_path = out_stl
    session.jobs_completed += 1

  return {
      "status": "ok",
      "kernel": "opencascade_cots_catalog",
      "action": "ingest_local",
      "query": query,
      "catalog": "local_ingest",
      "part_number": part_number or base_label,
      "mpn": base_label,
      "title": f"Local Ingested COTS Asset: {base_label}",
      "cad_source_mode": "local_user_ingest",
      "step_path": out_step,
      "stl_path": out_stl,
      "datasheet_pdf_path": out_pdf,
      "datasheet_json_path": ds_json,
      "datasheet_md_path": ds_md,
      "viewport_png": (
          views_png if (views_png and os.path.isfile(views_png)) else ""
      ),
      "brep_metrology": brep_meta,
      "mesh_metrology": stl_meta,
      "files": {
          "step_path": out_step,
          "stl_path": out_stl,
          "datasheet_pdf_path": out_pdf,
          "datasheet_json_path": ds_json,
          "datasheet_md_path": ds_md,
          "views_png_path": (
              views_png if (views_png and os.path.isfile(views_png)) else ""
          ),
      },
  }


def _write_cots_datasheets_and_payload(
    *,
    work_dir: str,
    slug: str,
    spec: Mapping[str, Any],
    ecad_live_info: Mapping[str, Any],
    cad_source_mode: str,
    act: str,
    query: str,
    step_path: str,
    stl_path: str,
    package_assumed_fallback: bool,
    candidates: Sequence[Any],
    warnings: Sequence[str],
    cad_note: str = "",
    views_png_path: str = "",
    brep_meta: Mapping[str, Any] | None = None,
    stl_meta: Mapping[str, Any] | None = None,
    skip_reason: str = "",
    status: str = "ok",
    needs_setup: bool | None = None,
    tool_name: str = "",
) -> dict[str, Any]:
  """Writes COTS datasheet PDF/JSON/Markdown and builds tool payload."""
  pdf_path = os.path.join(work_dir, f"{slug}_datasheet.pdf")
  has_step = bool(step_path and os.path.isfile(step_path))
  step_sz = os.path.getsize(step_path) if has_step else 0
  stl_sz = (
      os.path.getsize(stl_path) if stl_path and os.path.isfile(stl_path) else 0
  )
  catalog_note = (
      f"Catalog: {spec.get('catalog')} | Manufacturer:"
      f" {spec.get('manufacturer')}"
  )
  if skip_reason:
    pdf_notes = [catalog_note, cad_note] if cad_note else [catalog_note]
  else:
    pdf_notes = [
        catalog_note,
        f"CAD Source Mode: {cad_source_mode}",
        (
            f"STEP File: {os.path.basename(step_path)} ({step_sz} bytes)"
            if has_step
            else "STEP File: none (STL-only repository asset)"
        ),
        f"STL File: {os.path.basename(stl_path)} ({stl_sz} bytes)",
    ]
  spec_map = dict(spec.get("specs") or {})
  mating_map = dict(spec.get("mating_specs") or {})
  pdf_specs = {**spec_map, **dict(brep_meta or {})} if brep_meta else spec_map
  if not (os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 256):
    _write_cots_engineering_datasheet_pdf(
        pdf_path,
        title=f"{spec.get('part_number')} — {spec.get('mpn')}",
        subtitle=str(spec.get("title") or ""),
        specs=pdf_specs,
        mating_specs=mating_map,
        notes=pdf_notes,
    )

  pdf_sz = os.path.getsize(pdf_path) if os.path.isfile(pdf_path) else 0
  datasheet_json_path = os.path.join(work_dir, f"{slug}_datasheet.json")
  datasheet_md_path = os.path.join(work_dir, f"{slug}_datasheet.md")
  kicad_mod_path = ecad_live_info.get("footprint", {}).get("kicad_mod_path", "")
  downloaded_mfr_pdf = bool(
      ecad_live_info.get("downloaded_manufacturer_pdf", False)
  )
  eff_views_png = (
      views_png_path
      if views_png_path and os.path.isfile(views_png_path)
      else ""
  )
  distributor_url = (
      _cots_distributor_url(spec, ecad_live_info) if skip_reason else ""
  )
  datasheet_pdf_url = (
      str(ecad_live_info.get("datasheet_pdf_url") or "") if skip_reason else ""
  )

  datasheet_payload: dict[str, Any] = {
      "catalog": spec.get("catalog"),
      "part_number": spec.get("part_number"),
      "mpn": spec.get("mpn"),
      "title": spec.get("title"),
      "manufacturer": spec.get("manufacturer"),
      "category": spec.get("category"),
      "cad_source_mode": cad_source_mode,
      "step_path": step_path,
      "stl_path": stl_path,
      "kicad_mod_path": kicad_mod_path,
      "datasheet_pdf_path": pdf_path,
      "downloaded_manufacturer_pdf": downloaded_mfr_pdf,
      "specifications": spec.get("specs", {}),
      "mating_and_integration_specs": spec.get("mating_specs", {}),
  }
  if skip_reason:
    datasheet_payload["geometry_skipped_reason"] = skip_reason
    datasheet_payload["datasheet_pdf_url"] = datasheet_pdf_url
    datasheet_payload["distributor_url"] = distributor_url
  else:
    datasheet_payload["viewport_png"] = eff_views_png
    datasheet_payload["brep_metrology"] = dict(brep_meta or {})
    datasheet_payload["mesh_metrology"] = dict(stl_meta or {})
  pathlib.Path(datasheet_json_path).write_text(
      json.dumps(datasheet_payload, indent=2) + "\n", encoding="utf-8"
  )

  md_lines = [
      f"# {spec.get('title')}",
      "",
      f"- **Catalog**: `{spec.get('catalog')}`",
      f"- **Part Number**: `{spec.get('part_number')}`",
      f"- **Manufacturer Part Number (MPN)**: `{spec.get('mpn')}`",
      f"- **Manufacturer**: {spec.get('manufacturer')}",
  ]
  if skip_reason:
    md_lines.extend([
        f"- **3D CAD Status**: {skip_reason}",
        f"- **Datasheet PDF**: `{pdf_path}`",
    ])
    if distributor_url:
      md_lines.append(f"- **Distributor URL**: {distributor_url}")
    if datasheet_pdf_url:
      md_lines.append(f"- **Manufacturer Datasheet URL**: {datasheet_pdf_url}")
  else:
    md_lines.extend([
        f"- **CAD Source Mode**: `{cad_source_mode}`",
        (
            f"- **3D STEP Model**: `{step_path}` (`{step_sz}` bytes)"
            if has_step
            else "- **3D STEP Model**: none (STL-only asset)"
        ),
        f"- **3D STL Mesh**: `{stl_path}` (`{stl_sz}` bytes)",
        f"- **Datasheet PDF**: `{pdf_path}` (`{pdf_sz}` bytes)",
    ])
  if kicad_mod_path:
    md_lines.append(f"- **KiCad Footprint**: `{kicad_mod_path}`")
    if not skip_reason:
      md_lines.append(
          "- **ECAD Footprint Source**: GemCAD JEDEC IPC-7351 Parametric"
          " Footprint"
      )
  sec_idx = 1
  if not skip_reason:
    md_lines.extend(["", f"## {sec_idx}. B-Rep & Dimensional Metrology", ""])
    for k, v in (brep_meta or {}).items():
      md_lines.append(f"- **{k}**: `{v}`")
    sec_idx += 1
  md_lines.extend(["", f"## {sec_idx}. Catalog Specifications", ""])
  for k, v in spec_map.items():
    md_lines.append(f"- **{k}**: `{v}`")
  sec_idx += 1
  md_lines.extend(["", f"## {sec_idx}. Mating & Integration Callouts", ""])
  for k, v in mating_map.items():
    md_lines.append(f"- **{k}**: `{v}`")
  pathlib.Path(datasheet_md_path).write_text(
      "\n".join(md_lines) + "\n", encoding="utf-8"
  )

  payload: dict[str, Any] = {
      "status": status,
      "kernel": "opencascade_cots_catalog",
      "action": act,
      "query": query,
      "cache_hit": False,
      "catalog": spec.get("catalog"),
      "part_number": spec.get("part_number"),
      "mpn": spec.get("mpn"),
      "title": spec.get("title"),
      "manufacturer": spec.get("manufacturer"),
      "category": spec.get("category"),
      "cad_source_mode": cad_source_mode,
      "package_assumed_fallback": package_assumed_fallback,
      "step_path": step_path,
      "step_size_bytes": step_sz,
      "stl_path": stl_path,
      "stl_size_bytes": stl_sz,
      "kicad_mod_path": kicad_mod_path,
      "datasheet_pdf_path": pdf_path,
      "datasheet_pdf_size_bytes": pdf_sz,
      "downloaded_manufacturer_pdf": downloaded_mfr_pdf,
      "datasheet_json_path": datasheet_json_path,
      "datasheet_md_path": datasheet_md_path,
      "files": {
          "step_path": step_path,
          "stl_path": stl_path,
          "kicad_mod_path": kicad_mod_path,
          "datasheet_pdf_path": pdf_path,
          "datasheet_json_path": datasheet_json_path,
          "datasheet_md_path": datasheet_md_path,
          "views_png_path": eff_views_png,
      },
      "specifications": spec.get("specs", {}),
      "mating_and_integration_specs": spec.get("mating_specs", {}),
      "candidates": list(candidates),
  }
  if tool_name:
    payload["tool"] = tool_name
  if skip_reason:
    payload["geometry_skipped_reason"] = skip_reason
  if needs_setup is not None:
    payload["needs_setup"] = needs_setup
  if brep_meta is not None:
    payload["viewport_png"] = eff_views_png
    payload["multiview_6angle_png"] = eff_views_png
    payload["brep_metrology"] = dict(brep_meta)
    payload["mesh_metrology"] = dict(stl_meta or {})
  if distributor_url:
    payload["distributor_url"] = distributor_url
  if datasheet_pdf_url:
    payload["datasheet_pdf_url"] = datasheet_pdf_url
  if skip_reason or warnings:
    payload["warnings"] = list(warnings)
  return payload


def _execute_cots_search_and_fetch(
    session: Any,
    query: str,
    catalog: str,
    action: str,
    part_number: str,
    parameters_json: str,
    output_dir: str,
    export_formats: str,
    render_preview: bool,
    batch_parts: Sequence[Any] | str | None = None,
    queries: Sequence[Any] | str | None = None,
    require_3d_geometry: bool | None = None,
    timeout_s: float | None = None,
    slug_suffix: str = "",
    prechecked_build123d_py: str | None = None,
    local_step_path: str = "",
    local_datasheet_path: str = "",
    remote_deadline_monotonic: float | None = None,
    batch_deadline_monotonic: float | None = None,
    batch_cancel_ev: threading.Event | None = None,
    *,
    format_subprocess_error_message: Callable[..., str] | None = None,
    parse_stl_triangles_and_metrology: Callable[..., Any] | None = None,
    render_multiview_triangles_png: Callable[..., Any] | None = None,
    normalize_optional_timeout: Callable[..., float | None] | None = None,
    set_active_cancel_event: Callable[..., Any] | None = None,
) -> dict[str, Any]:
  """Core dispatcher for `cots_search_and_fetch_part` (4-pillar kosher COTS)."""
  act = (action or "search_and_fetch").strip().lower()
  if remote_deadline_monotonic is None:
    budget_s = _COTS_REMOTE_SEARCH_BUDGET_S
    if timeout_s is not None and timeout_s > 0:
      budget_s = min(float(timeout_s), _COTS_REMOTE_SEARCH_BUDGET_S)
    remote_deadline_monotonic = time.monotonic() + budget_s
  if act in ("list_catalogs", "catalogs", "list"):
    return {
        "status": "ok",
        "action": "list_catalogs",
        "catalog_count": len(COTS_CATALOG_REGISTRY),
        "catalogs": list(COTS_CATALOG_REGISTRY),
        "cots_pillars": [
            "1_local_parametric_maker_cots_and_local_kicad_freecad_libs",
            "2_user_configured_official_apis_digikey_mouser_nexar",
            "3_official_distributor_web_url_guidance_no_scraping",
            "4_explicit_local_step_and_datasheet_ingest",
        ],
        "configured_api_credentials": {
            "digikey_api_v4": bool(
                os.environ.get("DIGIKEY_CLIENT_ID")
                and os.environ.get("DIGIKEY_CLIENT_SECRET")
            ),
            "mouser_search_api": bool(os.environ.get("MOUSER_API_KEY")),
            "nexar_octopart_api": bool(
                (
                    os.environ.get("NEXAR_CLIENT_ID")
                    and os.environ.get("NEXAR_CLIENT_SECRET")
                )
                or os.environ.get("OCTOPART_API_KEY")
            ),
            "maker_cots_local_parametric_live": _maker_cots_catalog is not None,
            "local_kicad_freecad_libraries_count": len(
                _discover_local_cots_library_dirs()
            ),
            "kicad_3d_gitlab_open_repo_live": True,
            "adafruit_sparkfun_freecad_github_open_repo_live": True,
            "bd_warehouse_iso_parametric_brep_live": True,
        },
    }

  # Normalize batch_parts / queries if provided (list or JSON-encoded list).
  batch_items: list[dict[str, Any]] = []
  for raw_batch_arg in (batch_parts, queries):
    if raw_batch_arg is None:
      continue
    parsed_seq: Sequence[Any] = ()
    if isinstance(raw_batch_arg, str):
      txt_b = raw_batch_arg.strip()
      if txt_b.startswith("["):
        try:
          loaded_b = json.loads(txt_b)
          if isinstance(loaded_b, Sequence) and not isinstance(loaded_b, str):
            parsed_seq = loaded_b
        except ValueError:
          parsed_seq = ()
      elif txt_b:
        parsed_seq = [
            q_item.strip() for q_item in txt_b.split(",") if q_item.strip()
        ]
    elif isinstance(raw_batch_arg, Sequence):
      parsed_seq = raw_batch_arg
    for entry in parsed_seq:
      if isinstance(entry, Mapping):
        batch_items.append(dict(entry))
      elif entry is not None and str(entry).strip():
        batch_items.append({"query": str(entry).strip()})

  if batch_items:
    # Pre-check build123d availability ONCE before parallel worker dispatch only
    # when at least one batch item requests 3D geometry.
    any_needs_3d = any(
        _cots_requests_3d_geometry(
            str(
                it.get("export_formats")
                or export_formats
                or "step,stl,datasheet,footprint"
            ),
            it.get("require_3d_geometry", require_3d_geometry),
        )
        for it in batch_items
    )
    build123d_py = (
        session._find_python_with_module("build123d")  # pylint: disable=protected-access
        if any_needs_3d
        else ""
    )
    n_items = len(batch_items)
    norm_timeout_fn = normalize_optional_timeout or _load_cad_tools_helper(
        "_normalize_optional_timeout"
    )
    set_cancel_fn = set_active_cancel_event or _load_cad_tools_helper(
        "set_active_cancel_event"
    )
    parsed_batch_to = norm_timeout_fn(timeout_s, minimum_s=0.1)
    eff_batch_budget_s = (
        parsed_batch_to if parsed_batch_to is not None else 240.0
    )
    batch_deadline = time.monotonic() + eff_batch_budget_s
    batch_cancel_ev = threading.Event()

    def _run_batch_idx(
        idx_and_item: tuple[int, dict[str, Any]],
    ) -> dict[str, Any]:
      b_idx, item_dict = idx_and_item
      prev_cancel = set_cancel_fn(batch_cancel_ev)
      try:
        top_level_params: dict[str, Any] = {
            k: item_dict[k]
            for k in _COTS_BATCH_PARAM_KEYS
            if k in item_dict and item_dict[k] is not None
        }
        raw_item_params = item_dict.get(
            "parameters_json",
            item_dict.get(
                "parameters", item_dict.get("params", parameters_json)
            ),
        )
        explicit_params: dict[str, Any] = {}
        if isinstance(raw_item_params, Mapping):
          explicit_params = dict(raw_item_params)
        elif isinstance(raw_item_params, str) and raw_item_params.strip():
          try:
            loaded_p = json.loads(raw_item_params)
            if isinstance(loaded_p, Mapping):
              explicit_params = dict(loaded_p)
          except ValueError:
            explicit_params = {}
        merged_params = {**top_level_params, **explicit_params}
        if merged_params:
          item_params_str = json.dumps(merged_params)
        elif isinstance(raw_item_params, str):
          item_params_str = raw_item_params
        else:
          item_params_str = ""
        item_query = str(
            item_dict.get("query")
            or item_dict.get("name")
            or item_dict.get("mpn")
            or ""
        ).strip()
        item_pn = str(item_dict.get("part_number") or "").strip()
        item_cat = str(item_dict.get("catalog") or catalog or "auto")
        item_act = str(item_dict.get("action") or action or "search_and_fetch")
        if not item_query and not item_pn:
          received_keys = sorted(str(k) for k in item_dict.keys())
          return {
              "status": "error",
              "kernel": "opencascade_cots_catalog",
              "action": item_act,
              "batch_index": b_idx,
              "error_code": "invalid_cots_batch_item",
              "received_keys": received_keys,
              "expected_keys": ["query", "part_number"],
              "error": (
                  f"COTS batch item [{b_idx}] has empty `query` and"
                  f" `part_number` (received keys: {received_keys}). Provide"
                  " `query` (or alias `name`/`mpn`) and/or `part_number`."
              ),
          }
        item_out = str(item_dict.get("output_dir") or output_dir or "")
        item_fmt = str(
            item_dict.get("export_formats")
            or export_formats
            or "step,stl,datasheet,footprint"
        )
        item_prev = (
            bool(item_dict["render_preview"])
            if "render_preview" in item_dict
            else render_preview
        )
        item_req_3d = (
            item_dict["require_3d_geometry"]
            if "require_3d_geometry" in item_dict
            else require_3d_geometry
        )
        item_to = item_dict.get("timeout_s", timeout_s)
        rem_batch_s = batch_deadline - time.monotonic()
        if batch_cancel_ev.is_set() or rem_batch_s <= 0.05:
          return {
              "status": "error",
              "kernel": "opencascade_cots_catalog",
              "action": item_act,
              "batch_index": b_idx,
              "query": item_query or item_pn,
              "timed_out": True,
              "error_code": "cots_batch_item_timeout",
              "error": (
                  f"COTS batch budget ({eff_batch_budget_s:.1f}s) exhausted"
                  f" before starting item [{b_idx}]"
                  f" ({item_query or item_pn!r})."
              ),
          }
        parsed_item_to = norm_timeout_fn(item_to, minimum_s=0.1)
        eff_item_to = (
            min(parsed_item_to, rem_batch_s)
            if parsed_item_to is not None
            else rem_batch_s
        )
        return _execute_cots_search_and_fetch(
            session=session,
            query=item_query,
            catalog=item_cat,
            action=item_act,
            part_number=item_pn,
            parameters_json=item_params_str,
            output_dir=item_out,
            export_formats=item_fmt,
            render_preview=item_prev,
            batch_parts=None,
            queries=None,
            require_3d_geometry=item_req_3d,
            timeout_s=eff_item_to,
            slug_suffix=f"_b{b_idx}",
            prechecked_build123d_py=build123d_py,
            format_subprocess_error_message=format_subprocess_error_message,
            parse_stl_triangles_and_metrology=parse_stl_triangles_and_metrology,
            render_multiview_triangles_png=render_multiview_triangles_png,
            normalize_optional_timeout=norm_timeout_fn,
            set_active_cancel_event=set_cancel_fn,
            remote_deadline_monotonic=min(
                remote_deadline_monotonic, batch_deadline
            ),
            batch_deadline_monotonic=batch_deadline,
            batch_cancel_ev=batch_cancel_ev,
        )
      finally:
        set_cancel_fn(prev_cancel)

    max_workers = min(6, max(1, n_items))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    futures_by_idx: dict[int, concurrent.futures.Future[dict[str, Any]]] = {}
    not_done: set[concurrent.futures.Future[dict[str, Any]]] = set()
    all_done = False
    try:
      for idx_i, raw_item in enumerate(batch_items):
        futures_by_idx[idx_i] = pool.submit(_run_batch_idx, (idx_i, raw_item))
      wait_s = max(0.1, batch_deadline - time.monotonic())
      _, not_done = concurrent.futures.wait(
          list(futures_by_idx.values()), timeout=wait_s
      )
      all_done = not not_done
      if not_done:
        batch_cancel_ev.set()
      results: list[dict[str, Any]] = []
      for idx_i, raw_item in enumerate(batch_items):
        fut = futures_by_idx[idx_i]
        if fut in not_done:
          fut.cancel()
          if isinstance(raw_item, Mapping):
            item_label = str(
                raw_item.get("query")
                or raw_item.get("name")
                or raw_item.get("part_number")
                or ""
            )
          else:
            item_label = str(raw_item or "")
          results.append({
              "status": "error",
              "kernel": "opencascade_cots_catalog",
              "action": act,
              "batch_index": idx_i,
              "query": item_label,
              "timed_out": True,
              "error_code": "cots_batch_item_timeout",
              "error": (
                  f"COTS batch item [{idx_i}] ({item_label!r}) exceeded the"
                  f" shared {eff_batch_budget_s:.1f}s batch budget."
              ),
          })
        else:
          try:
            results.append(fut.result())
          except Exception as item_exc:  # pylint: disable=broad-exception-caught
            results.append({
                "status": "error",
                "kernel": "opencascade_cots_catalog",
                "action": act,
                "batch_index": idx_i,
                "error": f"COTS batch item [{idx_i}] failed: {item_exc}",
            })
    finally:
      batch_cancel_ev.set()
      pool.shutdown(wait=all_done, cancel_futures=True)

    ok_cnt = sum(1 for r in results if r.get("status") == "ok")
    setup_cnt = sum(1 for r in results if r.get("status") == "needs_setup")
    err_cnt = sum(1 for r in results if r.get("status") == "error")
    nf_cnt = sum(1 for r in results if r.get("status") == "not_found")
    cache_cnt = sum(1 for r in results if r.get("cache_hit"))
    all_not_found = (
        ok_cnt == 0 and setup_cnt == 0 and err_cnt == 0 and nf_cnt > 0
    )
    all_failed = ok_cnt == 0 and setup_cnt == 0 and err_cnt > 0
    needs_setup_hit = setup_cnt > 0 or any(
        r.get("error_code") == "needs_setup" or r.get("needs_setup")
        for r in results
    )
    geom_skipped_hit = any(
        r.get("geometry_skipped_reason") == "build123d_not_installed"
        for r in results
    )
    if setup_cnt > 0:
      batch_status = "needs_setup"
    elif all_not_found:
      batch_status = "not_found"
    elif all_failed:
      batch_status = "error"
    else:
      batch_status = "ok"
    out: dict[str, Any] = {
        "status": batch_status,
        "kernel": "opencascade_cots_catalog",
        "action": act,
        "batch_count": n_items,
        "succeeded_count": ok_cnt,
        "needs_setup_count": setup_cnt,
        "failed_count": err_cnt,
        "not_found_count": nf_cnt,
        "cache_hit_count": cache_cnt,
        "results": results,
    }
    if needs_setup_hit:
      out["needs_setup"] = True
      out["missing_module"] = "build123d"
      out["remediation"] = _COTS_SETUP_REMEDIATION
    if geom_skipped_hit:
      out["geometry_skipped_reason"] = "build123d_not_installed"
    if setup_cnt > 0:
      out["error_code"] = "needs_setup"
      if ok_cnt == 0:
        out["error"] = (
            f"All {n_items} COTS batch items skipped 3D geometry because"
            " 'build123d' is not installed (verified catalog metadata/mating"
            " specs are included in `results` where matched). Run"
            f" {_COTS_SETUP_REMEDIATION} and retry for 3D STEP/STL export."
        )
      else:
        out["error"] = (
            f"{setup_cnt} of {n_items} COTS batch items skipped required 3D"
            " geometry because 'build123d' is not installed (verified catalog"
            " metadata/mating specs are included in `results`). Run"
            f" {_COTS_SETUP_REMEDIATION} and retry for 3D STEP/STL export."
        )
    elif all_not_found:
      out["message"] = (
          f"None of the {n_items} COTS batch items matched verified catalog"
          f" parts (not_found_count={nf_cnt})."
      )
    elif all_failed:
      out["error_code"] = "cots_batch_all_failed"
      out["error"] = (
          f"All {n_items} COTS batch items failed "
          f"(failed_count={err_cnt}, not_found_count={nf_cnt})."
      )
    return out

  def _batch_timeout_error(stage_note: str) -> dict[str, Any]:
    return {
        "status": "error",
        "tool": "cots_search_and_fetch_part",
        "kernel": "opencascade_cots_catalog",
        "action": act,
        "query": query,
        "timed_out": True,
        "error_code": "cots_batch_item_timeout",
        "error": f"COTS batch budget exhausted {stage_note} for {query!r}.",
    }

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("before starting item")

  params_override: dict[str, Any] = {}
  if parameters_json and parameters_json.strip():
    try:
      parsed_p = json.loads(parameters_json)
      if isinstance(parsed_p, Mapping):
        params_override = dict(parsed_p)
    except ValueError:
      pass

  work_dir = os.path.abspath(output_dir.strip() or session.scratch_dir)
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("before preparing workspace")
  os.makedirs(work_dir, exist_ok=True)

  # Pillar 4: Explicit local STEP/STL & datasheet PDF ingest
  eff_local_step = (
      local_step_path.strip()
      or str(params_override.get("local_step_path") or "").strip()
  )
  eff_local_pdf = (
      local_datasheet_path.strip()
      or str(params_override.get("local_datasheet_path") or "").strip()
  )
  if (
      act in ("ingest_local", "ingest")
      or catalog.strip().lower() == "local_ingest"
      or eff_local_step
      or eff_local_pdf
  ):
    return _execute_local_cots_ingest(
        session=session,
        query=query,
        part_number=part_number,
        work_dir=work_dir,
        local_step_path=eff_local_step,
        local_datasheet_path=eff_local_pdf,
        render_preview=render_preview,
        timeout_s=timeout_s,
        batch_deadline_monotonic=batch_deadline_monotonic,
        batch_cancel_ev=batch_cancel_ev,
        parse_stl_triangles_and_metrology=parse_stl_triangles_and_metrology,
        render_multiview_triangles_png=render_multiview_triangles_png,
    )

  cache_root = _resolve_cots_cache_root()
  cache_entry_dir = ""
  if cache_root and act not in ("search",):
    cache_key = _compute_cots_cache_key(
        query=query,
        catalog=catalog,
        part_number=part_number,
        params_override=params_override,
        export_formats=export_formats,
        render_preview=render_preview,
    )
    cache_entry_dir = os.path.join(cache_root, cache_key)
    restored = _try_restore_cots_from_cache(
        cache_entry_dir=cache_entry_dir,
        session=session,
        act=act,
        query=query,
        work_dir=work_dir,
        slug_override="",
        render_preview=render_preview,
        slug_suffix=slug_suffix,
        batch_deadline_monotonic=batch_deadline_monotonic,
        batch_cancel_ev=batch_cancel_ev,
    )
    if restored is not None:
      return restored
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return _batch_timeout_error("during cache lookup")

  eff_remote_deadline = remote_deadline_monotonic
  if batch_deadline_monotonic is not None:
    eff_remote_deadline = (
        min(eff_remote_deadline, batch_deadline_monotonic)
        if eff_remote_deadline is not None
        else batch_deadline_monotonic
    )
  spec = _parse_cots_query_spec(
      query=query,
      catalog=catalog,
      part_number=part_number,
      params_override=params_override,
      remote_deadline_monotonic=eff_remote_deadline,
      cancel_event=batch_cancel_ev,
  )
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("during catalog lookup")

  def _not_found_response(
      searched: Sequence[str] = (),
      *,
      message_override: str = "",
      package_assumed_fallback: bool = False,
  ) -> dict[str, Any]:
    raw_scopes = list(searched or spec.get("searched_scopes") or [catalog])
    dedup_scopes = list(dict.fromkeys(str(s) for s in raw_scopes if str(s)))
    ecad_catalogs = frozenset({
        "digikey",
        "mouser",
        "nexar_octopart",
        "octopart",
        "nexar",
        "kicad_3d",
        "local_libraries",
        "adafruit",
        "sparkfun",
    })
    is_ecad = (
        spec.get("kind") == "ecad_component"
        or str(catalog or "").strip().lower() in ecad_catalogs
        or any(str(s).strip().lower() in ecad_catalogs for s in dedup_scopes)
    )
    official_urls = _build_official_distributor_search_urls(
        query=query, part_number=part_number, catalog=catalog
    )
    if is_ecad:
      guidance = [
          (
              "Pillar 1: Retry `cots_search_and_fetch_part` with"
              ' `catalog="auto"` or `catalog="kicad_3d"` /'
              ' `catalog="local_libraries"` plus an explicit JEDEC package hint'
              " (e.g. `SOIC-8`, `QFN-24`, `0603`) to synthesize a parametric"
              " JEDEC 3D STEP + KiCad footprint."
          ),
          (
              "Pillar 2: Configure official DigiKey API v4 (`DIGIKEY_CLIENT_ID`"
              "/`DIGIKEY_CLIENT_SECRET`), Mouser API (`MOUSER_API_KEY`), or"
              " Nexar/Octopart API (`NEXAR_CLIENT_ID`/`NEXAR_CLIENT_SECRET`)"
              " via `gemcad_service_connectors` or env vars."
          ),
          (
              "Pillar 3 & 4: Open an official distributor/manufacturer URL in"
              " your browser (never scrape or bypass CAPTCHAs), download the"
              " vendor STEP/PDF, and ingest it with"
              ' `cots_search_and_fetch_part(action="ingest_local",'
              " local_step_path=..., local_datasheet_path=...)`."
          ),
      ]
    else:
      guidance = [
          (
              "Pillar 1: Check built-in `maker_cots` robotics/maker parts or"
              " standard ISO/DIN/ASME hardware (`bd_warehouse` screws,"
              " bearings, retaining rings, gears, O-rings, T-slot rails)."
          ),
          (
              "Pillar 3 & 4: For proprietary mechanical modules (strain-wave"
              " gearsets, crossed-roller bearings, frameless motors), download"
              " the official manufacturer STEP/PDF in your browser (never"
              " scrape or bypass CAPTCHAs) and call"
              ' `cots_search_and_fetch_part(action="ingest_local",'
              " local_step_path=..., local_datasheet_path=...)`."
          ),
      ]
    resp: dict[str, Any] = {
        "status": "not_found",
        "kernel": "opencascade_cots_catalog",
        "action": act,
        "query": query,
        "catalog": catalog,
        "searched_scopes": dedup_scopes,
        "candidate_count": 0,
        "candidates": [],
        "official_distributor_search_urls": official_urls,
        "no_scraping_policy": (
            "GemCAD does not scrape third-party distributor websites or bypass"
            " logins/CAPTCHAs. Use official APIs or download vendor CAD/PDFs"
            " and pass them to `action='ingest_local'`."
        ),
        "message": (
            message_override
            or (
                f"No verified match found for {query or part_number!r} in"
                f" catalog {catalog!r}."
            )
        ),
        "last_resort_sourcing_guidance": guidance,
    }
    if package_assumed_fallback:
      resp["package_assumed_fallback"] = True
    return resp

  if spec.get("kind") == "not_found":
    return _not_found_response()
  if spec.get("kind") == "unsupported_metric_size":
    return {
        "status": "error",
        "kernel": "opencascade_cots_catalog",
        "action": act,
        "query": query,
        "catalog": spec.get("catalog", catalog),
        "error_code": spec.get("error_code", "unsupported_metric_thread_size"),
        "requested_metric_size": spec.get("requested_metric_size", ""),
        "supported_metric_sizes": spec.get("supported_metric_sizes", []),
        "error": spec.get("error", "Unsupported metric fastener thread size."),
    }

  slug_base = (
      re.sub(
          r"[^a-zA-Z0-9_-]+",
          "_",
          f"cots_{spec.get('catalog', 'part')}_{spec.get('part_number', 'item')}",
      )
      .strip("_")
      .lower()[:56]
  )
  slug = f"{slug_base}{slug_suffix}" if slug_suffix else slug_base

  needs_3d = _cots_requests_3d_geometry(export_formats, require_3d_geometry)
  needs_footprint = _cots_requests_footprint(export_formats, needs_3d=needs_3d)

  # Handle ECAD Pillar 2 official API enrichment + Pillar 1 JEDEC parametric
  # fallback.
  ecad_live_info: dict[str, Any] = {}
  cots_warnings: list[str] = []
  package_assumed_fallback = False
  if spec.get("kind") == "ecad_component":
    ecad_live_info = _enrich_ecad_via_official_api(
        spec,
        work_dir,
        slug,
        fetch_footprint=needs_footprint,
        batch_deadline_monotonic=batch_deadline_monotonic,
        batch_cancel_ev=batch_cancel_ev,
    )
    if ecad_live_info.get("aborted") or _cots_batch_is_aborted(
        batch_cancel_ev, batch_deadline_monotonic
    ):
      return _batch_timeout_error("during official API enrichment")
    if ecad_live_info.get("found"):
      jedec_pkg = _infer_ecad_jedec_package_spec(
          f"{ecad_live_info.get('mpn', '')} {query} {part_number}",
          pkg_hint=str(ecad_live_info.get("package") or ""),
          params_override=params_override,
      )
      package_assumed_fallback = bool(
          jedec_pkg.get("package_assumed_fallback", False)
      ) and (needs_3d or needs_footprint)
      if package_assumed_fallback:
        cots_warnings.append(
            "Official API response had no recognizable JEDEC package string and"
            " query did not specify one; fell back to generic SOIC-8 envelope."
            " Pass an explicit `package` hint (e.g. `QFN-48`, `DFN-8`,"
            " `LQFP-48`) for accurate footprints."
        )
      spec["jedec_package"] = jedec_pkg
      spec["part_number"] = ecad_live_info.get("part_number") or spec.get(
          "part_number"
      )
      spec["mpn"] = ecad_live_info.get("mpn") or spec.get("mpn")
      spec["manufacturer"] = ecad_live_info.get("manufacturer") or spec.get(
          "manufacturer"
      )
      spec["title"] = (
          f"{spec['manufacturer']} {spec['mpn']} ({ecad_live_info['package']})"
      )
      spec["specs"] = {
          **(ecad_live_info.get("detail_specs") or {}),
          "mpn": spec["mpn"],
          "package": ecad_live_info["package"],
          "package_family": jedec_pkg["package_family"],
          "pin_count": jedec_pkg["pin_count"],
          "pad_pitch_mm": jedec_pkg["pad_pitch_mm"],
          "body_size_lxwxh_mm": jedec_pkg["body_size_lxwxh_mm"],
      }
      fp_meta = ecad_live_info.get("footprint") or {}
      spec["mating_specs"] = {
          "package_family": jedec_pkg["package_family"],
          "package_code": jedec_pkg["package_code"],
          "pin_count": jedec_pkg["pin_count"],
          "pad_pitch_mm": jedec_pkg["pad_pitch_mm"],
          "body_size_lxwxh_mm": jedec_pkg["body_size_lxwxh_mm"],
          "pcb_footprint_name": fp_meta.get("footprint_name", ""),
          "pad_count": fp_meta.get("pad_count") or jedec_pkg["pin_count"],
          "courtyard_size_mm": (
              fp_meta.get("courtyard_size_mm") or jedec_pkg["courtyard_size_mm"]
          ),
          "kicad_mod_path": fp_meta.get("kicad_mod_path", ""),
          "attribution": fp_meta.get("attribution", ""),
          **(
              {"exposed_thermal_pad_mm": jedec_pkg["exposed_thermal_pad_mm"]}
              if "exposed_thermal_pad_mm" in jedec_pkg
              else {}
          ),
      }
    else:
      # Pillar 1 offline/standard JEDEC parametric synthesis ONLY when a real
      # package family was explicitly identified (never fabricate SOIC-8 for
      # unknown queries).
      jedec_pkg = dict(
          spec.get("jedec_package")
          or _infer_ecad_jedec_package_spec(
              f"{query} {part_number}", params_override=params_override
          )
      )
      package_assumed_fallback = bool(
          jedec_pkg.get("package_assumed_fallback", False)
      )
      if package_assumed_fallback:
        searched_list = [
            spec.get("catalog") or catalog,
            *list(ecad_live_info.get("queried_providers") or []),
            "local_libraries",
        ]
        return _not_found_response(
            searched=searched_list,
            message_override=(
                "No official API match was configured/found for"
                f" {query or part_number!r} and no explicit JEDEC package"
                " (e.g. `QFN-48`, `DFN8`, `SOIC-8`, `LQFP-48`, `0402`) was"
                " specified; refusing to fabricate a generic SOIC-8 model."
                " Specify an explicit package, configure DigiKey/Mouser/Nexar"
                " API credentials, or ingest a vendor STEP/PDF via"
                ' `action="ingest_local"`.'
            ),
            package_assumed_fallback=True,
        )
      spec["jedec_package"] = jedec_pkg
      if act != "search" and needs_footprint:
        if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
          return _batch_timeout_error("before footprint synthesis")
        fallback_mod_path = os.path.join(work_dir, f"{slug}.kicad_mod")
        fallback_step_path = os.path.join(work_dir, f"{slug}.step")
        fp_meta = _synthesize_jedec_kicad_mod(
            jedec_pkg,
            footprint_name=jedec_pkg["package_code"],
            part_id=str(spec.get("part_number") or ""),
            mpn=str(spec.get("mpn") or ""),
            step_path=fallback_step_path,
            output_kicad_mod_path=fallback_mod_path,
        )
        ecad_live_info = {"footprint": fp_meta, "candidates": []}
        spec["mating_specs"] = {
            **dict(spec.get("mating_specs") or {}),
            "pcb_footprint_name": fp_meta.get("footprint_name", ""),
            "pad_count": fp_meta.get("pad_count", jedec_pkg["pin_count"]),
            "courtyard_size_mm": fp_meta.get(
                "courtyard_size_mm", jedec_pkg["courtyard_size_mm"]
            ),
            "kicad_mod_path": fp_meta.get("kicad_mod_path", ""),
            "attribution": fp_meta.get("attribution", ""),
        }

  # Build candidate list for search results
  primary_candidate = {
      "catalog": spec.get("catalog"),
      "part_number": spec.get("part_number"),
      "mpn": spec.get("mpn"),
      "title": spec.get("title"),
      "manufacturer": spec.get("manufacturer"),
      "category": spec.get("category"),
      "specs": spec.get("specs", {}),
      "mating_and_integration_specs": spec.get("mating_specs", {}),
  }
  candidates = [primary_candidate]
  for extra_r in spec.get("remote_candidates") or []:
    if (
        extra_r.get("mpn") != primary_candidate["mpn"]
        or extra_r.get("title") != primary_candidate["title"]
    ):
      candidates.append({
          "catalog": extra_r.get("catalog"),
          "part_number": extra_r.get("part_number"),
          "mpn": extra_r.get("mpn"),
          "title": extra_r.get("title"),
          "manufacturer": extra_r.get("manufacturer"),
          "category": extra_r.get("category"),
          "specs": extra_r.get("specs", {}),
          "mating_and_integration_specs": extra_r.get("mating_specs", {}),
      })
  for extra_c in ecad_live_info.get("candidates") or []:
    if extra_c.get("part_number") != primary_candidate["part_number"]:
      candidates.append(extra_c)

  if act == "search":
    return {
        "status": "ok",
        "action": "search",
        "query": query,
        "catalog": spec.get("catalog"),
        "candidate_count": len(candidates),
        "candidates": candidates,
        "official_distributor_search_urls": (
            _build_official_distributor_search_urls(
                query=query,
                part_number=part_number,
                catalog=str(spec.get("catalog") or catalog),
            )
        ),
    }

  # Step A: Obtain or generate 3D .STEP and .STL
  step_path = os.path.join(work_dir, f"{slug}.step")
  stl_path = os.path.join(work_dir, f"{slug}.stl")
  if spec.get("kind") == "maker_cots":
    cad_source_mode = "maker_cots_parametric_brep"
  elif spec.get("kind") == "ecad_component":
    cad_source_mode = "parametric_jedec_ecad_brep"
  else:
    cad_source_mode = "parametric_brep_bd_warehouse"
  remote_downloaded = False

  if spec.get("kind") == "local_cad_library" and spec.get("local_cad_path"):
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return _batch_timeout_error("before copying local library CAD")
    src_local = str(spec["local_cad_path"])
    l_fmt = str(spec.get("local_format") or "").lower()
    if os.path.isfile(src_local):
      if l_fmt in ("step", "stp"):
        shutil.copy2(src_local, step_path)
        cad_source_mode = "local_library_step_copy"
        remote_downloaded = True
      elif l_fmt == "stl":
        shutil.copy2(src_local, stl_path)
        cad_source_mode = "local_library_stl_copy"
        remote_downloaded = True
  elif spec.get("kind") == "remote_step_repo" and spec.get("remote_step_url"):
    r_url = str(spec["remote_step_url"])
    r_fmt = str(spec.get("remote_format") or "").lower()
    dl_timeout_s = _cots_clamp_timeout(
        15.0, batch_cancel_ev, batch_deadline_monotonic
    )
    if dl_timeout_s is None:
      return _batch_timeout_error("before remote CAD download")
    try:
      req_r = urllib.request.Request(
          r_url,
          headers={"User-Agent": "GemCAD-COTS/1.0"},
      )
      with urllib.request.urlopen(req_r, timeout=dl_timeout_s) as r_resp:
        r_bytes = r_resp.read()
      if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
        return _batch_timeout_error("during remote CAD download")
      if b"ISO-10303-21" in r_bytes[:512]:
        pathlib.Path(step_path).write_bytes(r_bytes)
        cad_source_mode = f"{spec['catalog']}_repository_step_download"
        remote_downloaded = True
      elif (r_fmt == "stl" or r_url.lower().endswith(".stl")) and len(
          r_bytes
      ) > 84:
        pathlib.Path(stl_path).write_bytes(r_bytes)
        cad_source_mode = f"{spec['catalog']}_repository_stl_download"
        remote_downloaded = True
    except Exception:
      pass
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("after remote CAD fetch")
  if spec.get("kind") == "remote_step_repo" and not remote_downloaded:
    return {
        "status": "error",
        "tool": "cots_search_and_fetch_part",
        "query": query,
        "catalog": spec.get("catalog"),
        "remote_url": spec.get("remote_step_url"),
        "error": (
            "Failed to download 3D CAD asset from matched public repository"
            " URL."
        ),
    }

  # Run OpenCASCADE B-Rep build/verification in the isolated CAD venv when
  # 3D geometry is requested.
  if prechecked_build123d_py is not None:
    py_bin = prechecked_build123d_py
  elif needs_3d:
    # pylint: disable=protected-access
    py_bin = session._find_python_with_module("build123d")
    # pylint: enable=protected-access
  else:
    py_bin = ""
  if not needs_3d or not py_bin:
    eff_step_fallback = (
        step_path
        if (os.path.isfile(step_path) and os.path.getsize(step_path) > 128)
        else ""
    )
    eff_stl_fallback = (
        stl_path
        if (os.path.isfile(stl_path) and os.path.getsize(stl_path) > 84)
        else ""
    )
    has_remote_cad = bool(
        remote_downloaded and (eff_step_fallback or eff_stl_fallback)
    )
    is_spec_only_ok = (not needs_3d) or has_remote_cad
    if not needs_3d:
      skip_reason = "not_requested"
      cad_note = "3D STEP/STL Build: not requested (`export_formats`)."
    elif has_remote_cad:
      skip_reason = "remote_cad_downloaded"
      cad_note = "3D CAD: downloaded vendor/repository STEP/STL."
    else:
      skip_reason = "build123d_not_installed"
      cad_note = (
          "3D STEP/STL Build: skipped (build123d not installed — run"
          f" {_COTS_SETUP_REMEDIATION})"
      )
    fallback_warnings = list(cots_warnings)
    if not is_spec_only_ok:
      fallback_warnings.append(
          "3D STEP/STL geometry generation was skipped because 'build123d' is"
          " not installed; verified catalog specifications, mating callouts,"
          " and datasheet/footprint metadata are returned. Run"
          f" {_COTS_SETUP_REMEDIATION} for 3D STEP/STL export."
      )
    eff_cad_source_mode = (
        cad_source_mode if has_remote_cad else "catalog_metadata_only"
    )
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return _batch_timeout_error("before writing datasheet metadata")
    fallback_payload = _write_cots_datasheets_and_payload(
        work_dir=work_dir,
        slug=slug,
        spec=spec,
        ecad_live_info=ecad_live_info,
        cad_source_mode=eff_cad_source_mode,
        act=act,
        query=query,
        step_path=eff_step_fallback,
        stl_path=eff_stl_fallback,
        package_assumed_fallback=package_assumed_fallback,
        candidates=candidates,
        warnings=fallback_warnings,
        cad_note=cad_note,
        skip_reason=skip_reason,
        status="ok" if is_spec_only_ok else "needs_setup",
        needs_setup=not is_spec_only_ok,
        tool_name="cots_search_and_fetch_part",
    )
    if not is_spec_only_ok:
      fallback_payload["missing_module"] = "build123d"
      fallback_payload["remediation"] = _COTS_SETUP_REMEDIATION
      fallback_payload["error_code"] = "needs_setup"
      fallback_payload["error"] = (
          "Python package 'build123d' is not installed in any discovered "
          "GemCAD Python environment, so COTS parametric 3D STEP/STL "
          "geometry was skipped (verified catalog specifications and "
          "`mating_and_integration_specs` are returned in this payload). Run "
          f"{_COTS_SETUP_REMEDIATION} once to install build123d + "
          "bd_warehouse, then retry."
      )
    return fallback_payload
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("before geometry build")
  call_uid = uuid.uuid4().hex[:10]
  brep_json_path = os.path.join(work_dir, f"{slug}_brep_meta_{call_uid}.json")
  spec_json_path = os.path.join(work_dir, f"{slug}_spec_input_{call_uid}.json")
  pathlib.Path(spec_json_path).write_text(
      json.dumps(spec, indent=2), encoding="utf-8"
  )

  builder_py = os.path.join(work_dir, f"_cots_build_{slug}_{call_uid}.py")
  builder_code = textwrap.dedent(f"""\
      import json
      import math
      import os
      from build123d import (
          Align,
          Axis,
          Box,
          BuildPart,
          Compound,
          Cylinder,
          HexLocations,
          Locations,
          Mode,
          Part,
          Plane,
          Pos,
          RegularPolygon,
          Sphere,
          chamfer,
          export_step,
          export_stl,
          extrude,
          import_step,
      )

      spec_path = {spec_json_path!r}
      step_path = {step_path!r}
      stl_path = {stl_path!r}
      brep_json_path = {brep_json_path!r}

      with open(spec_path, "r", encoding="utf-8") as fh:
        spec = json.load(fh)

      def _build_jedec_ecad_shape(spec_dict):
        jp = dict(spec_dict.get("jedec_package") or {{}})
        fam = str(jp.get("package_family") or "GENERIC_IC").upper()
        pin_count = max(2, int(jp.get("pin_count") or 8))
        pitch = max(0.2, float(jp.get("pad_pitch_mm") or 1.27))
        bl = max(0.4, float(jp.get("body_l_mm") or 4.9))
        bw = max(0.25, float(jp.get("body_w_mm") or 3.9))
        bh = max(0.2, float(jp.get("body_h_mm") or 1.5))
        align_min_z = (Align.CENTER, Align.CENTER, Align.MIN)
        solids = []

        def _molded_ic_body(bx, by, bz, z0):
          with BuildPart() as bp_body:
            with Locations((0.0, 0.0, z0)):
              Box(bx, by, bz, align=align_min_z)
            r_mark = max(0.08, min(bx, by) * 0.07)
            with Locations((-bx * 0.34, by * 0.34, z0 + bz - 0.06)):
              Cylinder(radius=r_mark, height=0.12, align=align_min_z, mode=Mode.SUBTRACT)
          try:
            vert_edges = bp_body.part.edges().filter_by(Axis.Z)
            pin1_edge = min(vert_edges, key=lambda e: e.center().X - e.center().Y)
            ch_d = min(0.25, min(bx, by) * 0.08)
            if ch_d >= 0.04:
              return chamfer(pin1_edge, length=ch_d)
          except Exception:
            pass
          return bp_body.part

        def _gull_wing_along_y(x_pos, y_sign, body_half_y, span_half_y, lw, z_exit):
          lt = min(0.18, max(0.08, bh * 0.14))
          foot_l = max(0.32, (span_half_y - body_half_y) * 0.55)
          leg_y = body_half_y + max(0.10, (span_half_y - body_half_y - foot_l) * 0.5)
          sh_len = abs(leg_y - body_half_y) + lt + 0.06
          sh_yc = y_sign * (body_half_y + (abs(leg_y - body_half_y)) * 0.5)
          ft_yc = y_sign * (span_half_y - foot_l * 0.5)
          return [
              Pos(x_pos, sh_yc, z_exit) * Box(lw, sh_len, lt, align=align_min_z),
              Pos(x_pos, y_sign * leg_y, 0.0) * Box(lw, lt, z_exit + lt, align=align_min_z),
              Pos(x_pos, ft_yc, 0.0) * Box(lw, foot_l, lt, align=align_min_z),
          ]

        def _gull_wing_along_x(y_pos, x_sign, body_half_x, span_half_x, lw, z_exit):
          lt = min(0.18, max(0.08, bh * 0.14))
          foot_l = max(0.32, (span_half_x - body_half_x) * 0.55)
          leg_x = body_half_x + max(0.10, (span_half_x - body_half_x - foot_l) * 0.5)
          sh_len = abs(leg_x - body_half_x) + lt + 0.06
          sh_xc = x_sign * (body_half_x + (abs(leg_x - body_half_x)) * 0.5)
          ft_xc = x_sign * (span_half_x - foot_l * 0.5)
          return [
              Pos(sh_xc, y_pos, z_exit) * Box(sh_len, lw, lt, align=align_min_z),
              Pos(x_sign * leg_x, y_pos, 0.0) * Box(lt, lw, z_exit + lt, align=align_min_z),
              Pos(ft_xc, y_pos, 0.0) * Box(foot_l, lw, lt, align=align_min_z),
          ]

        if fam == "CHIP_PASSIVE":
          ec = min(bl * 0.35, max(0.12, float(jp.get("endcap_len_mm") or bl * 0.22)))
          core_l = max(0.1, bl - 2.0 * ec * 0.85)
          solids.append(Pos(0.0, 0.0, 0.02) * Box(core_l, bw * 0.94, max(0.15, bh - 0.04), align=align_min_z))
          solids.append(Pos(-(bl - ec) * 0.5, 0.0, 0.0) * Box(ec, bw, bh, align=align_min_z))
          solids.append(Pos((bl - ec) * 0.5, 0.0, 0.0) * Box(ec, bw, bh, align=align_min_z))
        elif fam == "SMD_INDUCTOR":
          pad_l = min(bl * 0.35, max(0.6, float(jp.get("pad_len_mm") or bl * 0.25)))
          pad_w = min(bw * 0.92, max(0.8, float(jp.get("pad_width_mm") or bw * 0.8)))
          with BuildPart() as bp_ind:
            with Locations((0.0, 0.0, 0.06)):
              Box(bl, bw, max(0.4, bh - 0.06), align=align_min_z)
          try:
            ch_i = min(0.35, min(bl, bw) * 0.08)
            shield_part = chamfer(bp_ind.part.edges().filter_by(Axis.Z), length=ch_i)
          except Exception:
            shield_part = bp_ind.part
          solids.append(shield_part)
          solids.append(Pos(-(bl - pad_l) * 0.5, 0.0, 0.0) * Box(pad_l, pad_w, 0.14, align=align_min_z))
          solids.append(Pos((bl - pad_l) * 0.5, 0.0, 0.0) * Box(pad_l, pad_w, 0.14, align=align_min_z))
        elif fam == "BGA":
          grid_n = max(2, int(jp.get("grid_n") or math.ceil(math.sqrt(pin_count))))
          ball_d = max(0.16, float(jp.get("ball_diam_mm") or min(pitch * 0.55, 0.45)))
          ball_r = ball_d * 0.5
          z_sub = ball_d * 0.82
          solids.append(_molded_ic_body(bl, bw, max(0.25, bh - z_sub * 0.5), z_sub))
          placed = 0
          for r in range(grid_n):
            for c in range(grid_n):
              if placed >= pin_count:
                break
              bx_c = (c - (grid_n - 1) * 0.5) * pitch
              by_c = (r - (grid_n - 1) * 0.5) * pitch
              solids.append(Pos(bx_c, by_c, ball_r) * Sphere(radius=ball_r))
              placed += 1
        elif fam in ("QFN", "DFN"):
          sides = int(jp.get("sides") or (2 if fam == "DFN" else 4))
          pps = max(1, pin_count // sides)
          plen = max(0.25, float(jp.get("pad_len_mm") or 0.45))
          pwid = max(0.15, float(jp.get("pad_width_mm") or min(0.28, pitch * 0.52)))
          pad_t = 0.05
          # Place molded body flush above the pad thickness (`z0 = pad_t`) so
          # perimeter and exposed thermal pads never Z-intersect the package body.
          solids.append(_molded_ic_body(bl, bw, max(0.25, bh - pad_t), pad_t))
          ep = jp.get("exposed_thermal_pad_mm") or [bl * 0.52, bw * 0.52]
          ep_l_clamped = max(0.2, min(float(ep[0]), bl - 2.0 * plen - 0.25))
          ep_w_clamped = max(0.2, min(float(ep[1]), bw - 2.0 * plen - 0.25))
          solids.append(Pos(0.0, 0.0, 0.0) * Box(ep_l_clamped, ep_w_clamped, pad_t, align=align_min_z))
          for i in range(pps):
            off = (i - (pps - 1) * 0.5) * pitch
            solids.append(Pos(off, -(bw - plen) * 0.5, 0.0) * Box(pwid, plen, pad_t, align=align_min_z))
            solids.append(Pos(off, (bw - plen) * 0.5, 0.0) * Box(pwid, plen, pad_t, align=align_min_z))
            if sides == 4:
              solids.append(Pos(-(bl - plen) * 0.5, off, 0.0) * Box(plen, pwid, pad_t, align=align_min_z))
              solids.append(Pos((bl - plen) * 0.5, off, 0.0) * Box(plen, pwid, pad_t, align=align_min_z))
        elif fam == "SOT-223":
          standoff = 0.08
          solids.append(_molded_ic_body(bl, bw, bh - standoff, standoff))
          span_hy = float(jp.get("span_y_mm") or 7.0) * 0.5
          z_ex = standoff + (bh - standoff) * 0.42
          for i in range(3):
            solids.extend(_gull_wing_along_y((i - 1) * pitch, -1.0, bw * 0.5, span_hy, 0.72, z_ex))
          solids.extend(_gull_wing_along_y(0.0, 1.0, bw * 0.5, span_hy, 3.0, z_ex))
        elif fam == "SOT-23":
          standoff = 0.08
          solids.append(_molded_ic_body(bl, bw, bh - standoff, standoff))
          span_hy = float(jp.get("span_y_mm") or 2.8) * 0.5
          z_ex = standoff + (bh - standoff) * 0.45
          lw = 0.38
          if pin_count == 3:
            solids.extend(_gull_wing_along_y(-pitch, -1.0, bw * 0.5, span_hy, lw, z_ex))
            solids.extend(_gull_wing_along_y(pitch, -1.0, bw * 0.5, span_hy, lw, z_ex))
            solids.extend(_gull_wing_along_y(0.0, 1.0, bw * 0.5, span_hy, lw, z_ex))
          elif pin_count == 5:
            for i in range(3):
              solids.extend(_gull_wing_along_y((i - 1) * pitch, -1.0, bw * 0.5, span_hy, lw, z_ex))
            solids.extend(_gull_wing_along_y(-pitch, 1.0, bw * 0.5, span_hy, lw, z_ex))
            solids.extend(_gull_wing_along_y(pitch, 1.0, bw * 0.5, span_hy, lw, z_ex))
          else:
            for i in range(3):
              solids.extend(_gull_wing_along_y((i - 1) * pitch, -1.0, bw * 0.5, span_hy, lw, z_ex))
              solids.extend(_gull_wing_along_y((i - 1) * pitch, 1.0, bw * 0.5, span_hy, lw, z_ex))
        else:
          sides = int(jp.get("sides") or (4 if fam in ("LQFP", "TQFP", "QFP") else 2))
          pps = max(1, pin_count // sides)
          lw = max(0.16, float(jp.get("lead_width_mm") or min(0.4, pitch * 0.45)))
          standoff = 0.12
          body_net_h = max(0.4, bh - standoff)
          solids.append(_molded_ic_body(bl, bw, body_net_h, standoff))
          z_ex = standoff + body_net_h * 0.45
          span_hx = float(jp.get("span_x_mm") or (bl + 2.0)) * 0.5
          span_hy = float(jp.get("span_y_mm") or (bw + 2.0)) * 0.5
          for i in range(pps):
            off = (i - (pps - 1) * 0.5) * pitch
            solids.extend(_gull_wing_along_y(off, -1.0, bw * 0.5, span_hy, lw, z_ex))
            solids.extend(_gull_wing_along_y(off, 1.0, bw * 0.5, span_hy, lw, z_ex))
            if sides == 4:
              solids.extend(_gull_wing_along_x(off, -1.0, bl * 0.5, span_hx, lw, z_ex))
              solids.extend(_gull_wing_along_x(off, 1.0, bl * 0.5, span_hx, lw, z_ex))

        return Compound(children=solids)

      shape = None
      if os.path.isfile(step_path) and os.path.getsize(step_path) > 128:
        try:
          shape = import_step(step_path)
        except Exception:
          shape = None

      def _fuse_fastener_solids(shp):
        try:
          f_solids = list(shp.solids())
        except Exception:
          return shp
        if len(f_solids) <= 1:
          return shp
        fused = f_solids[0]
        for s_part in f_solids[1:]:
          try:
            cand = fused.fuse(s_part) if hasattr(fused, "fuse") else (fused + s_part)
            if cand is None or len(cand.solids()) < 1:
              return shp
            fused = cand
          except Exception:
            return shp
        try:
          if fused is not None and len(fused.solids()) == 1:
            return fused
        except Exception:
          pass
        return shp

      def _strip_degenerate_stl_faces(stl_file):
        try:
          import trimesh as _tm
          if not os.path.isfile(stl_file) or os.path.getsize(stl_file) <= 84:
            return
          _m = _tm.load_mesh(stl_file, process=False)
          if not getattr(_m, "is_watertight", True):
            _nondeg = _m.nondegenerate_faces()
            if hasattr(_nondeg, "all") and not _nondeg.all() and _nondeg.any():
              _m.update_faces(_nondeg)
              _m.remove_unreferenced_vertices()
              _m.export(stl_file)
        except Exception:
          pass

      def _build_parametric_iso15_bearing(spec_dict):
        d_id = max(2.0, float(spec_dict.get("id_mm", 8.0)))
        d_od = max(d_id + 4.0, float(spec_dict.get("od_mm", 22.0)))
        b_w = max(2.0, float(spec_dict.get("width_mm", 7.0)))
        radial_h = 0.5 * (d_od - d_id)
        ring_t = max(0.8, radial_h * 0.28)
        ir_od = d_id + 2.0 * ring_t
        or_id = d_od - 2.0 * ring_t
        pitch_r = 0.25 * (d_id + d_od)
        ball_r = max(0.5, min(0.32 * radial_h, 0.36 * b_w))
        ch_len = min(0.6, max(0.15, radial_h * 0.06, b_w * 0.05))
        align_c = (Align.CENTER, Align.CENTER, Align.CENTER)
        brg_solids = []

        with BuildPart() as bp_ir:
          Cylinder(radius=ir_od * 0.5, height=b_w, align=align_c)
          Cylinder(radius=d_id * 0.5, height=b_w + 1.0, align=align_c, mode=Mode.SUBTRACT)
          try:
            chamfer(bp_ir.edges(), length=ch_len)
          except Exception:
            pass
        brg_solids.append(bp_ir.part)

        with BuildPart() as bp_or:
          Cylinder(radius=d_od * 0.5, height=b_w, align=align_c)
          Cylinder(radius=or_id * 0.5, height=b_w + 1.0, align=align_c, mode=Mode.SUBTRACT)
          try:
            chamfer(bp_or.edges(), length=ch_len)
          except Exception:
            pass
        brg_solids.append(bp_or.part)

        n_balls = max(6, min(16, int(math.pi * pitch_r / max(ball_r * 1.45, 0.5))))
        for bi in range(n_balls):
          ang = 2.0 * math.pi * bi / n_balls
          bx = pitch_r * math.cos(ang)
          by = pitch_r * math.sin(ang)
          with BuildPart() as bp_ball:
            with Locations((bx, by, 0.0)):
              Sphere(radius=ball_r)
          brg_solids.append(bp_ball.part)

        seal_t_str = str(spec_dict.get("seal_type") or "open").upper()
        if seal_t_str in ("2RS", "ZZ", "RS", "2Z", "SEALED", "SHIELDED"):
          seal_thk = max(0.3, min(1.0, b_w * 0.08))
          seal_r_in = ir_od * 0.5 + 0.1
          seal_r_out = or_id * 0.5 - 0.05
          if seal_r_out > seal_r_in + 0.2:
            z_off = max(0.0, b_w * 0.5 - seal_thk * 0.65)
            for sgn in (-1.0, 1.0):
              with BuildPart() as bp_seal:
                with Locations((0.0, 0.0, sgn * z_off)):
                  Cylinder(radius=seal_r_out, height=seal_thk, align=align_c)
                  Cylinder(radius=seal_r_in, height=seal_thk + 0.5, align=align_c, mode=Mode.SUBTRACT)
              brg_solids.append(bp_seal.part)

        return Compound(children=brg_solids)

      def _build_parametric_tslot_extrusion(rail_size_str, length_val):
        dims = [float(v) for v in str(rail_size_str).lower().split("x") if v.strip()]
        w_mm = dims[0] if len(dims) >= 1 else 20.0
        h_mm = dims[1] if len(dims) >= 2 else w_mm
        l_mm = max(20.0, float(length_val))
        mod_mm = min(w_mm, h_mm)
        nx = max(1, int(round(w_mm / mod_mm)))
        ny = max(1, int(round(h_mm / mod_mm)))
        slot_w = max(3.0, min(10.0, mod_mm * 0.26))
        slot_d = max(3.0, min(12.0, mod_mm * 0.30))
        cav_w = slot_w * 1.8
        cav_d = slot_d * 0.55
        bore_r = max(1.6, mod_mm * 0.11)
        align_min_z = (Align.CENTER, Align.CENTER, Align.MIN)

        with BuildPart() as bp_ext:
          Box(w_mm, h_mm, l_mm, align=align_min_z)
          for ix in range(nx):
            cx = (ix - (nx - 1) * 0.5) * mod_mm
            for iy in range(ny):
              cy = (iy - (ny - 1) * 0.5) * mod_mm
              with Locations((cx, cy, 0.0)):
                Cylinder(radius=bore_r, height=l_mm + 1.0, align=align_min_z, mode=Mode.SUBTRACT)
            for sgn in (-1.0, 1.0):
              edge_y = sgn * (h_mm * 0.5)
              with Locations((cx, edge_y - sgn * (slot_d * 0.5), 0.0)):
                Box(slot_w, slot_d + 0.4, l_mm + 1.0, align=align_min_z, mode=Mode.SUBTRACT)
              with Locations((cx, edge_y - sgn * (slot_d - cav_d * 0.5), 0.0)):
                Box(cav_w, cav_d, l_mm + 1.0, align=align_min_z, mode=Mode.SUBTRACT)
          for iy in range(ny):
            cy = (iy - (ny - 1) * 0.5) * mod_mm
            for sgn in (-1.0, 1.0):
              edge_x = sgn * (w_mm * 0.5)
              with Locations((edge_x - sgn * (slot_d * 0.5), cy, 0.0)):
                Box(slot_d + 0.4, slot_w, l_mm + 1.0, align=align_min_z, mode=Mode.SUBTRACT)
              with Locations((edge_x - sgn * (slot_d - cav_d * 0.5), cy, 0.0)):
                Box(cav_d, cav_w, l_mm + 1.0, align=align_min_z, mode=Mode.SUBTRACT)
        return bp_ext.part

      def _build_parametric_screw_fallback(spec_dict):
        d_maj = max(1.6, float(spec_dict.get("major_diam_mm", 3.0)))
        ln = max(4.0, float(spec_dict.get("length_mm", 10.0)))
        st = str(spec_dict.get("head_style", "shcs")).lower()
        align_min_z = (Align.CENTER, Align.CENTER, Align.MIN)
        with BuildPart() as bp_sc:
          with Locations((0.0, 0.0, -ln)):
            Cylinder(radius=d_maj * 0.5, height=ln, align=align_min_z)
          if st == "hex":
            af = float(spec_dict.get("hex_head_af_mm", d_maj * 1.5))
            hh = float(spec_dict.get("hex_head_h_mm", d_maj * 0.65))
            with Locations((0.0, 0.0, 0.0)):
              RegularPolygon(radius=af / math.sqrt(3.0), side_count=6)
            extrude(amount=hh)
          else:
            hd = float(spec_dict.get("head_dia_mm", d_maj * 1.6))
            hh = float(spec_dict.get("head_h_mm", d_maj))
            with Locations((0.0, 0.0, 0.0)):
              Cylinder(radius=hd * 0.5, height=hh, align=align_min_z)
        return bp_sc.part

      if shape is None and os.path.isfile(stl_path) and os.path.getsize(stl_path) > 84:
        meta = {{"cad_format": "stl_mesh_only"}}
        with open(brep_json_path, "w", encoding="utf-8") as fh:
          json.dump(meta, fh, indent=2)
      elif shape is None:
        kind = spec.get("kind", "")
        if kind == "maker_cots":
          mc_ns = {{}}
          exec(compile(str(spec.get("maker_cots_script") or ""), "<maker_cots>", "exec"), mc_ns, mc_ns)
          shape = mc_ns.get("part")
        elif kind == "screw":
          sz = spec.get("bd_size", "M3-0.5")
          ln = float(spec.get("length_mm", 10.0))
          st = spec.get("head_style", "shcs")
          use_simple = True
          if spec.get("threaded") is True or spec.get("simple") is False:
            use_simple = False
          try:
            from bd_warehouse import fastener as _bd_fast
            if st == "bhcs":
              shape = _bd_fast.ButtonHeadScrew(size=sz, length=ln, fastener_type="iso7380", simple=use_simple)
            elif st == "fhcs":
              shape = _bd_fast.CounterSunkScrew(size=sz, length=ln, fastener_type="iso10642", simple=use_simple)
            elif st == "hex" and hasattr(_bd_fast, "HexHeadScrew"):
              shape = _bd_fast.HexHeadScrew(size=sz, length=ln, fastener_type="iso4017", simple=use_simple)
            elif st == "hex":
              shape = _build_parametric_screw_fallback(spec)
            else:
              shape = _bd_fast.SocketHeadCapScrew(size=sz, length=ln, fastener_type="iso4762", simple=use_simple)
          except Exception:
            shape = _build_parametric_screw_fallback(spec)
          shape = _fuse_fastener_solids(shape)
        elif kind == "heat_set_insert":
          try:
            from bd_warehouse.fastener import HeatSetNut
            shape = HeatSetNut(size=spec.get("bd_size", "M3-0.5-Standard"))
          except Exception:
            ins_l = float((spec.get("specs") or {{}}).get("installed_length_mm") or 4.7)
            ins_od = float((spec.get("mating_specs") or {{}}).get("mounting_hole_diameter_mm") or 4.0) + 0.6
            with BuildPart() as bp_ins:
              Cylinder(radius=ins_od * 0.5, height=ins_l, align=(Align.CENTER, Align.CENTER, Align.MIN))
              Cylinder(radius=ins_od * 0.28, height=ins_l + 1.0, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
            shape = bp_ins.part
          shape = _fuse_fastener_solids(shape)
        elif kind == "hex_standoff":
          af = float(spec.get("across_flats_mm", 5.5))
          ln = float(spec.get("length_mm", 10.0))
          bore_r = float(spec.get("bore_diam_mm", 2.5)) * 0.5
          circum_r = af / math.sqrt(3.0)
          with BuildPart() as bp:
            with Locations((0, 0, 0)):
              RegularPolygon(radius=circum_r, side_count=6)
            extrude(amount=ln)
            Cylinder(radius=bore_r, height=ln + 1.0, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
          shape = bp.part
        elif kind == "retaining_ring":
          from bd_warehouse import retaining_ring as bd_rr
          r_cls_name = spec.get("ring_class", "InternalSnapRing")
          r_cls = getattr(bd_rr, r_cls_name, bd_rr.InternalSnapRing)
          avail_sizes = list(r_cls.sizes())
          req_sz = str(spec.get("bd_size", "22"))
          if req_sz not in avail_sizes and avail_sizes:
            try:
              req_num = float(req_sz)
              req_sz = min(avail_sizes, key=lambda s: abs(float(s) - req_num))
            except Exception:
              req_sz = avail_sizes[0]
          shape = r_cls(size=req_sz)
        elif kind == "ball_bearing":
          req_sz = str(spec.get("bd_size", "M8-22-7"))
          b_cls_name = spec.get("bearing_class", "SingleRowDeepGrooveBallBearing")
          used_bd_warehouse = False
          try:
            from bd_warehouse import bearing as bd_brg
            b_cls = getattr(bd_brg, b_cls_name, bd_brg.SingleRowDeepGrooveBallBearing)
            avail_sizes = list(b_cls.sizes("SKT"))
            if req_sz in avail_sizes:
              shape = b_cls(size=req_sz, bearing_type="SKT")
              used_bd_warehouse = True
          except Exception:
            used_bd_warehouse = False
          if not used_bd_warehouse:
            shape = _build_parametric_iso15_bearing(spec)
        elif kind == "gear":
          from bd_warehouse.gear import BevelGear, HelicalGear, SpurGear
          m = float(spec.get("module", 1.0))
          z = int(spec.get("tooth_count", 20))
          th = float(spec.get("thickness_mm", 6.0))
          sub = spec.get("gear_subtype", "spur")
          if sub == "helical":
            shape = HelicalGear(module=m, tooth_count=z, pressure_angle=20.0, helix_angle=15.0, thickness=th)
          elif sub == "bevel":
            shape = BevelGear(module=m, tooth_count=z, mate_tooth_count=z, face_width=th, pressure_angle=20.0)
          else:
            shape = SpurGear(module=m, tooth_count=z, pressure_angle=20.0, thickness=th, root_fillet=0.15 * m)
        elif kind == "stepper_motor":
          from bd_warehouse.open_builds import StepperMotor
          shape = StepperMotor(motor_type=spec.get("motor_type", "Nema17"), motor_length=float(spec.get("motor_length", 40.0)))
        elif kind == "extrusion":
          r_sz = str(spec.get("rail_size", "20x20"))
          ext_l = float(spec.get("length_mm", 120.0))
          used_vslot = False
          if r_sz in ("20x20", "20x40", "20x60", "20x80", "40x40"):
            try:
              from bd_warehouse.open_builds import VSlotLinearRail
              shape = VSlotLinearRail(rail_size=r_sz, length=ext_l)
              used_vslot = True
            except Exception:
              used_vslot = False
          if not used_vslot:
            shape = _build_parametric_tslot_extrusion(r_sz, ext_l)
        elif kind == "thorlabs_post":
          od_r = float(spec.get("post_diameter_mm", 12.7)) * 0.5
          ln = float(spec.get("post_length_mm", 50.8))
          with BuildPart() as bp:
            Cylinder(radius=od_r, height=ln, align=(Align.CENTER, Align.CENTER, Align.MIN))
            with Locations((0, 0, ln)):
              Cylinder(radius=2.08, height=6.35, align=(Align.CENTER, Align.CENTER, Align.MIN))
            with Locations((0, 0, 0)):
              Cylinder(radius=2.65, height=9.5, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
          shape = bp.part
        elif kind == "o_ring":
          from bd_warehouse.o_rings import ORing
          shape = ORing(size=spec.get("bd_size", "012"), o_ring_type="iso3601")
        elif kind == "hex_nut":
          try:
            from bd_warehouse.fastener import HexNut
            shape = HexNut(size=spec.get("bd_size", "M3-0.5"), fastener_type="iso4032")
          except Exception:
            af = float(spec.get("nut_af_mm", 5.5))
            nh = float(spec.get("nut_h_mm", 2.4))
            d_maj = float(spec.get("major_diam_mm", 3.0))
            with BuildPart() as bp_nut:
              RegularPolygon(radius=af / math.sqrt(3.0), side_count=6)
              extrude(amount=nh)
              Cylinder(radius=d_maj * 0.45, height=nh + 1.0, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
            shape = bp_nut.part
          shape = _fuse_fastener_solids(shape)
        elif kind == "washer":
          try:
            from bd_warehouse.fastener import PlainWasher
            shape = PlainWasher(size=spec.get("bd_size", "M3"), fastener_type="iso7089")
          except Exception:
            w_od = float(spec.get("washer_od_mm", 7.0))
            w_id = float(spec.get("inner_diam_mm", 3.2))
            w_t = float(spec.get("washer_t_mm", 0.5))
            with BuildPart() as bp_w:
              Cylinder(radius=w_od * 0.5, height=w_t, align=(Align.CENTER, Align.CENTER, Align.MIN))
              Cylinder(radius=w_id * 0.5, height=w_t + 1.0, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
            shape = bp_w.part
        elif kind == "ecad_component" or kind:
          shape = _build_jedec_ecad_shape(spec)
        else:
          raise RuntimeError(f"Unsupported parametric COTS kind: {{kind!r}}")
        export_step(shape, step_path)

      if shape is not None:
        stl_written = False
        try:
          from OCP.BRepMesh import BRepMesh_IncrementalMesh
          from OCP.StlAPI import StlAPI_Writer
          occ_raw = getattr(shape, "wrapped", None)
          if occ_raw is not None:
            try:
              BRepMesh_IncrementalMesh(occ_raw, 0.04, False, 0.1, True)
            except TypeError:
              BRepMesh_IncrementalMesh(occ_raw, 0.04, False, 0.1)
            stl_writer = StlAPI_Writer()
            if hasattr(stl_writer, "ASCIIMode"):
              stl_writer.ASCIIMode = False
            stl_writer.Write(occ_raw, stl_path)
            stl_written = os.path.isfile(stl_path) and os.path.getsize(stl_path) > 84
        except Exception:
          stl_written = False
        if not stl_written:
          export_stl(shape, stl_path)
        _strip_degenerate_stl_faces(stl_path)
        bb = shape.bounding_box()
        meta = {{
            "volume_mm3": round(float(shape.volume), 4),
            "area_mm2": round(float(shape.area), 4),
            "bbox_min_mm": [round(float(bb.min.X), 4), round(float(bb.min.Y), 4), round(float(bb.min.Z), 4)],
            "bbox_max_mm": [round(float(bb.max.X), 4), round(float(bb.max.Y), 4), round(float(bb.max.Z), 4)],
            "bbox_mm": [round(float(bb.size.X), 4), round(float(bb.size.Y), 4), round(float(bb.size.Z), 4)],
            "bbox_size_mm": [round(float(bb.size.X), 4), round(float(bb.size.Y), 4), round(float(bb.size.Z), 4)],
            "solid_count": len(shape.solids()),
            "face_count": len(shape.faces()),
            "edge_count": len(shape.edges()),
            "vertex_count": len(shape.vertices()),
        }}
        with open(brep_json_path, "w", encoding="utf-8") as fh:
          json.dump(meta, fh, indent=2)
      """)
  eff_build_timeout_s = timeout_s
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("before geometry build")
  if batch_deadline_monotonic is not None:
    rem_build = batch_deadline_monotonic - time.monotonic()
    if rem_build <= 0.05:
      return _batch_timeout_error("before geometry build")
    eff_build_timeout_s = (
        min(float(eff_build_timeout_s), rem_build)
        if (eff_build_timeout_s is not None and float(eff_build_timeout_s) > 0)
        else rem_build
    )
  pathlib.Path(builder_py).write_text(builder_code, encoding="utf-8")
  build_cmd_kwargs: dict[str, Any] = {
      "tool_name": "cots_search_and_fetch_part",
      "timeout_s": eff_build_timeout_s,
      "stage": "cots_geometry_build",
  }
  if batch_cancel_ev is not None:
    build_cmd_kwargs["cancel_event"] = batch_cancel_ev
  proc, timeout_err = session.run_cmd_checked(
      [py_bin, builder_py], **build_cmd_kwargs
  )
  if timeout_err is not None:
    timeout_err["query"] = query
    return timeout_err
  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("after geometry build")
  if proc is None:
    return {
        "status": "error",
        "tool": "cots_search_and_fetch_part",
        "query": query,
        "error": "COTS geometry builder subprocess did not return a result.",
    }
  has_cad_output = os.path.isfile(stl_path) and (
      os.path.isfile(step_path)
      or cad_source_mode.endswith("_repository_stl_download")
  )
  if proc.returncode != 0 or not has_cad_output:
    format_err_fn = format_subprocess_error_message or _load_cad_tools_helper(
        "format_subprocess_error_message"
    )
    return {
        "status": "error",
        "tool": "cots_search_and_fetch_part",
        "query": query,
        "exit_code": proc.returncode,
        "stdout": proc.stdout[-1500:],
        "stderr": proc.stderr[-1500:],
        "error": format_err_fn(
            "Failed to build or import COTS 3D STEP/STL geometry.",
            proc.stderr,
            proc.stdout,
        ),
    }

  brep_meta: dict[str, Any] = {}
  if os.path.isfile(brep_json_path):
    try:
      brep_meta = json.loads(
          pathlib.Path(brep_json_path).read_text(encoding="utf-8")
      )
    except ValueError:
      brep_meta = {}

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("before post-build preview export")

  # Step B: Render 4-view PNG inspection sheet
  views_png_path = os.path.join(work_dir, f"{slug}_views.png")
  parse_stl_fn = parse_stl_triangles_and_metrology or _load_cad_tools_helper(
      "parse_stl_triangles_and_metrology"
  )
  render_png_fn = render_multiview_triangles_png or _load_cad_tools_helper(
      "render_multiview_triangles_png"
  )
  stl_tris, stl_meta = parse_stl_fn(stl_path)
  if (
      render_preview
      and stl_tris
      and not _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic)
  ):
    render_png_fn(stl_tris, views_png_path)

  eff_step_path = step_path if os.path.isfile(step_path) else ""

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("before writing COTS outputs")

  # Step C: Write Datasheet PDF (if not already downloaded), JSON, and Markdown
  pdf_path = os.path.join(work_dir, f"{slug}_datasheet.pdf")
  result_payload = _write_cots_datasheets_and_payload(
      work_dir=work_dir,
      slug=slug,
      spec=spec,
      ecad_live_info=ecad_live_info,
      cad_source_mode=cad_source_mode,
      act=act,
      query=query,
      step_path=eff_step_path,
      stl_path=stl_path,
      package_assumed_fallback=package_assumed_fallback,
      candidates=candidates,
      warnings=cots_warnings,
      views_png_path=views_png_path,
      brep_meta=brep_meta,
      stl_meta=stl_meta,
  )

  if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
    return _batch_timeout_error("before caching COTS outputs")

  if cache_entry_dir:
    _store_cots_to_cache(
        cache_entry_dir=cache_entry_dir,
        spec=spec,
        cad_source_mode=cad_source_mode,
        step_path=eff_step_path,
        stl_path=stl_path,
        kicad_mod_path=result_payload["kicad_mod_path"],
        pdf_path=pdf_path,
        views_png_path=views_png_path,
        brep_meta=brep_meta,
        stl_meta=stl_meta,
        candidates=candidates,
        downloaded_manufacturer_pdf=result_payload[
            "downloaded_manufacturer_pdf"
        ],
        package_assumed_fallback=package_assumed_fallback,
        warnings=cots_warnings,
    )

  with session._state_lock:  # pylint: disable=protected-access
    if _cots_batch_is_aborted(batch_cancel_ev, batch_deadline_monotonic):
      return _batch_timeout_error("before updating session state")
    session.active_step_path = eff_step_path
    session.active_stl_path = stl_path
    if os.path.isfile(views_png_path):
      session.active_render_png_path = views_png_path
    session.jobs_completed += 1

  return result_payload


# Public module APIs consumed by `opensource_cad_tools.py` and external callers.
REMOTE_REPO_TREE_CACHE = _REMOTE_REPO_TREE_CACHE
enrich_ecad_via_official_api = _enrich_ecad_via_official_api
execute_cots_search_and_fetch = _execute_cots_search_and_fetch
fetch_github_cad_tree = _fetch_github_cad_tree
fetch_kicad_matching_paths = _fetch_kicad_matching_paths
http_get_json_cots = _http_get_json_cots
infer_ecad_jedec_package_spec = _infer_ecad_jedec_package_spec
parse_cots_query_spec = _parse_cots_query_spec
query_official_distributor_apis = _query_official_distributor_apis
search_local_cad_libraries = _search_local_cad_libraries
search_remote_cad_repo = _search_remote_cad_repo
synthesize_jedec_kicad_mod = _synthesize_jedec_kicad_mod
write_cots_datasheets_and_payload = _write_cots_datasheets_and_payload
