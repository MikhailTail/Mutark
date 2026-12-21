"""Full-stack feature flag registry and rollout controls for GemCAD.

Keeps the proven SOLIDWORKS 2024/2025 baseline (`solidworks_only`, 20 MCP tools)
100% isolated by default (`default=False` on all new capabilities) while letting
engineers and operators flip individual adapters, 3-tier tool-landscape
discovery, multi-disciplinary handoff indexing, or full rollout presets ON/OFF
live across:
  1. GemCAD MCP server & adapter hub (`registry.py`, `gemcad_mcp_server.py`) —
     automatically emits `notifications/tools/list_changed` when flags change.
  2. CLI & evaluation harnesses (`GEMCAD_FEATURES=...`, `--features=...`).
  3. Teamfooding & onboarding website (`gemcad/site/server.py` on `:8096` /
     `Antigravity CAD docs`) via `/api/features` and `?features=...` live previews.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import json
import os
import pathlib
import threading
from typing import Any


@dataclasses.dataclass(frozen=True)
class FeatureFlagSpec:
  """Metadata and default state for a controllable GemCAD feature flag."""

  key: str
  title: str
  category: str
  default: bool
  description: str
  exposed_tools_summary: str


FEATURE_FLAG_SPECS: tuple[FeatureFlagSpec, ...] = (
    FeatureFlagSpec(
        key="tool_landscape_discovery",
        title="3-Tier User & Inventory Tool Discovery",
        category="intelligence",
        default=True,
        description=(
            "Surfaces live 3-tier capability facts to the model without "
            "forcing tool paths: (1) tools & files currently open/active for "
            "this user, (2) installed & licensed tools ready right now, and "
            "(3) broader Google corporate CAD/ECAD/CAE inventory."
        ),
        exposed_tools_summary=(
            "gemcad_discover_capabilities (+ status telemetry)"
        ),
    ),
    FeatureFlagSpec(
        key="multidisciplinary_workspace",
        title="Multi-Disciplinary Neutral Handoff Index",
        category="intelligence",
        default=True,
        description=(
            "Indexes neutral cross-domain artifacts (STEP AP214/AP242, IDF "
            ".emn/.emp, DXF board outlines, 3MF/STL meshes, SPICE netlists, "
            "CalculiX .inp decks, thermal power maps) so the model can pass "
            "exact geometry and loads across MCAD, ECAD, SPICE, and FEA/CFD."
        ),
        exposed_tools_summary="gemcad_multidisciplinary_artifact_index",
    ),
    FeatureFlagSpec(
        key="cadence_allegro",
        title="Cadence Allegro X / OrCAD X (SPB 24.1)",
        category="commercial_ecad",
        default=True,
        description=(
            "Enables the 13-tool Cadence Allegro SPB 24.1 HF010 "
            "PCB & SKILL adapter (CLH + DSPA FlexLM, Artoo SKILL primitives, "
            "internal library discovery/write guards, .lck and ~/ee Git safety,"
            " STEP/IDF/IPC-2581 ECAD-MCAD export)."
        ),
        exposed_tools_summary="13 allegro_* MCP tools",
    ),
    FeatureFlagSpec(
        key="altium_designer",
        title="Altium Designer + LTspice (ECAD & Analog SPICE — Experimental)",
        category="commercial_ecad",
        default=True,
        description=(
            "Enables the 6-tool Altium Designer + LTspice adapter for local"
            " .PrjPcb/.SchDoc/.PcbDoc/.DbLib & BOM inspection (with optional"
            " headless Linux Altium-to-KiCad conversion), safe working-copy"
            " DelphiScript/.OutJob STEP/Gerber/IPC-2581/BOM/PDF exports, a"
            " reviewed persistent DelphiScript live dispatcher bridge, and"
            " strict real headless LTspice (-b) analog SPICE simulation."
        ),
        exposed_tools_summary="6 altium_*/ltspice_* MCP tools (Experimental)",
    ),
    FeatureFlagSpec(
        key="ptc_creo",
        title="PTC Creo Parametric 10.0 + Creo Simulate",
        category="commercial_mcad",
        default=True,
        description=(
            "Enables the 16-tool PTC Creo 10.0.10.0 VB API COM (pfcls /"
            " pfcacom.dll) & 3D STEP/FEA adapter with numeric"
            " .prt.<N>/.asm.<N> version resolution, dynamic caller LDAP"
            " license checkout (7788@license-server.local), and Windchill (.wf)"
            " read-only cache guards."
        ),
        exposed_tools_summary="16 creo_* MCP tools",
    ),
    FeatureFlagSpec(
        key="siemens_nx",
        title="Siemens NX 2412 (NXOpen + Teamcenter + Nastran)",
        category="commercial_mcad",
        default=True,
        description=(
            "Enables the 16-tool Siemens NX 2412 NXOpen journal, STEP214,"
            " and Nastran/CalculiX FEA adapter (28000@localhost,"
            " NX91110/NX93100 bundles, and Teamcenter cache guards)."
        ),
        exposed_tools_summary="16 nx_* MCP tools",
    ),
    FeatureFlagSpec(
        key="ptc_onshape",
        title=(
            "PTC Onshape Enterprise (Cloud-Native CAD, FeatureScript &"
            " Assemblies)"
        ),
        category="commercial_mcad",
        default=True,
        description=(
            "Enables the 14-tool PTC Onshape Enterprise HTTPS REST adapter"
            " (Variable Studios, Master Sketches, native WELL_DEFINED feature"
            " trees, FeatureScript eval/studios, kinematic assemblies, shaded"
            " views, and STEP/Parasolid/STL handoffs to CalculiX FEA & Blender;"
            " zero Windows Cloudtop required)."
        ),
        exposed_tools_summary="14 onshape_* MCP tools",
    ),
    FeatureFlagSpec(
        key="autodesk_suite",
        title=(
            "Autodesk Suite (Fusion MCP + Inventor COM + AutoCAD + DWG"
            " TrueView)"
        ),
        category="commercial_mcad",
        default=True,
        description=(
            "Enables the 12-tool Autodesk Suite adapter bridging Autodesk"
            " Fusion built-in local MCP (127.0.0.1:27182/mcp via"
            " NMachineSpecificOptions.xml), Autodesk Inventor Professional"
            " COM (Inventor.Application), AutoCAD (accoreconsole.exe / ezdxf),"
            " Autodesk DWG TrueView (pkgmgr install dwg_trueview), and CLH"
            " adskflex (27005@license-server.local/license-server.local)."
        ),
        exposed_tools_summary="12 autodesk_* MCP tools",
    ),
    FeatureFlagSpec(
        key="enable_catia",
        title="Dassault CATIA V5 / 3DEXPERIENCE 2026x",
        category="commercial_mcad",
        default=True,
        description=(
            "Enables the thin 6-tool Dassault CATIA V5 (CNEXT.exe) and"
            " 3DEXPERIENCE / CATIA 2026x (3DEXPERIENCE.exe, CATIA.Application"
            " / INFITF) Windows STA COM bridge with non-destructive live"
            " attach, working-copy isolation, DSLS/RLM license audits, and"
            " STEP/STL/3DXML export."
        ),
        exposed_tools_summary="6 catia_* MCP tools",
    ),
    FeatureFlagSpec(
        key="opensource_suite",
        title=(
            "Open-Source CAD / ECAD / CAE / Studio Rendering Suite (All"
            " Domains)"
        ),
        category="opensource",
        default=True,
        description=(
            "Master flag enabling all zero-license GDM open-source modeling,"
            " simulation, COTS catalog sourcing & photorealistic studio"
            " rendering tools (Build123d 0.12, CadQuery 2.8, FreeCAD 1.1.3,"
            " OpenSCAD, KiCad 10.0, Ngspice 46, Gmsh + CalculiX 2.21, Blender"
            " 5.0 Cycles Studio, and 12-catalog COTS part & datasheet engine)."
        ),
        exposed_tools_summary=(
            "11 open-source CAD/ECAD/CAE/COTS/Rendering MCP tools"
        ),
    ),
    FeatureFlagSpec(
        key="opensource_mcad",
        title=(
            "Open-Source Parametric MCAD, COTS & Studio Rendering (Build123d,"
            " CadQuery, FreeCAD, OpenSCAD, SolidCraft BYO, Blender, COTS)"
        ),
        category="opensource",
        default=True,
        description=(
            "Granular gate for zero-license parametric B-Rep & CSG MCAD, BYO"
            " SolidCraft MCP bridge, COTS part sourcing, and Blender Cycles"
            " studio rendering tools (also enabled automatically when"
            " opensource_suite is True)."
        ),
        exposed_tools_summary=(
            "os_cad_capabilities_audit, freecad_execute_python, "
            "cadquery_or_build123d_execute, openscad_build_and_render, "
            "solidcraft_execute, blender_studio_render, blender_mcp_execute, "
            "cots_search_and_fetch_part"
        ),
    ),
    FeatureFlagSpec(
        key="opensource_ecad_spice",
        title="Open-Source ECAD, COTS & SPICE (KiCad + Ngspice + LCSC/DigiKey)",
        category="opensource",
        default=True,
        description=(
            "Granular gate for zero-license PCB DRC/STEP export, COTS "
            "footprint/datasheet sourcing, and SPICE circuit simulation "
            "(also enabled when opensource_suite is True)."
        ),
        exposed_tools_summary=(
            "os_cad_capabilities_audit, kicad_pcb_and_drc, "
            "ngspice_run_simulation, cots_search_and_fetch_part"
        ),
    ),
    FeatureFlagSpec(
        key="opensource_cae_fea",
        title="Open-Source 3D FEA & Multiphysics (Gmsh + CalculiX ccx)",
        category="opensource",
        default=True,
        description=(
            "Granular gate for zero-license 3D tetrahedral meshing and "
            "CalculiX structural/thermal/modal/buckling FEA (also enabled when "
            "opensource_suite is True)."
        ),
        exposed_tools_summary=(
            "os_cad_capabilities_audit, calculix_gmsh_run_fea"
        ),
    ),
    FeatureFlagSpec(
        key="plm_enterprise",
        title=(
            "Enterprise PLM Read/Search (PTC Windchill, Oracle Agile PLM /"
            " Arena, Siemens Teamcenter — Experimental)"
        ),
        category="enterprise_plm",
        default=True,
        description=(
            "Enables the 6-tool experimental read-only, vault-safe Enterprise"
            " PLM adapter covering PTC Windchill LOAS Stubby & OData REST"
            " (docs.local, docs.local), Oracle Agile PLM / betsPLM /"
            " Arena PLM (docs.local), and Siemens Teamcenter Active Workspace"
            " SOA (docs.local) for part/CAD search, multi-level BOM, where-used,"
            " AML/AVL, ECO status, and neutral STEP/PDF/PVZ downloads."
        ),
        exposed_tools_summary=(
            "6 Enterprise PLM MCP tools (plm_status_and_entitlements,"
            " windchill_*, plm_lookup_gpn_and_bom, teamcenter_search_and_bom;"
            " Experimental)"
        ),
    ),
    FeatureFlagSpec(
        key="enterprise_cae_solvers",
        title=(
            "Enterprise CAE Solvers (Ansys Mechanical/Fluent, FloEFD, Abaqus,"
            " COMSOL, MATLAB/Simulink — Experimental)"
        ),
        category="commercial_cae",
        default=True,
        description=(
            "Experimental strict real-solver passthrough for Ansys Mechanical"
            " (MAPDL -b) & Fluent, Simcenter FloEFD, SIMULIA Abaqus (.inp),"
            " COMSOL Multiphysics (comsol batch), and MATLAB/Simulink (matlab"
            " -batch), plus license-network & license_vpn entitlement"
            " audits."
        ),
        exposed_tools_summary=(
            "cae_solvers_entitlement_audit, ansys_mechanical_or_fluent_run,"
            " abaqus_or_floefd_run, comsol_or_matlab_batch_run (Experimental)"
        ),
    ),
    FeatureFlagSpec(
        key="bim_and_industrial_design",
        title=(
            "Datacenter BIM & Industrial Design (Revit/Navisworks/BIM 360,"
            " Rhino/Grasshopper, KeyShot — Experimental)"
        ),
        category="commercial_bim_id",
        default=True,
        description=(
            "Experimental strict real-tool passthrough for Datacenter BIM"
            " (.ifc/.rvt/.nwd inspection & Enterprise docs.local BIM 360"
            " handoffs) and Industrial Design (Rhino .3dm OpenNURBS/Grasshopper"
            " & headless KeyShot Python CMF renders)."
        ),
        exposed_tools_summary=(
            "revit_or_bim360_inspect, rhino_or_keyshot_execute (Experimental)"
        ),
    ),
    FeatureFlagSpec(
        key="universal_viewer",
        title="GemCAD Interactive Viewport in Antigravity AuxPane",
        category="viewer",
        default=True,
        description=(
            "Enables the 5 gemcad_viewer_* MCP tools and content-addressed"
            " .gcv scene bundle IPC bridge to the bundled GemCAD Viewport"
            " AuxPane sidecar for quick interactive read-only inspection in"
            " place of static screenshots (parts, assemblies, cross-sections,"
            " 2D PCBs, schematics, DXF drawings, FEA/SPICE)."
        ),
        exposed_tools_summary="5 gemcad_viewer_* MCP tools (read-only preview)",
    ),
    FeatureFlagSpec(
        key="viewer_kinematics",
        title="Viewport Kinematics & Constraint Solver",
        category="viewer",
        default=True,
        description=(
            "Enables rigid-cluster condensation, DOF redundancy analysis, and"
            " live browser assembly mate dragging and animation inside GemCAD"
            " Viewport."
        ),
        exposed_tools_summary="Live assembly mate solver & animation timeline",
    ),
    FeatureFlagSpec(
        key="viewer_ecad_2d3d",
        title="Viewport 2D PCB, Schematic & DXF Drawing Engine",
        category="viewer",
        default=True,
        description=(
            "Enables interactive 2D KiCad PCB layout with stackup slicing,"
            " white-paper KiCad schematic rendering, and 2D DXF drawings in"
            " GemCAD Viewport."
        ),
        exposed_tools_summary="2D PCB, schematic & DXF drawing viewer modes",
    ),
    FeatureFlagSpec(
        key="viewer_sim_fields",
        title="Viewport Multi-Physics Simulation Fields",
        category="viewer",
        default=True,
        description=(
            "Enables GPU-accelerated FEA structural/thermal contour meshes,"
            " interior tet slicing, hover probing, and SPICE waveform scopes"
            " in GemCAD Viewport."
        ),
        exposed_tools_summary="FEA, thermal & SPICE visualization",
    ),
    FeatureFlagSpec(
        key="viewer_cloud_uri_fastpath",
        title="Viewport Hybrid CloudViewer Fast-Path",
        category="viewer",
        default=True,
        description=(
            "Allows GemCAD Viewport to pull pre-processed 3D/2D PCB geometry"
            " and schematic SVGs from CloudViewer as a fast-path data source for"
            " indexed corporate boards inside the unified viewport UI."
        ),
        exposed_tools_summary="Hybrid CloudViewer data fast-path for Allegro",
    ),
)

FEATURE_SPEC_BY_KEY: dict[str, FeatureFlagSpec] = {
    spec.key: spec for spec in FEATURE_FLAG_SPECS
}

FLAG_ALIASES: dict[str, str] = {
    "landscape": "tool_landscape_discovery",
    "tool_landscape": "tool_landscape_discovery",
    "capabilities_discovery": "tool_landscape_discovery",
    "multidisciplinary": "multidisciplinary_workspace",
    "handoff": "multidisciplinary_workspace",
    "allegro": "cadence_allegro",
    "cadence": "cadence_allegro",
    "altium": "altium_designer",
    "ltspice": "altium_designer",
    "creo": "ptc_creo",
    "ptc": "ptc_creo",
    "onshape": "ptc_onshape",
    "ptc_onshape": "ptc_onshape",
    "nx": "siemens_nx",
    "siemens": "siemens_nx",
    "autodesk": "autodesk_suite",
    "fusion": "autodesk_suite",
    "fusion360": "autodesk_suite",
    "inventor": "autodesk_suite",
    "autocad": "autodesk_suite",
    "catia": "enable_catia",
    "catia_v5": "enable_catia",
    "dassault_catia": "enable_catia",
    "3dexperience": "enable_catia",
    "3dx": "enable_catia",
    "opensource": "opensource_suite",
    "os_cad": "opensource_suite",
    "plm": "plm_enterprise",
    "windchill": "plm_enterprise",
    "plm": "plm_enterprise",
    "arena": "plm_enterprise",
    "teamcenter": "plm_enterprise",
    "cae": "enterprise_cae_solvers",
    "enterprise_cae": "enterprise_cae_solvers",
    "ansys": "enterprise_cae_solvers",
    "abaqus": "enterprise_cae_solvers",
    "floefd": "enterprise_cae_solvers",
    "comsol": "enterprise_cae_solvers",
    "matlab": "enterprise_cae_solvers",
    "bim": "bim_and_industrial_design",
    "revit": "bim_and_industrial_design",
    "bim360": "bim_and_industrial_design",
    "rhino": "bim_and_industrial_design",
    "keyshot": "bim_and_industrial_design",
    "industrial_design": "bim_and_industrial_design",
    "viewer": "universal_viewer",
    "cad_viewer": "universal_viewer",
    "viewport": "universal_viewer",
    "universal_cad_viewer": "universal_viewer",
    "gemcad_viewer": "universal_viewer",
    "kinematics": "viewer_kinematics",
    "ecad_viewer": "viewer_ecad_2d3d",
    "sim_viewer": "viewer_sim_fields",
    "cloud_uri_fastpath": "viewer_cloud_uri_fastpath",
}

ROLLOUT_PRESETS: dict[str, dict[str, bool]] = {
    "solidworks_only": {spec.key: False for spec in FEATURE_FLAG_SPECS},
    "opensource_plus_solidworks": {
        **{spec.key: False for spec in FEATURE_FLAG_SPECS},
        "tool_landscape_discovery": True,
        "multidisciplinary_workspace": True,
        "cadence_allegro": True,
        "opensource_suite": True,
        "opensource_mcad": True,
        "opensource_ecad_spice": True,
        "opensource_cae_fea": True,
    },
    "ready_now_licensed": {
        **{spec.key: False for spec in FEATURE_FLAG_SPECS},
        "tool_landscape_discovery": True,
        "multidisciplinary_workspace": True,
        "cadence_allegro": True,
        "ptc_creo": True,
        "ptc_onshape": True,
        "siemens_nx": True,
        "autodesk_suite": True,
        "enable_catia": True,
        "opensource_suite": True,
        "opensource_mcad": True,
        "opensource_ecad_spice": True,
        "opensource_cae_fea": True,
    },
    "all_multicad": {
        spec.key: spec.category != "experimental_viewer"
        for spec in FEATURE_FLAG_SPECS
    },
    "dev_universal_viewer": {spec.key: True for spec in FEATURE_FLAG_SPECS},
}


def normalize_flag_key(raw_key: str) -> str:
  """Normalizes user/CLI/query shorthand names to canonical flag keys."""
  cleaned = (raw_key or "").strip().lower().replace("-", "_")
  if cleaned in FEATURE_SPEC_BY_KEY:
    return cleaned
  return FLAG_ALIASES.get(cleaned, "")


def resolve_features_config_path(explicit_path: str = "") -> pathlib.Path:
  """Resolves the JSON persistence path for GemCAD feature flags."""
  raw = (
      explicit_path.strip()
      or os.environ.get("GEMCAD_FEATURES_PATH", "").strip()
  )
  if raw:
    return pathlib.Path(raw).expanduser()
  cfg_override = os.environ.get("GEMCAD_CONFIG_PATH", "").strip()
  if cfg_override:
    cfg_p = pathlib.Path(cfg_override).expanduser()
    return cfg_p.with_name("gemcad_features.json")
  return pathlib.Path.home() / ".gemini" / "config" / "gemcad_features.json"


def _parse_bool_str(val: Any) -> bool | None:
  """Parses common string/bool representations into True/False or None."""
  if isinstance(val, bool):
    return val
  if isinstance(val, (int, float)):
    return bool(val)
  if isinstance(val, str):
    s = val.strip().lower()
    if s in ("1", "true", "yes", "on", "enabled"):
      return True
    if s in ("0", "false", "no", "off", "disabled"):
      return False
  return None


def parse_feature_tokens(raw_tokens: str | Sequence[str]) -> dict[str, bool]:
  """Parses comma-separated feature tokens (`'allegro,opensource,-creo'`).

  Supports preset names (`'solidworks_only'`, `'ready_now_licensed'`,
  `'all_multicad'`), `'all'`, `'none'`, `'flag'`, `'flag=0'`, and `'-flag'`.

  Args:
    raw_tokens: Comma-separated string or sequence of token strings.

  Returns:
    Dictionary of canonical `{flag_key: bool}` overrides.
  """
  if isinstance(raw_tokens, str):
    parts = [p.strip() for p in raw_tokens.split(",") if p.strip()]
  else:
    parts = []
    for item in raw_tokens:
      parts.extend(p.strip() for p in str(item).split(",") if p.strip())

  overrides: dict[str, bool] = {}
  for tok in parts:
    low = tok.lower().replace("-", "_")
    if low in ("all", "enable_all", "all_on"):
      for spec in FEATURE_FLAG_SPECS:
        overrides[spec.key] = True
      continue
    if low == "default":
      for spec in FEATURE_FLAG_SPECS:
        overrides[spec.key] = spec.default
      continue
    if low in ("none", "off", "solidworks_only", "baseline"):
      for spec in FEATURE_FLAG_SPECS:
        overrides[spec.key] = False
      continue
    if low in ROLLOUT_PRESETS:
      overrides.update(ROLLOUT_PRESETS[low])
      continue
    if "=" in tok:
      k_part, v_part = tok.split("=", 1)
      canon = normalize_flag_key(k_part)
      parsed_v = _parse_bool_str(v_part)
      if canon and parsed_v is not None:
        overrides[canon] = parsed_v
      continue
    if tok.startswith(("-", "!")):
      canon = normalize_flag_key(tok[1:])
      if canon:
        overrides[canon] = False
      continue
    canon = normalize_flag_key(tok.lstrip("+"))
    if canon:
      overrides[canon] = True
  return overrides


def load_feature_flags(
    *,
    explicit_features_path: str = "",
    explicit_gemcad_config_path: str = "",
    overrides: Mapping[str, Any] | str | None = None,
    ignore_env: bool = False,
) -> dict[str, bool]:
  """Resolves effective GemCAD feature flags across defaults, disk, env & overrides.

  Args:
    explicit_features_path: Optional override path to `gemcad_features.json`.
    explicit_gemcad_config_path: Optional path to `gemcad.json` (checked for an
      embedded `"feature_flags"` object if `gemcad_features.json` is absent).
    overrides: Optional runtime overrides (`dict` or comma-separated string).
    ignore_env: If True, skips reading `GEMCAD_FEATURES*` environment variables.

  Returns:
    Complete dictionary mapping every canonical flag key to `bool`.
  """
  resolved: dict[str, bool] = {
      spec.key: spec.default for spec in FEATURE_FLAG_SPECS
  }

  # 1. Optional embedded flags in gemcad.json
  cand_gemcad_cfg = (
      pathlib.Path(explicit_gemcad_config_path).expanduser()
      if explicit_gemcad_config_path.strip()
      else (
          pathlib.Path(os.environ["GEMCAD_CONFIG_PATH"]).expanduser()
          if os.environ.get("GEMCAD_CONFIG_PATH", "").strip()
          else pathlib.Path.home() / ".gemini" / "config" / "gemcad.json"
      )
  )
  if cand_gemcad_cfg.is_file():
    try:
      raw_cfg = json.loads(cand_gemcad_cfg.read_text(encoding="utf-8"))
      if isinstance(raw_cfg, Mapping) and isinstance(
          raw_cfg.get("feature_flags"), Mapping
      ):
        for k, v in raw_cfg["feature_flags"].items():
          canon = normalize_flag_key(str(k))
          b = _parse_bool_str(v)
          if canon and b is not None:
            resolved[canon] = b
    except (OSError, ValueError):
      pass

  # 2. Dedicated gemcad_features.json file
  f_path = resolve_features_config_path(explicit_features_path)
  if f_path.is_file():
    try:
      loaded = json.loads(f_path.read_text(encoding="utf-8"))
      if isinstance(loaded, Mapping):
        preset = str(loaded.get("preset") or "").strip().lower()
        if preset in ROLLOUT_PRESETS:
          resolved.update(ROLLOUT_PRESETS[preset])
        flags_map = (
            loaded.get("flags")
            if isinstance(loaded.get("flags"), Mapping)
            else loaded
        )
        if isinstance(flags_map, Mapping):
          for k, v in flags_map.items():
            if k in ("preset", "updated_at_utc", "note"):
              continue
            canon = normalize_flag_key(str(k))
            b = _parse_bool_str(v)
            if canon and b is not None:
              resolved[canon] = b
    except (OSError, ValueError):
      pass

  # 3. Environment variable overrides
  if not ignore_env:
    env_preset = (
        os.environ.get("GEMCAD_FEATURES_PRESET", "")
        .strip()
        .lower()
        .replace("-", "_")
    )
    if env_preset in ROLLOUT_PRESETS:
      resolved.update(ROLLOUT_PRESETS[env_preset])
    env_csv = os.environ.get("GEMCAD_FEATURES", "").strip()
    if env_csv:
      resolved.update(parse_feature_tokens(env_csv))
    if _parse_bool_str(os.environ.get("GEMCAD_ENABLE_ALL", "")) is True:
      for spec in FEATURE_FLAG_SPECS:
        resolved[spec.key] = True
    for spec in FEATURE_FLAG_SPECS:
      env_k = f"GEMCAD_ENABLE_{spec.key.upper()}"
      if env_k in os.environ:
        b = _parse_bool_str(os.environ.get(env_k))
        if b is not None:
          resolved[spec.key] = b

  # 4. Explicit caller overrides (e.g. HTTP preview query or CLI flag)
  if overrides is not None:
    if isinstance(overrides, str):
      resolved.update(parse_feature_tokens(overrides))
    elif isinstance(overrides, Mapping):
      preset_ov = str(overrides.get("preset") or "").strip().lower()
      if preset_ov in ROLLOUT_PRESETS:
        resolved.update(ROLLOUT_PRESETS[preset_ov])
      for k, v in overrides.items():
        if k == "preset":
          continue
        canon = normalize_flag_key(str(k))
        b = _parse_bool_str(v)
        if canon and b is not None:
          resolved[canon] = b

  return resolved


def save_feature_flags(
    updates: Mapping[str, Any] | str,
    *,
    explicit_features_path: str = "",
    replace_all: bool = False,
) -> dict[str, Any]:
  """Persists feature flag updates atomically to `gemcad_features.json`.

  Args:
    updates: Dictionary of `{flag: bool}` (or `'preset': '<name>'`) or CSV token
      string (`'allegro,opensource'`).
    explicit_features_path: Optional override path to `gemcad_features.json`.
    replace_all: If True, resets unspecified flags to their safe defaults
      (`False`) before applying `updates`.

  Returns:
    Summary dictionary containing `path` and the resulting `flags` map.
  """
  f_path = resolve_features_config_path(explicit_features_path)
  f_path.parent.mkdir(parents=True, exist_ok=True)

  base = (
      {spec.key: False for spec in FEATURE_FLAG_SPECS}
      if replace_all
      else load_feature_flags(
          explicit_features_path=str(f_path), ignore_env=True
      )
  )

  applied_preset = ""
  if isinstance(updates, str):
    tok = updates.strip().lower().replace("-", "_")
    if tok in ROLLOUT_PRESETS:
      applied_preset = tok
    base.update(parse_feature_tokens(updates))
  elif isinstance(updates, Mapping):
    preset_raw = (
        str(updates.get("preset") or "").strip().lower().replace("-", "_")
    )
    if preset_raw in ROLLOUT_PRESETS:
      applied_preset = preset_raw
      base.update(ROLLOUT_PRESETS[preset_raw])
    nested = (
        updates.get("flags")
        if isinstance(updates.get("flags"), Mapping)
        else updates
    )
    if isinstance(nested, Mapping):
      for k, v in nested.items():
        if k == "preset":
          continue
        canon = normalize_flag_key(str(k))
        b = _parse_bool_str(v)
        if canon and b is not None:
          base[canon] = b

  payload: dict[str, Any] = {
      "preset": applied_preset or _infer_matching_preset(base),
      "flags": base,
  }
  tmp_path = f_path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
  tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
  tmp_path.replace(f_path)
  return {
      "status": "ok",
      "features_path": str(f_path),
      "preset": payload["preset"],
      "flags": load_feature_flags(explicit_features_path=str(f_path)),
  }


def _infer_matching_preset(flags_map: Mapping[str, bool]) -> str:
  """Returns the preset name matching `flags_map`, or `'custom'`."""
  for preset_name, preset_vals in ROLLOUT_PRESETS.items():
    if all(
        bool(flags_map.get(k, False)) == bool(v) for k, v in preset_vals.items()
    ):
      return preset_name
  return "custom"


def is_opensource_enabled(flags_map: Mapping[str, bool]) -> bool:
  """Returns True if any open-source CAD/ECAD/CAE flag is enabled."""
  return bool(
      flags_map.get("opensource_suite")
      or flags_map.get("opensource_mcad")
      or flags_map.get("opensource_ecad_spice")
      or flags_map.get("opensource_cae_fea")
  )


def allowed_opensource_tool_names(
    flags_map: Mapping[str, bool],
) -> frozenset[str]:
  """Returns the exact `OpenSourceCadAdapter` tool names allowed by `flags_map`."""
  if flags_map.get("opensource_suite"):
    return frozenset({
        "os_cad_capabilities_audit",
        "freecad_execute_python",
        "cadquery_or_build123d_execute",
        "openscad_build_and_render",
        "solidcraft_execute",
        "calculix_gmsh_run_fea",
        "kicad_pcb_and_drc",
        "ngspice_run_simulation",
        "blender_studio_render",
        "blender_mcp_execute",
        "cots_search_and_fetch_part",
    })
  allowed: set[str] = set()
  if flags_map.get("opensource_mcad"):
    allowed.update({
        "os_cad_capabilities_audit",
        "freecad_execute_python",
        "cadquery_or_build123d_execute",
        "openscad_build_and_render",
        "solidcraft_execute",
        "blender_studio_render",
        "blender_mcp_execute",
        "cots_search_and_fetch_part",
    })
  if flags_map.get("opensource_ecad_spice"):
    allowed.update({
        "os_cad_capabilities_audit",
        "kicad_pcb_and_drc",
        "ngspice_run_simulation",
        "cots_search_and_fetch_part",
    })
  if flags_map.get("opensource_cae_fea"):
    allowed.update({
        "os_cad_capabilities_audit",
        "calculix_gmsh_run_fea",
    })
  return frozenset(allowed)


def is_cae_bim_id_enabled(flags_map: Mapping[str, bool]) -> bool:
  """Returns True if either enterprise CAE or BIM/ID flag is enabled."""
  return bool(
      flags_map.get("enterprise_cae_solvers")
      or flags_map.get("bim_and_industrial_design")
  )


def allowed_cae_bim_id_tool_names(
    flags_map: Mapping[str, bool],
) -> frozenset[str]:
  """Returns the exact `CaeBimIdAdapter` tool names allowed by `flags_map`."""
  allowed: set[str] = set()
  if flags_map.get("enterprise_cae_solvers"):
    allowed.update({
        "cae_solvers_entitlement_audit",
        "ansys_mechanical_or_fluent_run",
        "abaqus_or_floefd_run",
        "comsol_or_matlab_batch_run",
    })
  if flags_map.get("bim_and_industrial_design"):
    allowed.update({
        "revit_or_bim360_inspect",
        "rhino_or_keyshot_execute",
    })
  return frozenset(allowed)


def feature_flags_signature(
    *,
    explicit_features_path: str = "",
    explicit_gemcad_config_path: str = "",
) -> str:
  """Returns a compact deterministic signature for hot-reload change detection."""
  flags_map = load_feature_flags(
      explicit_features_path=explicit_features_path,
      explicit_gemcad_config_path=explicit_gemcad_config_path,
  )
  return ",".join(f"{k}={int(bool(flags_map[k]))}" for k in sorted(flags_map))


def describe_feature_flags_report(
    *,
    explicit_features_path: str = "",
    explicit_gemcad_config_path: str = "",
    overrides: Mapping[str, Any] | str | None = None,
) -> dict[str, Any]:
  """Builds a rich human- and UI-friendly report of all GemCAD feature flags."""
  flags_map = load_feature_flags(
      explicit_features_path=explicit_features_path,
      explicit_gemcad_config_path=explicit_gemcad_config_path,
      overrides=overrides,
  )
  f_path = resolve_features_config_path(explicit_features_path)
  items: list[dict[str, Any]] = []
  for spec in FEATURE_FLAG_SPECS:
    items.append({
        "key": spec.key,
        "title": spec.title,
        "category": spec.category,
        "enabled": bool(flags_map.get(spec.key, False)),
        "default": spec.default,
        "description": spec.description,
        "exposed_tools_summary": spec.exposed_tools_summary,
    })
  return {
      "features_path": str(f_path),
      "active_preset": _infer_matching_preset(flags_map),
      "available_presets": sorted(ROLLOUT_PRESETS.keys()),
      "solidworks_baseline_protected": True,
      "flags": flags_map,
      "details": items,
  }
