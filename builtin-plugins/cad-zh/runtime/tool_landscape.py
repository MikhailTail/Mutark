"""Three-tier tool-affinity & inventory discovery and multi-disciplinary index.

Surfaces factual, non-prescriptive environment and capability telemetry so the
core model stays in full control of tool choice and multi-disciplinary planning:
  1. `tier_1_currently_in_use` — Open desktop CAD/ECAD windows, active tabs,
     native CAD/ECAD/CAE files in the target directory, and active vaults/repos
     (highest user-affinity signal).
  2. `tier_2_installed_and_accessible` — Tools and solvers installed and
     licensed/accessible right now for this user (commercial + zero-license
     open-source), even if not currently open.
  3. `tier_3_google_corp_inventory` — Broader Google corporate engineering
     software inventory (FlexNet, DSPA `license_vpn`, PkgMgr, SoftwarePortal, PDM/PLM)
     that exists at Google even if the user has not yet installed or requested
     access to it.
  4. `inspect_multidisciplinary_artifacts` — Neutral exchange format inspector
     (`STEP`, `IDF .emn/.emp`, `DXF`, `STL`/`3MF`, `KiCad`/`.brd`, `SPICE`,
     `CalculiX .inp`, thermal power maps) for clean cross-domain handoffs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent import futures
import contextlib
from http import client as http_client
import importlib.util
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import types
from typing import Any, TypedDict
import urllib.parse
import urllib.request

import blender_mcp_bridge
import corp_overlay
import feature_flags
import gemcad_uplink
import solidcraft_bridge
import windows_bootstrap
from cad_checks import occt_env

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_LANDSCAPE_CACHE_TTL_S = 60.0
_LOOPBACK_TCP_CONNECT_TIMEOUT_S = 0.15
_DEFAULT_FUSION_MCP_PORT = 27182
_FUSION_MCP_PORT_RE = re.compile(r"MCPServerPort[^>]*Value=[\"'](\d+)[\"']")
_CACHED_LOCAL_PROBES: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHED_TOOL_BINARIES: dict[str, tuple[float, str]] = {}
_CACHED_EE_AND_PLUGIN_PROBES: dict[
    tuple[str, str], tuple[float, dict[str, bool]]
] = {}
_CACHED_EE_AND_PLUGIN_PROBES_LOCK = threading.Lock()


_EMPTY_EE_PLUGIN_PROBE: Mapping[str, bool] = types.MappingProxyType({
    "has_ee_workspace": False,
    "has_ee_cds": False,
    "has_ee_schematic_suite": False,
    "has_gwindows_control": False,
    "has_em_tool_control": False,
    "has_cloud_uri": False,
    "has_pcb_layout": False,
    "has_local_linux_cadence": False,
})


def _probe_local_ee_and_plugins(
    home_dir: pathlib.Path,
    plugins_root: pathlib.Path,
    *,
    ttl_s: float = _LANDSCAPE_CACHE_TTL_S,
) -> dict[str, bool]:
  """Probes internal ~/ee and companion plugin dirs when running internally."""
  if corp_overlay.is_external_mode():
    return dict(_EMPTY_EE_PLUGIN_PROBE)
  key = (str(home_dir), str(plugins_root))
  now = time.monotonic()
  with _CACHED_EE_AND_PLUGIN_PROBES_LOCK:
    hit = _CACHED_EE_AND_PLUGIN_PROBES.get(key)
    if hit is not None and (now - hit[0]) < ttl_s:
      return dict(hit[1])

  corp_inv = corp_overlay.load_corp_module("corp_inventory")
  if corp_inv is not None and hasattr(corp_inv, "probe_local_ee_and_plugins"):
    probed = corp_inv.probe_local_ee_and_plugins(
        home_dir, plugins_root, ttl_s=0.0
    )
    result = {**_EMPTY_EE_PLUGIN_PROBE, **dict(probed)}
  else:
    result = dict(_EMPTY_EE_PLUGIN_PROBE)
  with _CACHED_EE_AND_PLUGIN_PROBES_LOCK:
    _CACHED_EE_AND_PLUGIN_PROBES[key] = (time.monotonic(), dict(result))
  return result


VERIFICATION_TIER_VERIFIED_LIVE = "verified_live"
VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL = "unverified_experimental"
VERIFICATION_TIER_INVENTORY_ONLY = "inventory_only"
VALID_VERIFICATION_TIERS = frozenset({
    VERIFICATION_TIER_VERIFIED_LIVE,
    VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
    VERIFICATION_TIER_INVENTORY_ONLY,
})


# Public supported CAD, ECAD, CAE & PLM ecosystem catalog (used in external
# mode and as a zero-corp-dependency fallback when optional_enterprise_overlay is
# not packaged).
PUBLIC_SUPPORTED_ECOSYSTEM_INVENTORY: tuple[dict[str, Any], ...] = (
    {
        "id": "solidworks",
        "display_name": "SOLIDWORKS 2024/2025 + Simulation + Flow Simulation",
        "vendor": "Dassault Systemes",
        "tier_kind": "commercial",
        "gemcad_adapter": "solidworks",
        "gemcad_feature_flag": "always_on_baseline",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["SOLIDWORKS 2024", "SOLIDWORKS 2025"],
        "verification_evidence": (
            "Live Windows COM desktop runs (B-Rep, mates, Simulation FEA,"
            " Flow Simulation, STEP/SLDDRW export)"
        ),
        "domains": [
            "mcad",
            "assemblies",
            "drawings_gdt",
            "fea",
            "cfd_thermal",
            "pdm",
        ],
        "best_suited_for": [
            (
                "Interactive feature-tree part & multi-part assembly"
                " (.SLDPRT/.SLDASM) modeling"
            ),
            (
                "2D manufacturing drawings (.SLDDRW) with GD&T/DimXpert and"
                " multi-row BOMs"
            ),
            (
                "Native structural/thermal/modal/buckling/nonlinear FEA and"
                " Flow Simulation CFD"
            ),
        ],
        "native_formats": [".sldprt", ".sldasm", ".slddrw"],
        "exchange_formats": [
            ".step",
            ".stp",
            ".iges",
            ".x_t",
            ".stl",
            ".3mf",
            ".dxf",
            ".pdf",
        ],
        "license_service": "SOLIDWORKS desktop / FlexNet license",
        "provisioning_path": (
            "Install SOLIDWORKS on a local or paired Windows workstation"
        ),
    },
    {
        "id": "cadence_allegro",
        "display_name": "Cadence Allegro X / OrCAD X (SPB 24.1)",
        "vendor": "Cadence Design Systems",
        "tier_kind": "commercial",
        "gemcad_adapter": "allegro",
        "gemcad_feature_flag": "cadence_allegro",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["Cadence SPB 24.1"],
        "verification_evidence": (
            "Live Windows Allegro X / OrCAD attach, SKILL axl* edits,"
            " DRC/stackup queries, and STEP/IDF export"
        ),
        "domains": [
            "ecad",
            "schematic_capture",
            "pcb_layout",
            "high_speed_routing",
            "drc_dfm",
            "ecad_mcad",
        ],
        "best_suited_for": [
            (
                "Multi-layer PCB layout, constraints, stackup, DRC/DFM, and"
                " ECAD-MCAD STEP/IDF exchange"
            ),
            "OrCAD Capture / DE-HDL schematic capture and netlist workflows",
        ],
        "native_formats": [
            ".brd",
            ".mcm",
            ".sip",
            ".dra",
            ".cpm",
            ".csa",
            ".dsn",
            ".opj",
        ],
        "exchange_formats": [
            ".step",
            ".stp",
            ".emn",
            ".emp",
            ".ipc2581",
            ".odb",
            ".gbr",
            ".dxf",
            ".pdf",
        ],
        "license_service": "Cadence FlexNet license (CDS_LIC_FILE)",
        "provisioning_path": (
            "Install Cadence SPB / Allegro X on a local or paired Windows host"
        ),
    },
    {
        "id": "siemens_nx",
        "display_name": "Siemens NX + Simcenter Nastran",
        "vendor": "Siemens Digital Industries Software",
        "tier_kind": "commercial",
        "gemcad_adapter": "nx",
        "gemcad_feature_flag": "siemens_nx",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["Siemens NX 2412"],
        "verification_evidence": (
            "Live Windows NXOpen Python runs (B-Rep, expressions, drawings,"
            " STEP export)"
        ),
        "domains": [
            "mcad",
            "surfacing",
            "assemblies",
            "drawings_gdt",
            "fea",
            "cam",
        ],
        "best_suited_for": [
            (
                "Precision mechanical assemblies, complex Class-A surfacing,"
                " and parametric NXOpen automation (.prt)"
            ),
            "Manufacturing drawings and neutral STEP/Parasolid handoffs",
        ],
        "native_formats": [".prt"],
        "exchange_formats": [
            ".step",
            ".stp",
            ".x_t",
            ".x_b",
            ".iges",
            ".stl",
            ".jt",
            ".dxf",
            ".pdf",
        ],
        "license_service": (
            "Siemens Salt / FlexNet license (SPLM_LICENSE_SERVER)"
        ),
        "provisioning_path": (
            "Install Siemens NX on a local or paired Windows workstation"
        ),
    },
    {
        "id": "ptc_creo",
        "display_name": "PTC Creo Parametric + Creo Simulate",
        "vendor": "PTC",
        "tier_kind": "commercial",
        "gemcad_adapter": "creo",
        "gemcad_feature_flag": "ptc_creo",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["PTC Creo 10.0"],
        "verification_evidence": (
            "Live Windows Creo Parametric COM/VB API attach, parameter edits,"
            " B-Rep inspection, and STEP/drawing export"
        ),
        "domains": [
            "mcad",
            "assemblies",
            "sheet_metal",
            "drawings_gdt",
            "fea",
            "pdm",
        ],
        "best_suited_for": [
            (
                "Parametric parts, sheet metal, family tables, and large"
                " assemblies (.prt.<N>/.asm.<N>)"
            ),
            "Native Creo Simulate FEA and Windchill PLM/PDM integration",
        ],
        "native_formats": [".prt", ".asm", ".drw"],
        "exchange_formats": [
            ".step",
            ".stp",
            ".iges",
            ".pvz",
            ".stl",
            ".dxf",
            ".pdf",
        ],
        "license_service": "PTC FlexNet license (PTC_D_LICENSE_FILE)",
        "provisioning_path": (
            "Install PTC Creo Parametric on a local or paired Windows host"
        ),
    },
    {
        "id": "ptc_onshape",
        "display_name": "PTC Onshape Cloud CAD (REST API + FeatureScript)",
        "vendor": "PTC",
        "tier_kind": "commercial",
        "gemcad_adapter": "onshape",
        "gemcad_feature_flag": "onshape",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["Onshape REST API v6/v10"],
        "verification_evidence": (
            "Live Onshape cloud REST API runs (Part Studios, Variable Studios,"
            " FeatureScript, Assemblies, STEP/STL export)"
        ),
        "domains": [
            "mcad",
            "assemblies",
            "cloud_cad",
            "parametric_featurescript",
            "drawings_gdt",
        ],
        "best_suited_for": [
            (
                "Zero-Windows cloud-native parametric CAD on"
                " https://cad.onshape.com or enterprise Onshape tenants"
            ),
            (
                "Variable Studios, native features, FeatureScript evaluation,"
                " kinematic assemblies, and STEP/Parasolid/STL exchange"
            ),
        ],
        "native_formats": [".onshape_url"],
        "exchange_formats": [
            ".step",
            ".stp",
            ".x_t",
            ".stl",
            ".gltf",
            ".glb",
            ".dxf",
            ".pdf",
        ],
        "license_service": (
            "Onshape API keys or OAuth2 (https://cad.onshape.com)"
        ),
        "provisioning_path": (
            "Configure ONSHAPE_ACCESS_KEY / ONSHAPE_SECRET_KEY or"
            " ~/.onshape_client_config.yaml"
        ),
    },
    {
        "id": "autodesk_suite",
        "display_name": "Autodesk Inventor / Fusion / AutoCAD",
        "vendor": "Autodesk",
        "tier_kind": "commercial",
        "gemcad_adapter": "autodesk",
        "gemcad_feature_flag": "autodesk_suite",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": (
            "Adapter bridge & unit tests verified; live desktop smoke check"
            " depends on local Autodesk installation"
        ),
        "domains": [
            "mcad",
            "assemblies",
            "drawings_2d",
            "cam",
            "sheet_metal",
        ],
        "best_suited_for": [
            (
                "Autodesk Inventor (.ipt/.iam/.idw), Fusion (.f3d), and"
                " AutoCAD (.dwg/.dxf) workflows"
            ),
        ],
        "native_formats": [".ipt", ".iam", ".idw", ".f3d", ".dwg"],
        "exchange_formats": [".step", ".stp", ".stl", ".dxf", ".pdf"],
        "license_service": "Autodesk Named User / FlexNet license",
        "provisioning_path": (
            "Install Autodesk Inventor, Fusion, or AutoCAD on Windows/macOS"
        ),
    },
    {
        "id": "dassault_catia",
        "display_name": "Dassault Systemes CATIA V5 / 3DEXPERIENCE",
        "vendor": "Dassault Systemes",
        "tier_kind": "commercial",
        "gemcad_adapter": "catia",
        "gemcad_feature_flag": "dassault_catia",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": [
            "3DEXPERIENCE R2026x (B428)",
            "3DEXPERIENCE R2027x On Cloud (B429_Cloud)",
        ],
        "verification_evidence": (
            "Live Windows 11 3DEXPERIENCE R2026x (B428) and R2027x On Cloud"
            " (B429_Cloud) end-to-end verification passed (live attach,"
            " non-destructive Quit/ENOVIA Propagate guards, parametric Part"
            " Design Pad/Pocket/Relations sweep, InertiaService/Measurable"
            " analytical mass/volume parity, CATScript execution, and SQLite"
            " model_db hydration); CATIA V5 (CNEXT.exe) remains pending a V5"
            " host"
        ),
        "domains": ["mcad", "surfacing", "assemblies", "drawings_gdt"],
        "best_suited_for": [
            (
                "Aerospace/automotive surfacing and assemblies"
                " (.CATPart/.CATProduct/.CATDrawing)"
            ),
        ],
        "native_formats": [".catpart", ".catproduct", ".catdrawing"],
        "exchange_formats": [".step", ".stp", ".iges", ".stl", ".3dxml"],
        "license_service": "Dassault DSLS / LUM license",
        "provisioning_path": (
            "Install CATIA V5 or 3DEXPERIENCE on a local or paired Windows host"
        ),
    },
    {
        "id": "altium_designer",
        "display_name": "Altium Designer",
        "vendor": "Altium",
        "tier_kind": "commercial",
        "gemcad_adapter": "altium",
        "gemcad_feature_flag": "altium_designer",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["Altium Designer AD26 (26.11.1)"],
        "verification_evidence": (
            "Live Windows Altium Designer AD26 (26.11.1) X2.EXE headless"
            " DelphiScript execution (PCBServer, SchServer, WS.DM_OpenProject,"
            " DM_Compile) producing verified altium_ad_report.json"
            " (pad_count=17, pin_count=17, body3d_count=1), plus hermetic"
            " project/BOM parser and DelphiScript bridge unit tests"
        ),
        "domains": [
            "ecad",
            "schematic_capture",
            "pcb_layout",
            "ecad_mcad",
        ],
        "best_suited_for": [
            (
                "PCB schematics and layouts (.PrjPcb/.SchDoc/.PcbDoc/.OutJob)"
                " with STEP/Gerber/BOM export"
            ),
        ],
        "native_formats": [".prjpcb", ".schdoc", ".pcbdoc", ".outjob"],
        "exchange_formats": [
            ".step",
            ".stp",
            ".gbr",
            ".ipc2581",
            ".dxf",
            ".csv",
            ".pdf",
        ],
        "license_service": "Altium On-Demand / Standalone license",
        "provisioning_path": (
            "Install Altium Designer on a local or paired Windows workstation"
        ),
    },
    {
        "id": "enterprise_plm",
        "display_name": "Enterprise PLM (Arena / Windchill / Teamcenter REST)",
        "vendor": "PTC / Siemens / Arena",
        "tier_kind": "commercial",
        "gemcad_adapter": "plm",
        "gemcad_feature_flag": "enterprise_plm",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": (
            "REST adapter unit tests verified for Arena, Windchill OData, and"
            " Teamcenter endpoints"
        ),
        "domains": ["plm", "bom", "pdm", "release_management"],
        "best_suited_for": [
            (
                "Read-only BOM lookup, where-used queries, part metadata, and"
                " neutral STEP/PDF downloads via REST APIs"
            ),
        ],
        "native_formats": [".pvz", ".ol"],
        "exchange_formats": [".step", ".stp", ".pdf", ".csv", ".json"],
        "license_service": "Customer PLM REST API credentials",
        "provisioning_path": (
            "Set GEMCAD_ARENA_TOKEN, GEMCAD_WINDCHILL_BASE_URL, or"
            " GEMCAD_TEAMCENTER_BASE_URL"
        ),
    },
    {
        "id": "ansys_electronic_mechanical",
        "display_name": "Ansys Mechanical / Fluent / Electronics Desktop",
        "vendor": "Ansys",
        "tier_kind": "commercial_ecosystem",
        "gemcad_adapter": "cae_solvers",
        "gemcad_feature_flag": "enterprise_cae_solvers",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": (
            "Batch solver adapter unit tests verified; requires local Ansys"
            " install and license"
        ),
        "domains": ["fea", "cfd_thermal", "em_si_pi"],
        "best_suited_for": [
            "High-fidelity structural FEA, CFD thermal, and EM simulation",
        ],
        "native_formats": [".aedt", ".wbpj", ".cdb", ".cas"],
        "exchange_formats": [".step", ".stp", ".s2p", ".s4p", ".csv"],
        "license_service": "Ansys FlexNet license (ANSYSLMD_LICENSE_FILE)",
        "provisioning_path": (
            "Install Ansys and configure ANSYSLMD_LICENSE_FILE"
        ),
    },
    {
        "id": "simcenter_floefd_flotherm",
        "display_name": "Siemens Simcenter FloEFD / FloTHERM",
        "vendor": "Siemens Digital Industries Software",
        "tier_kind": "commercial_ecosystem",
        "gemcad_adapter": "cae_solvers",
        "gemcad_feature_flag": "enterprise_cae_solvers",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": (
            "Batch solver adapter unit tests verified; requires local FloEFD"
            " install"
        ),
        "domains": ["cfd_thermal"],
        "best_suited_for": ["Electronics cooling and conjugate heat transfer"],
        "native_formats": [".fld", ".pdml"],
        "exchange_formats": [".step", ".stp", ".csv"],
        "license_service": "Siemens FlexNet license",
        "provisioning_path": "Install Simcenter FloEFD on Windows/Linux",
    },
    {
        "id": "simulia_abaqus",
        "display_name": "Dassault Systemes SIMULIA Abaqus",
        "vendor": "Dassault Systemes",
        "tier_kind": "commercial_ecosystem",
        "gemcad_adapter": "cae_solvers",
        "gemcad_feature_flag": "enterprise_cae_solvers",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": (
            "Batch solver adapter unit tests verified; requires local Abaqus"
            " install"
        ),
        "domains": ["fea", "nonlinear_mechanics"],
        "best_suited_for": [
            "Nonlinear contact, impact, and drop-test FEA (.inp/.cae)",
        ],
        "native_formats": [".cae", ".odb", ".inp"],
        "exchange_formats": [".step", ".stp", ".inp"],
        "license_service": "SIMULIA FlexNet / DSLS license",
        "provisioning_path": "Install SIMULIA Abaqus and configure license",
    },
    {
        "id": "comsol_multiphysics",
        "display_name": "COMSOL Multiphysics",
        "vendor": "COMSOL",
        "tier_kind": "commercial_ecosystem",
        "gemcad_adapter": "cae_solvers",
        "gemcad_feature_flag": "enterprise_cae_solvers",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": (
            "Batch solver adapter unit tests verified; requires local COMSOL"
            " install"
        ),
        "domains": ["multiphysics", "fea", "cfd_thermal", "em_si_pi"],
        "best_suited_for": ["Coupled multiphysics batch simulations (.mph)"],
        "native_formats": [".mph"],
        "exchange_formats": [".step", ".stp", ".csv"],
        "license_service": "COMSOL license (LMCOMSOL_LICENSE_FILE)",
        "provisioning_path": "Install COMSOL Multiphysics",
    },
    {
        "id": "matlab_simulink",
        "display_name": "MathWorks MATLAB & Simulink",
        "vendor": "MathWorks",
        "tier_kind": "commercial_ecosystem",
        "gemcad_adapter": "cae_solvers",
        "gemcad_feature_flag": "enterprise_cae_solvers",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["MATLAB R2026b (26.2)", "Simulink 26.2 (R2026b)"],
        "verification_evidence": (
            "Live Linux headless `matlab -batch` execution and Simulink `sim()`"
            " model compilation/simulation verified via"
            " comsol_or_matlab_batch_run(strict_real_solve=True)."
        ),
        "domains": ["controls", "signal_processing", "system_modeling"],
        "best_suited_for": [
            "Control loops, kinematics, and Simulink system simulation",
        ],
        "native_formats": [".m", ".slx", ".mdl", ".mat"],
        "exchange_formats": [".csv", ".json", ".c", ".h"],
        "license_service": "MathWorks license (MLM_LICENSE_FILE)",
        "provisioning_path": "Install MATLAB & Simulink",
    },
    {
        "id": "build123d_cadquery",
        "display_name": "Build123d + CadQuery (OpenCASCADE B-Rep Python CAD)",
        "vendor": "Open Source (OCCT / Apache-2.0)",
        "tier_kind": "opensource",
        "gemcad_adapter": "opensource",
        "gemcad_feature_flag": "opensource_mcad",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["Build123d 0.9+", "CadQuery 2.4+", "OCCT 7.7+"],
        "verification_evidence": (
            "Zero-license local Python B-Rep execution, STEP/STL/DXF export,"
            " and manifold geometry verification"
        ),
        "domains": ["mcad", "assemblies", "parametric_code_cad"],
        "best_suited_for": [
            (
                "Zero-license parametric 3D B-Rep modeling, enclosures,"
                " mechanisms, and exact STEP AP214/AP242 exports"
            ),
        ],
        "native_formats": [".py"],
        "exchange_formats": [".step", ".stp", ".stl", ".3mf", ".dxf", ".svg"],
        "license_service": "Zero license required (open source)",
        "provisioning_path": (
            "gemcad_setup(adapter='opensource', install_missing_packages=True)"
        ),
    },
    {
        "id": "freecad_openscad",
        "display_name": "FreeCAD + OpenSCAD",
        "vendor": "Open Source",
        "tier_kind": "opensource",
        "gemcad_adapter": "opensource",
        "gemcad_feature_flag": "opensource_mcad",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["FreeCAD", "OpenSCAD"],
        "verification_evidence": (
            "Zero-license local CLI execution for FreeCAD and OpenSCAD"
        ),
        "domains": ["mcad", "csg", "mesh"],
        "best_suited_for": [
            "FreeCAD (.FCStd) feature-tree CAD and OpenSCAD (.scad) CSG",
        ],
        "native_formats": [".fcstd", ".scad"],
        "exchange_formats": [".step", ".stp", ".stl", ".glb", ".gltf", ".png"],
        "license_service": "Zero license required (open source)",
        "provisioning_path": "Install freecadcmd or openscad on PATH",
    },
    {
        "id": "blender",
        "display_name": "Blender",
        "vendor": "Open Source",
        "tier_kind": "opensource",
        "gemcad_adapter": "opensource",
        "gemcad_feature_flag": "opensource_mcad",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["Blender 5.0"],
        "verification_evidence": (
            "Headless CLI studio, .blend round-trip, and .glb export verified;"
            " BYO Blender Lab MCP proxy"
        ),
        "domains": ["mesh", "rendering", "3d_scene"],
        "best_suited_for": [
            "Blender (.blend) editing, Cycles/EEVEE renders, STEP/XCAF handoff",
        ],
        "native_formats": [".blend"],
        "exchange_formats": [".step", ".stl", ".obj", ".glb", ".fbx", ".usd"],
        "license_service": "Zero license required (GPL subprocess)",
        "provisioning_path": (
            "Install blender (BLENDER_PATH); optional Blender Lab MCP"
        ),
    },
    {
        "id": "solidcraft",
        "display_name": "SolidCraft Parametric B-Rep CAD",
        "vendor": "Open Source / Desktop",
        "tier_kind": "opensource",
        "gemcad_adapter": "opensource",
        "gemcad_feature_flag": "opensource_mcad",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": "Bridge CLI discovery and unit tests verified",
        "domains": ["mcad", "parametric_code_cad"],
        "best_suited_for": ["SolidCraft parametric B-Rep models"],
        "native_formats": [".solidcraft", ".scraft"],
        "exchange_formats": [".step", ".stp", ".stl"],
        "license_service": "Local SolidCraft installation",
        "provisioning_path": "Install SolidCraft CLI or desktop app",
    },
    {
        "id": "kicad_ngspice",
        "display_name": "KiCad + Ngspice",
        "vendor": "Open Source",
        "tier_kind": "opensource",
        "gemcad_adapter": "opensource",
        "gemcad_feature_flag": "opensource_ecad_spice",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["KiCad 8/9/10", "Ngspice"],
        "verification_evidence": (
            "Zero-license KiCad PCB/schematic CLI, DRC, Gerber/STEP export,"
            " and Ngspice batch transient/AC/DC simulation"
        ),
        "domains": [
            "ecad",
            "schematic_capture",
            "pcb_layout",
            "spice_analog",
            "drc_dfm",
        ],
        "best_suited_for": [
            (
                "Zero-license PCB layout (.kicad_pcb), schematics"
                " (.kicad_sch), ERC/DRC, and SPICE circuit simulation"
            ),
        ],
        "native_formats": [".kicad_pcb", ".kicad_sch", ".kicad_pro", ".cir"],
        "exchange_formats": [".step", ".stp", ".gbr", ".dxf", ".svg", ".raw"],
        "license_service": "Zero license required (open source)",
        "provisioning_path": "Install kicad-cli and ngspice on PATH",
    },
    {
        "id": "ltspice",
        "display_name": "LTspice (Analog Devices Headless Batch SPICE)",
        "vendor": "Analog Devices",
        "tier_kind": "freeware",
        "gemcad_adapter": "altium",
        "gemcad_feature_flag": "altium_designer",
        "verification_tier": VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL,
        "verified_versions": [],
        "verification_evidence": (
            "Batch wrapper and .log/.raw parser unit tests verified"
        ),
        "domains": ["spice_analog", "power_electronics", "ecad"],
        "best_suited_for": [
            "Headless SPICE transient, AC, DC, and .meas verification",
        ],
        "native_formats": [".asc", ".asy", ".raw"],
        "exchange_formats": [".cir", ".sp", ".net", ".log", ".raw"],
        "license_service": "Zero license required (Analog Devices freeware)",
        "provisioning_path": (
            "Install Analog Devices LTspice or set GEMCAD_LTSPICE_BIN"
        ),
    },
    {
        "id": "calculix_gmsh_mujoco",
        "display_name": "CalculiX FEA + Gmsh + MuJoCo",
        "vendor": "Open Source",
        "tier_kind": "opensource",
        "gemcad_adapter": "opensource",
        "gemcad_feature_flag": "opensource_cae_fea",
        "verification_tier": VERIFICATION_TIER_VERIFIED_LIVE,
        "verified_versions": ["CalculiX ccx", "Gmsh 4+", "MuJoCo 3+"],
        "verification_evidence": (
            "Zero-license STEP-to-tet-mesh CalculiX static/modal/thermal FEA"
            " and MuJoCo rigid-body simulation"
        ),
        "domains": ["fea", "meshing", "robotics_physics"],
        "best_suited_for": [
            (
                "Zero-license structural/thermal/modal FEA on STEP geometry"
                " and rigid-body robotics dynamics"
            ),
        ],
        "native_formats": [".inp", ".msh", ".xml"],
        "exchange_formats": [".step", ".stp", ".frd", ".vtu", ".stl"],
        "license_service": "Zero license required (open source)",
        "provisioning_path": (
            "Install ccx and gemcad_setup(adapter='opensource',"
            " install_missing_packages=True)"
        ),
    },
)


def _load_corp_inventory() -> tuple[dict[str, Any], ...]:
  """Loads Google corporate Tier 3 inventory via corp_overlay when internal."""
  corp_inv = corp_overlay.load_corp_module("corp_inventory")
  if corp_inv is not None and hasattr(
      corp_inv, "GOOGLE_CORP_ENGINEERING_INVENTORY"
  ):
    return tuple(corp_inv.GOOGLE_CORP_ENGINEERING_INVENTORY)
  return PUBLIC_SUPPORTED_ECOSYSTEM_INVENTORY


# Populated dynamically from optional_enterprise_overlay when running internally,
# falling back to PUBLIC_SUPPORTED_ECOSYSTEM_INVENTORY in external mode.
GOOGLE_CORP_ENGINEERING_INVENTORY: tuple[dict[str, Any], ...] = (
    _load_corp_inventory()
)


def _get_active_inventory() -> tuple[dict[str, Any], ...]:
  """Returns the active tool inventory for external or internal mode."""
  if corp_overlay.is_external_mode():
    return PUBLIC_SUPPORTED_ECOSYSTEM_INVENTORY
  corp_inv = corp_overlay.load_corp_module("corp_inventory")
  if corp_inv is not None and hasattr(
      corp_inv, "GOOGLE_CORP_ENGINEERING_INVENTORY"
  ):
    return tuple(corp_inv.GOOGLE_CORP_ENGINEERING_INVENTORY)
  return GOOGLE_CORP_ENGINEERING_INVENTORY


def validate_inventory_verification_metadata(
    inventory: Sequence[Mapping[str, Any]] | None = None,
) -> list[str]:
  """Validates verification-tier invariants across the tool inventory."""
  items = _get_active_inventory() if inventory is None else inventory
  errors: list[str] = []
  for entry in items:
    tid = str(entry.get("id") or "<unknown>")
    tier = str(entry.get("verification_tier") or "")
    adapter = str(entry.get("gemcad_adapter") or "").strip()
    versions = entry.get("verified_versions")
    evidence = str(entry.get("verification_evidence") or "").strip()
    if tier not in VALID_VERIFICATION_TIERS:
      errors.append(f"{tid}: invalid verification_tier {tier!r}")
      continue
    if not adapter and tier != VERIFICATION_TIER_INVENTORY_ONLY:
      errors.append(
          f"{tid}: empty gemcad_adapter must use"
          f" {VERIFICATION_TIER_INVENTORY_ONLY!r}, got {tier!r}"
      )
    if adapter and tier == VERIFICATION_TIER_INVENTORY_ONLY:
      errors.append(
          f"{tid}: adapter {adapter!r} cannot use"
          f" {VERIFICATION_TIER_INVENTORY_ONLY!r}"
      )
    if tier == VERIFICATION_TIER_VERIFIED_LIVE:
      if not isinstance(versions, (list, tuple)) or not versions:
        errors.append(
            f"{tid}: verified_live entry must list non-empty verified_versions"
        )
      if not evidence:
        errors.append(
            f"{tid}: verified_live entry must include verification_evidence"
        )
    elif not evidence:
      errors.append(f"{tid}: missing verification_evidence")
  return errors


_EXT_TO_TOOL_AFFINITY: dict[str, tuple[str, str]] = {
    ".sldprt": ("solidworks", "SOLIDWORKS Part"),
    ".sldasm": ("solidworks", "SOLIDWORKS Assembly"),
    ".slddrw": ("solidworks", "SOLIDWORKS Drawing"),
    ".catpart": ("dassault_catia", "CATIA V5 / 3DEXPERIENCE Part"),
    ".catproduct": (
        "dassault_catia",
        "CATIA V5 / 3DEXPERIENCE Product Assembly",
    ),
    ".catdrawing": ("dassault_catia", "CATIA V5 / 3DEXPERIENCE Drawing"),
    ".3dxml": ("dassault_catia", "Dassault 3DEXPERIENCE 3DXML"),
    ".cgr": ("dassault_catia", "CATIA Graphical Representation"),
    ".ipt": ("autodesk_suite", "Autodesk Inventor Part"),
    ".iam": ("autodesk_suite", "Autodesk Inventor Assembly"),
    ".idw": ("autodesk_suite", "Autodesk Inventor Drawing"),
    ".f3d": ("autodesk_suite", "Autodesk Fusion Archive"),
    ".dwg": ("autodesk_suite", "AutoCAD DWG Drawing"),
    ".brd": ("cadence_allegro", "Cadence Allegro Board"),
    ".mcm": ("cadence_allegro", "Cadence Allegro Multi-Chip Module"),
    ".sip": ("cadence_allegro", "Cadence Allegro SiP"),
    ".dra": ("cadence_allegro", "Cadence Allegro Footprint Drawing"),
    ".cpm": ("cadence_allegro", "Cadence DE-HDL Project Manager"),
    ".csa": ("cadence_allegro", "Cadence ConceptHDL Schematic Sheet"),
    ".cscr": ("cadence_allegro", "Cadence ConceptHDL Batch Script"),
    ".dsn": ("cadence_allegro", "OrCAD Capture Schematic Design"),
    ".opj": ("cadence_allegro", "OrCAD Capture Project"),
    ".olb": ("cadence_allegro", "OrCAD Capture Symbol Library"),
    ".dcf": ("cadence_allegro", "Cadence Constraint Manager Database"),
    ".prjpcb": ("altium_designer", "Altium Designer PCB Project"),
    ".schdoc": ("altium_designer", "Altium Designer Schematic Sheet"),
    ".pcbdoc": ("altium_designer", "Altium Designer PCB Document"),
    ".outjob": ("altium_designer", "Altium Designer Output Job"),
    ".asc": ("ltspice", "LTspice Schematic"),
    ".fcstd": ("freecad_openscad", "FreeCAD Document"),
    ".scad": ("freecad_openscad", "OpenSCAD CSG Script"),
    ".solidcraft": ("solidcraft", "SolidCraft Parametric B-Rep Design"),
    ".scraft": ("solidcraft", "SolidCraft Parametric B-Rep Design"),
    ".blend": ("blender", "Blender Studio Scene"),
    ".glb": ("freecad_openscad", "glTF 2.0 Binary 3D Asset"),
    ".gltf": ("freecad_openscad", "glTF 2.0 3D Asset"),
    ".kicad_pcb": ("kicad_ngspice", "KiCad PCB Layout"),
    ".kicad_sch": ("kicad_ngspice", "KiCad Schematic"),
    ".kicad_pro": ("kicad_ngspice", "KiCad Project"),
    ".cir": ("kicad_ngspice", "SPICE Netlist"),
    ".sp": ("kicad_ngspice", "SPICE Netlist"),
    ".inp": ("calculix_gmsh_mujoco", "CalculiX / Abaqus FEA Deck"),
    ".aedt": (
        "ansys_electronic_mechanical",
        "Ansys Electronics Desktop Project",
    ),
    ".wbpj": ("ansys_electronic_mechanical", "Ansys Workbench Project"),
    ".cdb": ("ansys_electronic_mechanical", "Ansys MAPDL Mesh/Database"),
    ".cas": ("ansys_electronic_mechanical", "Ansys Fluent Case"),
    ".fld": ("simcenter_floefd_flotherm", "Simcenter FloEFD CFD Project"),
    ".pdml": ("simcenter_floefd_flotherm", "Simcenter FloTHERM Thermal Model"),
    ".cae": ("simulia_abaqus", "SIMULIA Abaqus/CAE Database"),
    ".odb": ("simulia_abaqus", "SIMULIA Abaqus Output Database"),
    ".hm": ("altair_hyperworks", "Altair HyperMesh Model"),
    ".fem": ("altair_hyperworks", "Altair OptiStruct FEA Deck"),
    ".ansa": ("beta_cae_ansa_meta", "BETA CAE ANSA Pre-Processor Database"),
    ".mph": ("comsol_multiphysics", "COMSOL Multiphysics Model"),
    ".m": ("matlab_simulink", "MATLAB Script / Function"),
    ".slx": ("matlab_simulink", "Simulink Model"),
    ".mdl": ("matlab_simulink", "Simulink Legacy Model"),
    ".mat": ("matlab_simulink", "MATLAB Workspace Data"),
    ".rvt": ("autodesk_revit_bim360", "Autodesk Revit BIM Project"),
    ".rfa": ("autodesk_revit_bim360", "Autodesk Revit Family"),
    ".nwd": ("autodesk_revit_bim360", "Autodesk Navisworks Published Model"),
    ".nwc": ("autodesk_revit_bim360", "Autodesk Navisworks Cache"),
    ".ifc": ("autodesk_revit_bim360", "ISO-16739 IFC OpenBIM Model"),
    ".3dm": ("rhino_grasshopper", "Rhino 3D OpenNURBS Model"),
    ".gh": ("rhino_grasshopper", "Grasshopper Parametric Definition"),
    ".ghx": ("rhino_grasshopper", "Grasshopper XML Definition"),
    ".wire": ("autodesk_alias", "Autodesk Alias Class-A Surface Model"),
    ".bip": ("keyshot", "KeyShot Studio CMF Scene"),
    ".ksp": ("keyshot", "KeyShot Package Archive"),
    ".zmx": ("zemax_opticstudio_lighttools", "Zemax OpticStudio Lens Design"),
    ".zar": ("zemax_opticstudio_lighttools", "Zemax OpticStudio Archive"),
    ".lts": (
        "zemax_opticstudio_lighttools",
        "Synopsys LightTools Optical Model",
    ),
    ".step": ("neutral_brep", "ISO-10303 STEP 3D B-Rep"),
    ".stp": ("neutral_brep", "ISO-10303 STEP 3D B-Rep"),
    ".emn": ("neutral_ecad_mcad", "IDF 3.0 Board Outline/Placement"),
    ".emp": ("neutral_ecad_mcad", "IDF 3.0 Component Library"),
    ".dxf": ("neutral_2d_profile", "DXF 2D Profile / Outline"),
    ".stl": ("neutral_mesh", "STL Triangulated Surface Mesh"),
    ".3mf": ("neutral_mesh", "3MF Manufacturing Mesh"),
}

_CREO_VERSIONED_FILE_RE = re.compile(
    r"^.+\.(prt|asm|drw)(?:\.(\d+))?$", re.IGNORECASE
)


def _is_loopback_tcp_open(
    port: int, timeout_s: float = _LOOPBACK_TCP_CONNECT_TIMEOUT_S
) -> bool:
  """Returns True if `127.0.0.1:<port>` accepts TCP within `timeout_s`."""
  if int(port) <= 0:
    return False
  try:
    with socket.create_connection(
        ("127.0.0.1", int(port)), timeout=max(0.02, float(timeout_s))
    ):
      return True
  except OSError:
    return False


def _http_quick_health(
    port: int,
    timeout_s: float = 0.25,
    *,
    auth_env_keys: Sequence[str] | None = None,
) -> dict[str, Any] | None:
  """Fast non-blocking loopback `/health` check that never wakes/spawns processes."""
  if int(port) <= 0:
    return None
  connect_timeout = min(
      _LOOPBACK_TCP_CONNECT_TIMEOUT_S, max(0.02, float(timeout_s))
  )
  conn = http_client.HTTPConnection(
      "127.0.0.1", int(port), timeout=connect_timeout
  )
  try:
    conn.connect()
    if conn.sock is not None:
      conn.sock.settimeout(max(connect_timeout, float(timeout_s)))
    # pylint: disable=protected-access
    auth_headers = (
        windows_bootstrap._loopback_auth_headers(auth_env_keys)
        if auth_env_keys is not None
        else windows_bootstrap._loopback_auth_headers()
    )
    # pylint: enable=protected-access
    if auth_headers:
      conn.request("GET", "/health", headers=auth_headers)
    else:
      conn.request("GET", "/health")
    resp = conn.getresponse()
    raw = resp.read()
    if resp.status == 200:
      data = json.loads(raw.decode("utf-8", "replace"))
      return data if isinstance(data, dict) else None
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  finally:
    with contextlib.suppress(Exception):
      conn.close()
  return None


def _parse_url_port(raw_url: str) -> int:
  """Extracts a valid TCP port from a URL string, or returns 0."""
  cleaned = (raw_url or "").strip()
  if not cleaned:
    return 0
  try:
    port = urllib.parse.urlparse(cleaned).port
  except ValueError:
    return 0
  return int(port) if port and 1 <= int(port) <= 65535 else 0


def _resolve_local_fusion_mcp_port(
    *,
    precomputed_adapters: Mapping[str, Any] | None = None,
    home_dir: pathlib.Path | None = None,
) -> int:
  """Resolves Autodesk Fusion's local MCP loopback port without subprocesses."""
  for env_key in ("GEMCAD_FUSION_MCP_URL", "GEMCAD_FUSION_URL"):
    env_port = _parse_url_port(os.environ.get(env_key, ""))
    if env_port > 0:
      return env_port

  default_adp_port = 0
  if isinstance(precomputed_adapters, Mapping):
    adsk_adp = precomputed_adapters.get("autodesk")
    if isinstance(adsk_adp, Mapping):
      adp_port = _parse_url_port(str(adsk_adp.get("fusion_mcp_url") or ""))
      if adp_port > 0 and adp_port != _DEFAULT_FUSION_MCP_PORT:
        return adp_port
      default_adp_port = adp_port

  base_home = home_dir if home_dir is not None else pathlib.Path.home()
  opt_roots: list[pathlib.Path] = []
  appdata = os.environ.get("APPDATA", "").strip()
  if appdata:
    opt_roots.append(
        pathlib.Path(appdata) / "Autodesk" / "Neutron Platform" / "Options"
    )
  opt_roots.extend((
      base_home
      / "Library"
      / "Application Support"
      / "Autodesk"
      / "Neutron Platform"
      / "Options",
      base_home
      / "Library"
      / "Containers"
      / "com.autodesk.mas.fusion360"
      / "Data"
      / "Library"
      / "Application Support"
      / "Autodesk"
      / "Neutron Platform"
      / "Options",
  ))
  for opt_root in opt_roots:
    try:
      if not opt_root.is_dir():
        continue
    except OSError:
      continue
    xml_cands: list[pathlib.Path] = []
    with contextlib.suppress(OSError):
      for sub in sorted(opt_root.iterdir()):
        try:
          if sub.is_dir():
            xml_cands.append(sub / "NMachineSpecificOptions.xml")
        except OSError:
          continue
    xml_cands.append(opt_root / "NMachineSpecificOptions.xml")
    for xml_path in xml_cands:
      try:
        if not xml_path.is_file():
          continue
        raw = xml_path.read_bytes()
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
          txt = raw.decode("utf-16", errors="ignore")
        elif len(raw) >= 2 and raw[0] == 0x3C and raw[1] == 0x00:
          txt = raw.decode("utf-16-le", errors="ignore")
        else:
          txt = raw.decode("utf-8", errors="ignore")
        match = _FUSION_MCP_PORT_RE.search(txt)
        if match:
          port = int(match.group(1))
          if 1024 <= port <= 65535:
            return port
      except (OSError, ValueError):
        continue

  dyn_ports = gemcad_uplink.resolve_linux_service_ports("fusion_mcp", ())
  if dyn_ports:
    return int(dyn_ports[0])
  return default_adp_port or _DEFAULT_FUSION_MCP_PORT


def _probe_fusion_mcp_http(port: int, timeout_s: float = 0.5) -> bool:
  """Verifies an HTTP server responds on Fusion's local MCP port.

  Requires a non-5xx HTTP status line so idle SSH `-L 27182` tunnels (EOF) and
  `LinuxUplinkBroker` gateway error responses (`502`/`503`/`504`) do not
  false-positive as a live Fusion MCP session.

  Args:
    port: Loopback TCP port to probe.
    timeout_s: Maximum socket read timeout in seconds.

  Returns:
    True if loopback responds with an `HTTP/` status code < 500, False
    otherwise.
  """
  port_num = int(port)
  if not 1 <= port_num <= 65535:
    return False
  eff_t = max(0.05, float(timeout_s))
  req = (
      f"GET /mcp HTTP/1.0\r\nHost: 127.0.0.1:{port_num}\r\n"
      "Connection: close\r\n\r\n"
  ).encode("ascii")
  try:
    with socket.create_connection(
        ("127.0.0.1", port_num),
        timeout=min(_LOOPBACK_TCP_CONNECT_TIMEOUT_S, eff_t),
    ) as sock:
      sock.settimeout(eff_t)
      sock.sendall(req)
      head = sock.recv(64)
    if not head.startswith(b"HTTP/"):
      return False
    status_line = head.split(b"\r\n", 1)[0].split(b"\n", 1)[0]
    parts = status_line.split(None, 2)
    if len(parts) < 2:
      return False
    status_code = int(parts[1])
    return 100 <= status_code < 500
  except (OSError, ValueError):
    return False


def _find_tool_binary(name: str) -> str:
  """Resolves `name` on `$PATH` or `~/.local/bin/<name>`."""
  use_cache = not bool(os.environ.get("TEST_TMPDIR"))
  now = time.monotonic()
  if use_cache:
    hit_cached = _CACHED_TOOL_BINARIES.get(name)
    if (
        hit_cached is not None
        and (now - hit_cached[0]) < _LANDSCAPE_CACHE_TTL_S
    ):
      return hit_cached[1]
  hit = solidcraft_bridge.safe_which(name, which_fn=shutil.which)
  resolved = ""
  if hit:
    resolved = hit
  else:
    local_cand = pathlib.Path.home() / ".local" / "bin" / name
    if local_cand.is_file() and os.access(local_cand, os.X_OK):
      resolved = str(local_cand)
  if use_cache:
    _CACHED_TOOL_BINARIES[name] = (now, resolved)
  return resolved


def _probe_local_opensource_install() -> dict[str, Any]:
  """Probes installed open-source CAD/ECAD/CAE binaries & isolated Python venv."""
  use_cache = not bool(os.environ.get("TEST_TMPDIR"))
  now = time.monotonic()
  if use_cache:
    cached = _CACHED_LOCAL_PROBES.get("opensource")
    if cached is not None and (now - cached[0]) < _LANDSCAPE_CACHE_TTL_S:
      return cached[1]

  venv_py = occt_env.resolve_occt_python()

  py_pkgs: dict[str, bool] = {}
  if venv_py:
    try:
      env = dict(os.environ)
      env["PYTHONSAFEPATH"] = "1"
      env["PYTHONUTF8"] = "1"
      proc = subprocess.run(
          [
              venv_py,
              "-c",
              (
                  "import sys; sys.path[:] = [p for p in sys.path if p not in"
                  " ('', '.')]; import importlib.util, json;"
                  " mods=['build123d','cadquery','gmsh','EasyFEA','mujoco','coacd','trimesh','manifold3d','pyvista','kiutils','skidl','PySpice','ezdxf'];"
                  " print(json.dumps({m: importlib.util.find_spec(m) is not"
                  " None for m in mods}))"
              ),
          ],
          cwd=os.path.dirname(venv_py) or None,
          env=env,
          stdin=subprocess.DEVNULL,
          check=False,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=3.0,
      )
      if proc.returncode == 0 and proc.stdout.strip():
        py_pkgs = json.loads(proc.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, subprocess.SubprocessError):
      py_pkgs = {}
  else:
    for mod_name in ("build123d", "cadquery", "trimesh", "gmsh"):
      py_pkgs[mod_name] = importlib.util.find_spec(mod_name) is not None

  clis = {
      "freecadcmd": _find_tool_binary("freecadcmd"),
      "kicad_cli": _find_tool_binary("kicad-cli"),
      "ngspice": _find_tool_binary("ngspice"),
      "ccx": _find_tool_binary("ccx"),
      "openscad": _find_tool_binary("openscad"),
      "blender": (
          blender_mcp_bridge.find_blender_binary()
          or _find_tool_binary("blender")
      ),
  }
  result = {
      "venv_python": venv_py,
      "python_packages": py_pkgs,
      "cli_binaries": {k: v for k, v in clis.items() if v},
      "missing_cli_binaries": [k for k, v in clis.items() if not v],
      "build123d_or_cadquery_ready": bool(
          py_pkgs.get("build123d") or py_pkgs.get("cadquery")
      ),
      "freecad_or_openscad_ready": bool(clis["freecadcmd"] or clis["openscad"]),
      "blender_ready": bool(clis["blender"]),
      "kicad_or_ngspice_ready": bool(clis["kicad_cli"] or clis["ngspice"]),
      "calculix_gmsh_ready": bool(clis["ccx"] and py_pkgs.get("gmsh")),
      "mujoco_ready": bool(py_pkgs.get("mujoco")),
  }
  if use_cache:
    _CACHED_LOCAL_PROBES["opensource"] = (now, result)
  return result


def _opensource_probe_from_precomputed_adapter(
    os_adapter_status: Mapping[str, Any],
) -> dict[str, Any] | None:
  """Derives `local_opensource_probe` from an already-collected adapter status."""
  caps_sum = os_adapter_status.get("capabilities_summary")
  if not isinstance(caps_sum, Mapping) or "available_kernels" not in caps_sum:
    return None
  avail = set(str(k) for k in caps_sum.get("available_kernels") or ())
  cli_bins: dict[str, str] = {}
  for cli_key, kern_key, bin_name in (
      ("freecadcmd", "freecad", "freecadcmd"),
      ("kicad_cli", "kicad", "kicad-cli"),
      ("ngspice", "ngspice", "ngspice"),
      ("ccx", "calculix_ccx", "ccx"),
      ("openscad", "openscad", "openscad"),
      ("blender", "blender", "blender"),
  ):
    if kern_key in avail:
      if cli_key == "blender":
        cli_bins[cli_key] = (
            blender_mcp_bridge.find_blender_binary()
            or _find_tool_binary(bin_name)
            or bin_name
        )
      else:
        cli_bins[cli_key] = _find_tool_binary(bin_name) or bin_name
  missing_clis = [
      k
      for k in (
          "freecadcmd",
          "kicad_cli",
          "ngspice",
          "ccx",
          "openscad",
          "blender",
      )
      if k not in cli_bins
  ]
  return {
      "venv_python": str(os_adapter_status.get("venv_python") or ""),
      "python_packages": {
          "build123d": "build123d" in avail,
          "cadquery": "cadquery" in avail,
          "gmsh": "gmsh" in avail,
          "trimesh": "trimesh_manifold3d" in avail,
      },
      "cli_binaries": cli_bins,
      "missing_cli_binaries": missing_clis,
      "build123d_or_cadquery_ready": bool(
          "build123d" in avail or "cadquery" in avail
      ),
      "freecad_or_openscad_ready": bool(
          "freecad" in avail or "openscad" in avail
      ),
      "blender_ready": "blender" in avail,
      "kicad_or_ngspice_ready": bool("kicad" in avail or "ngspice" in avail),
      "calculix_gmsh_ready": bool("calculix_ccx" in avail and "gmsh" in avail),
      "mujoco_ready": "mujoco" in avail,
      "reused_precomputed_adapter": True,
  }


def _extract_worker_probe_from_adapter_status(
    adp_status: Mapping[str, Any],
) -> dict[str, Any] | None:
  """Extracts live worker `/health` state from precomputed adapter status."""
  top_health = adp_status.get("health")
  if isinstance(top_health, Mapping) and top_health.get("status") == "ok":
    return {
        "port": int(adp_status.get("port") or top_health.get("port") or 0),
        "health": dict(top_health),
    }
  pools = adp_status.get("worker_pools")
  if isinstance(pools, Mapping):
    for pool_name in ("cloudtop", "xbox", *sorted(pools.keys())):
      pool_info = pools.get(pool_name)
      if not isinstance(pool_info, Mapping):
        continue
      slots = pool_info.get("slots") or pool_info.get("workers")
      if not isinstance(slots, Sequence):
        continue
      for slot in slots:
        if isinstance(slot, Mapping) and slot.get("status") == "ok":
          port = int(slot.get("local_port") or slot.get("port") or 0)
          return {"port": port, "health": dict(slot)}
  return None


def _scan_directory_file_signals(
    target_dir: str,
    *,
    max_entries: int = 250,
) -> dict[str, Any]:
  """Safely inspects one project directory (never recursing across Google3)."""
  cleaned = (target_dir or "").strip()
  if not cleaned:
    return {"scanned_dir": "", "file_counts_by_ext": {}, "matched_tools": []}

  p = pathlib.Path(cleaned).expanduser()
  if not p.is_dir():
    return {
        "scanned_dir": str(p),
        "exists": False,
        "file_counts_by_ext": {},
        "matched_tools": [],
    }

  # Never scan monorepo roots such as .../google3 directly unless narrowed.
  if p.name == "google3" and (p / "WORKSPACE").exists():
    return {
        "scanned_dir": str(p),
        "skipped_monorepo_root": True,
        "file_counts_by_ext": {},
        "matched_tools": [],
    }

  ext_counts: dict[str, int] = {}
  sample_files: list[str] = []
  matched_tools: set[str] = set()
  has_windchill_wf = False
  has_git_repo = (p / ".git").exists()
  has_allegro_lock = False

  try:
    for idx, entry in enumerate(p.iterdir()):
      if idx >= max_entries:
        break
      ename = entry.name
      if ename == ".wf":
        has_windchill_wf = True
        matched_tools.add("ptc_creo")
        continue
      if not entry.is_file():
        continue
      low = ename.lower()
      if low.endswith(".lck"):
        has_allegro_lock = True
      creo_m = _CREO_VERSIONED_FILE_RE.match(ename)
      if creo_m:
        ext_key = f".{creo_m.group(1).lower()}"
        if creo_m.group(2):
          matched_tools.add("ptc_creo")
          ext_key = f"{ext_key}.<N>"
        else:
          matched_tools.update({"ptc_creo", "siemens_nx"})
        ext_counts[ext_key] = ext_counts.get(ext_key, 0) + 1
        if len(sample_files) < 20:
          sample_files.append(ename)
        continue
      suffix = pathlib.Path(low).suffix
      if suffix in _EXT_TO_TOOL_AFFINITY:
        tool_id, _ = _EXT_TO_TOOL_AFFINITY[suffix]
        ext_counts[suffix] = ext_counts.get(suffix, 0) + 1
        if suffix == ".inp":
          matched_tools.update({"simulia_abaqus", "calculix_gmsh_mujoco"})
        elif not tool_id.startswith("neutral_"):
          matched_tools.add(tool_id)
        if len(sample_files) < 20:
          sample_files.append(ename)
  except OSError:
    pass

  return {
      "scanned_dir": str(p),
      "exists": True,
      "file_counts_by_ext": ext_counts,
      "sample_engineering_files": sorted(sample_files),
      "matched_tools": sorted(matched_tools),
      "has_windchill_cache": has_windchill_wf,
      "has_git_repo": has_git_repo,
      "has_allegro_lck_file": has_allegro_lock,
  }


_COMMERCIAL_GEMCAD_SUITES = frozenset({
    "solidworks",
    "siemens_nx",
    "ptc_creo",
    "cadence_allegro",
    "altium_designer",
    "autodesk_suite",
    "dassault_catia",
})

_COMMERCIAL_TIER_KINDS = frozenset({
    "commercial",
    "commercial_corp_inventory",
    "commercial_ecosystem",
})

_ENTERPRISE_CAE_CLI_CANDIDATES: Mapping[str, tuple[str, ...]] = (
    types.MappingProxyType({
        "ansys_electronic_mechanical": (
            "ansys261",
            "ansys252",
            "ansys251",
            "ansys242",
            "mapdl",
            "fluent",
            "ansysedt",
        ),
        "simcenter_floefd_flotherm": (
            "efdsolver",
            "run-FloEFD.sh",
            "submit_floefd",
        ),
        "simulia_abaqus": ("abaqus",),
        "comsol_multiphysics": ("comsol", "comsolbatch"),
        "matlab_simulink": ("matlab",),
    })
)

_ENTERPRISE_CAE_LICENSE_ENVS: Mapping[str, tuple[str, ...]] = (
    types.MappingProxyType({
        "ansys_electronic_mechanical": (
            "ANSYSLMD_LICENSE_FILE",
            "AWP_ROOT261",
            "AWP_ROOT252",
            "AWP_ROOT251",
            "AWP_ROOT242",
        ),
        "simulia_abaqus": ("ABAQUSLM_LICENSE_FILE", "DSLS_CONFIG"),
        "comsol_multiphysics": ("LMCOMSOL_LICENSE_FILE",),
        "matlab_simulink": ("MLM_LICENSE_FILE",),
    })
)


class _LocalWindowsProProbe(TypedDict):
  """Structured local Windows desktop Pro CAD/ECAD install & folder probe."""

  is_local_windows: bool
  installed_suites: dict[str, str]
  licensed_suites: list[str]
  matched_local_file_suites: list[str]
  matched_local_file_dirs: dict[str, str]


def _first_existing_dir(candidates: Sequence[pathlib.Path | None]) -> str:
  """Returns the first existing directory path from `candidates`, or `""`."""
  for cand in candidates:
    if cand is None:
      continue
    try:
      if cand.is_dir():
        return str(cand)
    except OSError:
      # Ignore unreadable or restricted Windows Program Files directories.
      continue
  return ""


def _first_glob_dir(parent: pathlib.Path, pattern: str) -> str:
  """Returns the highest-version matching directory in `parent`, or `""`."""
  try:
    if parent.is_dir():
      hits = sorted(
          (path for path in parent.glob(pattern) if path.is_dir()),
          reverse=True,
      )
      if hits:
        return str(hits[0])
  except OSError:
    # Ignore permission errors when probing restricted directories.
    return ""
  return ""


def _tier2_rank(item: Mapping[str, Any]) -> tuple[int, int]:
  """Ranks locally installed or live Pro suites before asleep Pro, then OS.

  Note: `verification_tier` is intentionally NOT used as a demotion penalty so
  newly added or unvalidated tools still get real live usage and can graduate
  via trajectory-driven validation.

  Returns:
    A `(tier_bucket, sub_rank)` sort key tuple where lower values rank first.
  """
  if item.get("tier_kind") not in _COMMERCIAL_TIER_KINDS:
    return (2, 0)
  readiness_signals = item.get("readiness_signals") or ()
  has_live_or_local = any(
      str(signal).startswith((
          "installed_on_local_windows:",
          "installed_on_local_macos:",
          "installed_cli:",
          "bridge_online_on_port_",
          "user_has_~/ee",
          "onshape_",
      ))
      for signal in readiness_signals
  )
  return (0 if has_live_or_local else 1, 0)


def _probe_installed_windows_suites(
    drive_root: pathlib.Path,
    prog_files: pathlib.Path,
    local_appdata: pathlib.Path | None,
) -> tuple[dict[str, str], set[str]]:
  """Detects installed Pro suites and corporate license env vars on Windows."""
  installed: dict[str, str] = {}
  licensed: set[str] = set()

  sw_dir = _first_existing_dir([
      prog_files / "SOLIDWORKS Corp" / "SOLIDWORKS",
      prog_files / "SOLIDWORKS Corp",
  ]) or _first_glob_dir(prog_files, "SOLIDWORKS*")
  if sw_dir:
    installed["solidworks"] = sw_dir
  if os.environ.get("SW_D_LICENSE_FILE", "").strip():
    licensed.add("solidworks")

  ugii_env = os.environ.get("UGII_BASE_DIR", "").strip()
  nx_dir = _first_existing_dir(
      [pathlib.Path(ugii_env) if ugii_env else None]
  ) or _first_glob_dir(prog_files / "Siemens", "NX*")
  if nx_dir:
    installed["siemens_nx"] = nx_dir
  if any(
      os.environ.get(k, "").strip()
      for k in (
          "SPLM_LICENSE_SERVER",
          "UGS_LICENSE_SERVER",
          "SALT_LICENSE_SERVER",
      )
  ):
    licensed.add("siemens_nx")

  creo_env = os.environ.get("PRO_COMM_MSG_EXE", "").strip()
  creo_dir = (
      str(pathlib.Path(creo_env).parent)
      if creo_env and os.path.exists(creo_env)
      else ""
  ) or _first_glob_dir(prog_files / "PTC", "Creo*")
  if creo_dir:
    installed["ptc_creo"] = creo_dir
  if os.environ.get("PTC_D_LICENSE_FILE", "").strip():
    licensed.add("ptc_creo")

  cds_env = os.environ.get("CDSROOT", "").strip()
  cds_dir = (
      _first_existing_dir([pathlib.Path(cds_env) if cds_env else None])
      or _first_glob_dir(drive_root / "Cadence", "SPB_*")
      or _first_glob_dir(prog_files / "Cadence", "SPB_*")
  )
  if cds_dir:
    installed["cadence_allegro"] = cds_dir
  if os.environ.get("CDS_LIC_FILE", "").strip():
    licensed.add("cadence_allegro")

  fusion_cands: list[pathlib.Path | None] = [
      prog_files / "Autodesk" / "webdeploy" / "production",
  ]
  if local_appdata is not None:
    fusion_cands.insert(
        0, local_appdata / "Autodesk" / "webdeploy" / "production"
    )
  fusion_prod_dir = _first_existing_dir(fusion_cands)
  adsk_dir = (
      _first_glob_dir(prog_files / "Autodesk", "Inventor*")
      or _first_glob_dir(prog_files / "Autodesk", "AutoCAD*")
      or fusion_prod_dir
  )
  if adsk_dir:
    installed["autodesk_suite"] = adsk_dir
  if os.environ.get("ADSKFLEX_LICENSE_FILE", "").strip():
    licensed.add("autodesk_suite")

  catia_env = (
      os.environ.get("CATIA_ROOT", "").strip()
      or os.environ.get("DS_3DEXPERIENCE_ROOT", "").strip()
  )
  catia_dir = (
      _first_existing_dir([pathlib.Path(catia_env) if catia_env else None])
      or _first_glob_dir(prog_files / "Dassault Systemes", "B*")
      or _first_glob_dir(prog_files / "Dassault Systemes", "R20*")
      or _first_glob_dir(prog_files / "Dassault Systemes", "*3DEXPERIENCE*")
  )
  if catia_dir:
    installed["dassault_catia"] = catia_dir
  if (
      any(
          os.environ.get(k, "").strip()
          for k in ("DSLS_CONFIG", "DS_LICENSE_FILE", "RLM_LICENSE")
      )
      or (
          drive_root
          / "ProgramData"
          / "DassaultSystemes"
          / "Licenses"
          / "DSLicSrv.txt"
      ).is_file()
  ):
    licensed.add("dassault_catia")

  altium_dir = _first_glob_dir(prog_files / "Altium", "AD*") or _first_existing_dir(
      [prog_files / "Altium"]
  )
  if altium_dir:
    installed["altium_designer"] = altium_dir
  if any(
      os.environ.get(k, "").strip()
      for k in ("ALTIUM_LICENSE_SERVER", "AD_LICENSE_SERVER")
  ):
    licensed.add("altium_designer")

  ltspice_cands: list[pathlib.Path | None] = [
      prog_files / "ADI" / "LTspice",
      prog_files / "LTC" / "LTspiceXVII",
  ]
  if local_appdata is not None:
    ltspice_cands.insert(0, local_appdata / "Programs" / "ADI" / "LTspice")
  ltspice_dir = _first_existing_dir(ltspice_cands)
  if ltspice_dir:
    installed["ltspice"] = ltspice_dir

  ansys_dir = _first_glob_dir(prog_files / "ANSYS Inc", "v*")
  if ansys_dir:
    installed["ansys_electronic_mechanical"] = ansys_dir
  if any(
      os.environ.get(k, "").strip()
      for k in _ENTERPRISE_CAE_LICENSE_ENVS["ansys_electronic_mechanical"]
  ):
    licensed.add("ansys_electronic_mechanical")

  floefd_dir = (
      _first_glob_dir(prog_files / "Siemens", "*FLOEFD*")
      or _first_glob_dir(prog_files / "Siemens", "*FloEFD*")
      or _first_glob_dir(prog_files, "*FLOEFD*")
      or _first_glob_dir(prog_files, "*FloEFD*")
  )
  if floefd_dir:
    installed["simcenter_floefd_flotherm"] = floefd_dir

  abaqus_dir = _first_existing_dir([
      drive_root / "SIMULIA" / "Commands",
      prog_files / "Dassault Systemes" / "SimulationServices",
  ])
  if abaqus_dir:
    installed["simulia_abaqus"] = abaqus_dir
  if any(
      os.environ.get(k, "").strip()
      for k in _ENTERPRISE_CAE_LICENSE_ENVS["simulia_abaqus"]
  ):
    licensed.add("simulia_abaqus")

  comsol_dir = _first_glob_dir(prog_files / "COMSOL", "COMSOL*")
  if comsol_dir:
    installed["comsol_multiphysics"] = comsol_dir
  if os.environ.get("LMCOMSOL_LICENSE_FILE", "").strip():
    licensed.add("comsol_multiphysics")

  matlab_dir = _first_glob_dir(prog_files / "MATLAB", "R*")
  if matlab_dir:
    installed["matlab_simulink"] = matlab_dir
  if os.environ.get("MLM_LICENSE_FILE", "").strip():
    licensed.add("matlab_simulink")

  return installed, licensed


def _scan_local_windows_work_dirs(
    drive_root: pathlib.Path,
    user_prof: pathlib.Path | None,
) -> dict[str, str]:
  """Scans standard Windows CAD working folders for native project files."""
  matched_file_dirs: dict[str, str] = {}
  work_dirs: list[pathlib.Path] = [
      drive_root / "SWPDM",
      drive_root / "NXWork",
      drive_root / "CreoWork",
      drive_root / "AllegroWork",
      drive_root / "AltiumWork",
      drive_root / "AutodeskWork",
      drive_root / "CATIAWork",
  ]
  if user_prof is not None:
    work_dirs.append(user_prof / "Documents")

  for work_dir in work_dirs:
    try:
      if not work_dir.is_dir():
        continue
    except OSError:
      continue
    file_signals = _scan_directory_file_signals(str(work_dir), max_entries=80)
    for tool_id in file_signals.get("matched_tools") or ():
      if (
          tool_id in _COMMERCIAL_GEMCAD_SUITES
          and tool_id not in matched_file_dirs
      ):
        matched_file_dirs[tool_id] = str(work_dir)
  return matched_file_dirs


def _probe_local_windows_pro_environment(
    *,
    is_local_windows: bool = False,
    windows_fs_root: str = "",
) -> _LocalWindowsProProbe:
  r"""Probes installed Pro CAD tools, licenses, and folders on Windows.

  Runs zero subprocesses—uses fast directory/env checks so local Windows
  desktop sessions immediately recognize installed and licensed Pro tools and
  local CAD working folders (`C:\SWPDM`, `C:\NXWork`, `C:\CreoWork`, etc.)
  even before any background worker daemon has been spawned.

  Args:
    is_local_windows: True when GemCAD is executing directly on Windows.
    windows_fs_root: Optional filesystem root override (e.g. for unit tests on
      Linux simulating `C:\`).

  Returns:
    `_LocalWindowsProProbe` dictionary with `is_local_windows`,
    `installed_suites`, `licensed_suites`, `matched_local_file_suites`, and
    `matched_local_file_dirs`.
  """
  is_windows = bool(is_local_windows or os.name == "nt" or windows_fs_root)
  if not is_windows:
    return {
        "is_local_windows": False,
        "installed_suites": {},
        "licensed_suites": [],
        "matched_local_file_suites": [],
        "matched_local_file_dirs": {},
    }

  if windows_fs_root:
    drive_root = pathlib.Path(windows_fs_root)
    prog_files = drive_root / "Program Files"
    local_appdata: pathlib.Path | None = (
        drive_root / "Users" / "Current" / "AppData" / "Local"
    )
    user_prof: pathlib.Path | None = drive_root / "Users" / "Current"
  else:
    sys_drive = (os.environ.get("SystemDrive") or "C:").rstrip("\\/") + "\\"
    drive_root = pathlib.Path(sys_drive)
    prog_files = pathlib.Path(
        os.environ.get("ProgramFiles") or str(drive_root / "Program Files")
    )
    raw_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    local_appdata = pathlib.Path(raw_appdata) if raw_appdata else None
    raw_prof = os.environ.get("USERPROFILE", "").strip()
    user_prof = pathlib.Path(raw_prof) if raw_prof else None

  installed, licensed = _probe_installed_windows_suites(
      drive_root, prog_files, local_appdata
  )
  matched_file_dirs = _scan_local_windows_work_dirs(drive_root, user_prof)

  return {
      "is_local_windows": True,
      "installed_suites": installed,
      "licensed_suites": sorted(licensed),
      "matched_local_file_suites": sorted(matched_file_dirs),
      "matched_local_file_dirs": matched_file_dirs,
  }


def _probe_local_macos_pro_environment(
    *,
    macos_apps_root: str = "",
    home_dir: pathlib.Path | None = None,
) -> dict[str, str]:
  """Detects locally installed macOS desktop CAD apps without subprocesses."""
  if sys.platform != "darwin" and not macos_apps_root:
    return {}
  installed: dict[str, str] = {}
  base_home = home_dir if home_dir is not None else pathlib.Path.home()
  app_roots = (
      [pathlib.Path(macos_apps_root)]
      if macos_apps_root
      else [base_home / "Applications", pathlib.Path("/Applications")]
  )
  fusion_cands: list[pathlib.Path | None] = []
  for root in app_roots:
    fusion_cands.append(root / "Autodesk Fusion.app")
    fusion_cands.append(root / "Autodesk Fusion 360.app")
  adsk_app = _first_existing_dir(fusion_cands)
  if not adsk_app:
    for root in app_roots:
      acad_dir = _first_glob_dir(root / "Autodesk", "AutoCAD*")
      if acad_dir:
        adsk_app = _first_glob_dir(pathlib.Path(acad_dir), "AutoCAD*.app") or (
            acad_dir
        )
        break
  if adsk_app:
    installed["autodesk_suite"] = adsk_app
  return installed


def inspect_tool_landscape(
    *,
    workspace_dir: str = "",
    probe_live_workers: bool = True,
    explicit_features_path: str = "",
    explicit_gemcad_config_path: str = "",
    flag_overrides: Mapping[str, Any] | str | None = None,
    precomputed_adapters: Mapping[str, Any] | None = None,
    windows_fs_root: str = "",
    macos_apps_root: str = "",
) -> dict[str, Any]:
  """Builds the 3-tier user/access/corporate CAD-ECAD-CAE capability landscape.

  Surfaces factual environment signals without prescribing or forcing any
  specific workflow on the model:
    - `tier_1_currently_in_use`: Open desktop sessions/tabs, active worker
      documents, and native engineering files in `workspace_dir`.
    - `tier_2_installed_and_accessible`: Tools installed and usable right now
      by this user (showing both host readiness and GemCAD feature-flag state).
    - `tier_3_google_corp_inventory`: Tools in Google's broader inventory that
      are not yet installed locally or require group/license onboarding.

  Args:
    workspace_dir: Optional project folder to inspect for native CAD/ECAD/CAE
      file affinity signals.
    probe_live_workers: Whether to run fast (<250ms) loopback `/health` checks
      against Cloudtop/XBox worker bridges.
    explicit_features_path: Optional override path to `gemcad_features.json`.
    explicit_gemcad_config_path: Optional override path to `gemcad.json`.
    flag_overrides: Optional runtime feature-flag overrides.
    precomputed_adapters: Optional already-collected adapter status dictionary
      (from `GemCadHub.call_tool("gemcad_status")`) to reuse without re-probing
      local ports or subprocesses.
    windows_fs_root: Optional Windows drive root override for unit tests.
    macos_apps_root: Optional macOS `/Applications` root override for unit
      tests.

  Returns:
    Structured 3-tier landscape dictionary.
  """
  flags_map = feature_flags.load_feature_flags(
      explicit_features_path=explicit_features_path,
      explicit_gemcad_config_path=explicit_gemcad_config_path,
      overrides=flag_overrides,
  )

  cfg: windows_bootstrap.GemCadConfig | None = None
  if not explicit_gemcad_config_path and isinstance(
      precomputed_adapters, Mapping
  ):
    for pref_adp in ("solidworks", *sorted(precomputed_adapters.keys())):
      adp_entry = precomputed_adapters.get(pref_adp)
      if isinstance(adp_entry, Mapping) and isinstance(
          adp_entry.get("config"), Mapping
      ):
        raw_c = adp_entry["config"]
        cfg = windows_bootstrap.GemCadConfig(
            windows_host=str(raw_c.get("windows_host") or ""),
            ssh_control_socket=str(raw_c.get("ssh_control_socket") or ""),
            default_backend=str(raw_c.get("default_backend") or "cloudtop"),
            num_workers=int(raw_c.get("num_workers") or 2),
            local_base_port=int(
                raw_c.get(
                    "local_base_port", windows_bootstrap.DEFAULT_LOCAL_BASE_PORT
                )
            ),
            remote_base_port=int(
                raw_c.get(
                    "remote_base_port",
                    windows_bootstrap.DEFAULT_REMOTE_BASE_PORT,
                )
            ),
            config_path=str(raw_c.get("config_path") or ""),
            configured=bool(raw_c.get("configured", False)),
            auto_detected_source=str(raw_c.get("auto_detected_source") or ""),
            is_local_windows=bool(raw_c.get("is_local_windows", False)),
        )
        break
  if cfg is None:
    cfg = windows_bootstrap.load_gemcad_config(
        explicit_gemcad_config_path, allow_benchmark_autodetect=False
    )

  os_probe: dict[str, Any] | None = None
  if isinstance(precomputed_adapters, Mapping) and isinstance(
      precomputed_adapters.get("opensource"), Mapping
  ):
    os_probe = _opensource_probe_from_precomputed_adapter(
        precomputed_adapters["opensource"]
    )
  if os_probe is None:
    os_probe = _probe_local_opensource_install()

  home_dir = pathlib.Path.home()
  dir_signals = _scan_directory_file_signals(workspace_dir)
  local_win_probe = _probe_local_windows_pro_environment(
      is_local_windows=cfg.is_local_windows,
      windows_fs_root=windows_fs_root,
  )
  local_macos_installed = _probe_local_macos_pro_environment(
      macos_apps_root=macos_apps_root,
      home_dir=home_dir,
  )

  # Probe live commercial worker bridges without spawning or disturbing windows
  worker_probes: dict[str, dict[str, Any]] = {}
  fusion_mcp_port = _DEFAULT_FUSION_MCP_PORT
  fusion_mcp_live = False
  if probe_live_workers:
    fusion_mcp_port = _resolve_local_fusion_mcp_port(
        precomputed_adapters=precomputed_adapters,
        home_dir=home_dir,
    )
    port_groups = (
        ("solidworks", "solidworks", (18766, 8766, 28766)),
        ("siemens_nx", "nx", (18776, 8776, 28776)),
        ("cadence_allegro", "allegro", (18786, 8786, 28786)),
        ("ptc_creo", "creo", (18796, 8796, 28796)),
        ("autodesk_suite", "autodesk", (18816, 8816, 28816)),
        ("dassault_catia", "catia", (19850, 9850, 29850)),
    )
    unprobed_groups: list[tuple[str, str, tuple[int, ...]]] = []
    for suite_id, svc_key, cand_ports in port_groups:
      if isinstance(precomputed_adapters, Mapping) and (
          svc_key in precomputed_adapters
      ):
        adp_st = precomputed_adapters.get(svc_key)
        if isinstance(adp_st, Mapping):
          reused_wp = _extract_worker_probe_from_adapter_status(adp_st)
          if reused_wp is not None:
            worker_probes[suite_id] = reused_wp
        continue
      unprobed_groups.append((suite_id, svc_key, cand_ports))

    pre_adsk_health = (worker_probes.get("autodesk_suite") or {}).get(
        "health"
    ) or {}
    pre_fusion_flag = pre_adsk_health.get("fusion_mcp_listening_27182")
    should_probe_fusion = not (
        isinstance(pre_fusion_flag, bool)
        and not pre_fusion_flag
        and sys.platform not in ("win32", "darwin")
    )
    if isinstance(pre_fusion_flag, bool) and pre_fusion_flag:
      fusion_mcp_live = True
      should_probe_fusion = False

    if unprobed_groups or should_probe_fusion:

      suite_token_env_map = {
          "solidworks": "GEMCAD_SW_DAEMON_TOKEN",
          "nx": "GEMCAD_NX_DAEMON_TOKEN",
          "creo": "GEMCAD_CREO_DAEMON_TOKEN",
          "allegro": "GEMCAD_ALLEGRO_DAEMON_TOKEN",
          "autodesk": "GEMCAD_AUTODESK_DAEMON_TOKEN",
          "catia": "GEMCAD_CATIA_DAEMON_TOKEN",
      }

      def _probe_one_group(
          grp: tuple[str, str, tuple[int, ...]],
      ) -> tuple[str, dict[str, Any] | None]:
        s_id, s_key, c_ports = grp
        suite_env = suite_token_env_map.get(s_key, "")
        auth_keys = (
            (suite_env, "GEMCAD_DAEMON_TOKEN", "GEMCAD_LOOPBACK_TOKEN")
            if suite_env
            else ("GEMCAD_DAEMON_TOKEN", "GEMCAD_LOOPBACK_TOKEN")
        )
        dyn_ports = gemcad_uplink.resolve_linux_service_ports(s_key, ())
        probe_list = (*dyn_ports, *(p for p in c_ports if p not in dyn_ports))
        for p in probe_list:
          h = _http_quick_health(p, timeout_s=0.2, auth_env_keys=auth_keys)
          if h is not None and h.get("status") == "ok":
            return s_id, {"port": p, "health": h}
        return s_id, None

      total_tasks = len(unprobed_groups) + (1 if should_probe_fusion else 0)
      if total_tasks == 1:
        if unprobed_groups:
          s_id, hit_wp = _probe_one_group(unprobed_groups[0])
          if hit_wp is not None:
            worker_probes[s_id] = hit_wp
        elif should_probe_fusion:
          fusion_mcp_live = _probe_fusion_mcp_http(
              fusion_mcp_port, timeout_s=0.5
          )
      else:
        with futures.ThreadPoolExecutor(max_workers=total_tasks) as executor:
          fusion_future = (
              executor.submit(_probe_fusion_mcp_http, fusion_mcp_port, 0.5)
              if should_probe_fusion
              else None
          )
          for s_id, hit_wp in executor.map(_probe_one_group, unprobed_groups):
            if hit_wp is not None:
              worker_probes[s_id] = hit_wp
          if fusion_future is not None:
            fusion_mcp_live = bool(fusion_future.result())

    post_adsk_health = (worker_probes.get("autodesk_suite") or {}).get(
        "health"
    ) or {}
    post_fusion_flag = post_adsk_health.get("fusion_mcp_listening_27182")
    if isinstance(post_fusion_flag, bool):
      if post_fusion_flag:
        fusion_mcp_live = True
        reported_port = int(post_adsk_health.get("fusion_mcp_port") or 0)
        if reported_port > 0:
          fusion_mcp_port = reported_port
      elif sys.platform not in ("win32", "darwin"):
        fusion_mcp_live = False

  external_mode = corp_overlay.is_external_mode()
  if external_mode:
    local_ee_plugins = dict(_EMPTY_EE_PLUGIN_PROBE)
  else:
    plugins_root = pathlib.Path(
        os.environ.get("GEMCAD_PLUGINS_DIR", "").strip()
        or (home_dir / ".gemini" / "config" / "plugins")
    ).expanduser()
    local_ee_plugins = _probe_local_ee_and_plugins(home_dir, plugins_root)
  has_ee_workspace = local_ee_plugins["has_ee_workspace"]
  has_ee_cds = local_ee_plugins["has_ee_cds"]
  has_ee_schematic_suite = local_ee_plugins["has_ee_schematic_suite"]
  has_gwindows_control = local_ee_plugins["has_gwindows_control"]
  has_em_tool_control = local_ee_plugins["has_em_tool_control"]
  has_cloud_uri = local_ee_plugins["has_cloud_uri"]
  has_pcb_layout = local_ee_plugins["has_pcb_layout"]

  tier_1_in_use: list[dict[str, Any]] = []
  tier_2_accessible: list[dict[str, Any]] = []
  tier_3_inventory: list[dict[str, Any]] = []

  matched_dir_tools = set(dir_signals.get("matched_tools") or ())
  active_inventory = _get_active_inventory()

  for entry in active_inventory:
    tid = entry["id"]
    flag_key = entry["gemcad_feature_flag"]
    if flag_key == "always_on_baseline":
      mcp_flag_on = True
    elif flag_key in (
        "opensource_mcad",
        "opensource_ecad_spice",
        "opensource_cae_fea",
    ):
      mcp_flag_on = bool(
          flags_map.get("opensource_suite") or flags_map.get(flag_key)
      )
    elif flag_key:
      mcp_flag_on = bool(flags_map.get(flag_key, False))
    else:
      mcp_flag_on = False

    in_use_reasons: list[str] = []
    ready_reasons: list[str] = []

    wp = worker_probes.get(tid)
    if wp is not None:
      h = wp["health"]
      active_doc = (
          h.get("active_doc_title")
          or h.get("active_document_name")
          or h.get("active_board")
          or h.get("active_model")
          or ""
      )
      has_open_app = bool(
          int(h.get("sw_pid", 0) or 0) > 0
          or int(h.get("allegro_pid", 0) or 0) > 0
          or int(h.get("creo_pid", 0) or 0) > 0
          or int(h.get("nx_pid", 0) or 0) > 0
          or int(h.get("catia_pid", 0) or 0) > 0
          or bool(h.get("fusion_mcp_listening_27182"))
          or active_doc
      )
      if has_open_app:
        in_use_reasons.append(
            f"live_worker_or_window_on_port_{wp['port']}"
            + (f" ({active_doc})" if active_doc else "")
        )
      else:
        ready_reasons.append(f"bridge_online_on_port_{wp['port']}")
      if tid == "cadence_allegro":
        if h.get("installed"):
          ready_reasons.append("cadence_spb241_installed_on_windows")
        if h.get("dehdl_installed"):
          ready_reasons.append("cadence_dehdl_installed_on_windows")
        if h.get("capture_installed"):
          ready_reasons.append("orcad_capture_installed_on_windows")
        win_libs = h.get("libraries_detected")
        if isinstance(win_libs, Mapping):
          if external_mode:
            if int(win_libs.get("central_library_count") or 0) > 0:
              ready_reasons.append("windows_cadence_libraries_detected")
          elif (
              win_libs.get("has_ee_cds")
              or int(win_libs.get("central_library_count") or 0) > 0
          ):
            ready_reasons.append("windows_cadence_internal_libraries_detected")

    if tid == "autodesk_suite" and fusion_mcp_live:
      in_use_reasons.append(f"live_fusion_mcp_on_port_{fusion_mcp_port}")
    if tid in matched_dir_tools:
      in_use_reasons.append(
          f"native_project_files_in_{os.path.basename(dir_signals.get('scanned_dir', '')) or 'workspace'}"
      )
    matched_wdir = local_win_probe["matched_local_file_dirs"].get(tid)
    if matched_wdir:
      in_use_reasons.append(f"local_windows_cad_files_in_{matched_wdir}")
    inst_path = local_win_probe["installed_suites"].get(tid)
    if inst_path:
      ready_reasons.append(f"installed_on_local_windows:{inst_path}")
      if tid in local_win_probe["licensed_suites"]:
        ready_reasons.append(
            "license_configured_on_local_windows"
            if external_mode
            else "corporate_license_configured_on_local_windows"
        )
    macos_inst_path = local_macos_installed.get(tid)
    if macos_inst_path:
      ready_reasons.append(f"installed_on_local_macos:{macos_inst_path}")
    if tid == "cadence_allegro" and not external_mode:
      if has_ee_workspace:
        ready_reasons.append("user_has_~/ee_hardware_directory")
      if has_ee_cds:
        ready_reasons.append("user_has_~/ee/cds_library")
      if has_ee_schematic_suite:
        ready_reasons.append("ee_schematic_suite_plugin_installed")
      if has_pcb_layout:
        ready_reasons.append("pcb_layout_plugin_installed")
      if local_ee_plugins.get("has_local_linux_cadence"):
        ready_reasons.append("local_linux_cadence_cli_installed")

    if (
        tid in _COMMERCIAL_GEMCAD_SUITES
        and not local_win_probe["is_local_windows"]
        and (bool(cfg.windows_host) or (tid == "solidworks" and cfg.configured))
        and mcp_flag_on
        and not wp
    ):
      ready_reasons.append(
          f"configured_windows_host:{cfg.windows_host or 'local_windows'}"
      )
    elif tid == "ptc_onshape":
      onshape_cred_files = (
          home_dir / ".onshape_client_config.yaml",
          home_dir / ".onshape_credentials.json",
          home_dir / ".onshape_env",
      )
      has_onshape_env = bool(
          (
              os.environ.get("ONSHAPE_ACCESS_KEY")
              or os.environ.get("ONSHAPE_API_ACCESS_KEY")
          )
          and (
              os.environ.get("ONSHAPE_SECRET_KEY")
              or os.environ.get("ONSHAPE_API_SECRET_KEY")
          )
      )
      matched_cred = next(
          (p.name for p in onshape_cred_files if p.is_file()), ""
      )
      if has_onshape_env:
        ready_reasons.append("onshape_api_env_credentials_present")
      elif matched_cred:
        ready_reasons.append(f"onshape_credentials_file:{matched_cred}")
    elif tid == "enterprise_plm":
      if external_mode:
        plm_env_vars: tuple[str, ...] = (
            "GEMCAD_WINDCHILL_TOKEN",
            "GEMCAD_WINDCHILL_COOKIE",
            "GEMCAD_ARENA_TOKEN",
            "GEMCAD_TEAMCENTER_TOKEN",
            "GEMCAD_TEAMCENTER_COOKIE",
        )
        plm_cred_files: tuple[pathlib.Path, ...] = (
            home_dir / ".gemini" / "config" / "gemcad_plm.json",
            home_dir / ".plm_credentials.json",
            home_dir / ".windchill_cookie",
        )
      else:
        plm_env_vars = (
            "GEMCAD_WINDCHILL_TOKEN",
            "GEMCAD_WINDCHILL_COOKIE",
            "GEMCAD_plm_TOKEN",
            "GEMCAD_plm_COOKIE",
            "GEMCAD_ARENA_TOKEN",
            "GEMCAD_TEAMCENTER_TOKEN",
            "GEMCAD_TEAMCENTER_COOKIE",
        )
        plm_cred_files = (
            home_dir / ".gemini" / "config" / "gemcad_plm.json",
            home_dir / ".plm_credentials.json",
            home_dir / ".windchill_cookie",
            home_dir / ".plm_cookie",
            home_dir / ".teamcenter_cookie",
        )
      if any(os.environ.get(v) for v in plm_env_vars):
        ready_reasons.append("plm_api_env_credentials_present")
      else:
        matched_plm = next(
            (p.name for p in plm_cred_files if p.is_file()), ""
        )
        if matched_plm:
          ready_reasons.append(f"plm_credentials_file:{matched_plm}")
    elif (
        tid == "build123d_cadquery" and os_probe["build123d_or_cadquery_ready"]
    ):
      ready_reasons.append(
          f"installed_in_isolated_venv:{os_probe['venv_python'] or sys.executable}"
      )
    elif tid == "freecad_openscad" and os_probe["freecad_or_openscad_ready"]:
      bins = [
          k for k in ("freecadcmd", "openscad") if k in os_probe["cli_binaries"]
      ]
      if bins:
        ready_reasons.append(f"installed_clis:{','.join(bins)}")
    elif tid == "blender":
      bl_info = blender_mcp_bridge.discover_blender_mcp_installation(
          probe_live_port=probe_live_workers
      )
      if bl_info.get("live_addon_listening"):
        in_use_reasons.append(
            f"live_blender_mcp_addon_on_port_{bl_info['live_port']}"
        )
      bl_bin = (
          os_probe["cli_binaries"].get("blender")
          or bl_info.get("blender_binary")
          or ""
      )
      if bl_bin:
        ready_reasons.append(f"installed_cli:{bl_bin}")
      if bl_info.get("available"):
        ready_reasons.append(f"installed_blender_mcp:{bl_info['cli_binary']}")
    elif tid == "solidcraft":
      sc_info = solidcraft_bridge.discover_solidcraft_installation(
          probe_live_port=probe_live_workers
      )
      if sc_info.get("live_desktop_connected"):
        in_use_reasons.append(
            f"live_solidcraft_desktop_on_port_{sc_info['live_port']}"
        )
      if sc_info.get("available"):
        ready_reasons.append(f"installed_cli:{sc_info['cli_binary']}")
    elif tid == "kicad_ngspice" and os_probe["kicad_or_ngspice_ready"]:
      bins = [
          k for k in ("kicad_cli", "ngspice") if k in os_probe["cli_binaries"]
      ]
      ready_reasons.append(f"installed_clis:{','.join(bins)}")
    elif tid == "ltspice":
      lt_bin = _find_tool_binary("ltspice") or _find_tool_binary("LTspice")
      if lt_bin:
        ready_reasons.append(f"installed_cli:{lt_bin}")
    elif tid in _ENTERPRISE_CAE_CLI_CANDIDATES:
      for cand_bin in _ENTERPRISE_CAE_CLI_CANDIDATES[tid]:
        found_bin = _find_tool_binary(cand_bin)
        if found_bin:
          ready_reasons.append(f"installed_cli:{found_bin}")
          break
      for env_key in _ENTERPRISE_CAE_LICENSE_ENVS.get(tid, ()):
        if os.environ.get(env_key, "").strip():
          ready_reasons.append(f"license_env_configured:{env_key}")
          break
    elif tid == "calculix_gmsh_mujoco" and (
        os_probe["calculix_gmsh_ready"] or os_probe["mujoco_ready"]
    ):
      parts = []
      if os_probe["calculix_gmsh_ready"]:
        parts.append("gmsh+calculix_ccx")
      if os_probe["mujoco_ready"]:
        parts.append("mujoco+coacd")
      ready_reasons.append(f"installed_solvers:{','.join(parts)}")

    item_summary = {
        "id": tid,
        "display_name": entry["display_name"],
        "tier_kind": entry["tier_kind"],
        "verification_tier": entry.get(
            "verification_tier", VERIFICATION_TIER_UNVERIFIED_EXPERIMENTAL
        ),
        "verified_versions": list(entry.get("verified_versions") or ()),
        "verification_evidence": entry.get("verification_evidence", ""),
        "verified_trajectories": list(entry.get("verified_trajectories") or ()),
        "domains": entry["domains"],
        "best_suited_for": entry["best_suited_for"],
        "native_formats": entry["native_formats"],
        "exchange_formats": entry["exchange_formats"],
        "gemcad_adapter": entry["gemcad_adapter"],
        "gemcad_feature_flag": flag_key,
        "gemcad_mcp_tools_currently_enabled": mcp_flag_on,
        "license_service": entry["license_service"],
        "provisioning_path": entry["provisioning_path"],
    }

    if in_use_reasons:
      item_summary["affinity_signals"] = in_use_reasons
      if ready_reasons:
        item_summary["readiness_signals"] = ready_reasons
      tier_1_in_use.append(item_summary)
    elif ready_reasons:
      item_summary["readiness_signals"] = ready_reasons
      tier_2_accessible.append(item_summary)
    else:
      tier_3_inventory.append(item_summary)

  # Rank commercial / Pro tools ahead of open-source alternatives in Tier 1 & 2,
  # prioritizing locally installed or live-bridged Pro tools first (never
  # demoting unvalidated tools).
  tier_1_in_use.sort(
      key=lambda it: (0 if it.get("tier_kind") in _COMMERCIAL_TIER_KINDS else 1)
  )
  tier_2_accessible.sort(key=_tier2_rank)

  cadence_tier1 = any(it["id"] == "cadence_allegro" for it in tier_1_in_use)
  cadence_tier2 = any(it["id"] == "cadence_allegro" for it in tier_2_accessible)
  cadence_local_win = "cadence_allegro" in local_win_probe["installed_suites"]
  cadence_wp = worker_probes.get("cadence_allegro")
  cadence_dehdl_live = bool(
      cadence_wp
      and (
          cadence_wp["health"].get("dehdl_installed")
          or cadence_wp["health"].get("installed")
      )
  )
  if (
      cadence_tier1
      or cadence_dehdl_live
      or cadence_local_win
      or (
          cadence_tier2
          and (
              has_ee_cds
              or has_ee_workspace
              or has_ee_schematic_suite
              or bool(cfg.windows_host)
          )
      )
  ):
    if external_mode:
      ecad_rec = (
          "pro_cadence_allegro_dehdl: Active or paired Cadence Allegro / OrCAD"
          " environment detected (route schematics to OrCAD Capture / DE-HDL"
          " and layouts to allegro_* first; use KiCad/Ngspice only if"
          " explicitly requested)."
      )
    elif has_ee_cds and has_ee_schematic_suite:
      ecad_rec = (
          "pro_cadence_ee_schematic_suite: User has ~/ee/cds +"
          " ee_schematic_suite (route Google hardware / DE-HDL schematics to"
          " ee-schematic-generator / ee-allegro-hdl-remote, and layouts to"
          " allegro_*; use KiCad only if explicitly requested)."
      )
    else:
      ecad_rec = (
          "pro_cadence_allegro_dehdl: Active or paired Cadence / Windows / ~/ee"
          " environment detected (route schematics to ee_schematic_suite or"
          " OrCAD Capture and layouts to allegro_* on the engineer's Windows"
          " workstation first; never silently fall back to"
          " kicad_pcb_and_drc / ngspice_run_simulation unless explicitly"
          " requested)."
      )
  elif external_mode:
    ecad_rec = (
        "kicad_ngspice_ready_or_pro_setup: No active Cadence bridge or paired"
        " Windows workstation detected locally. Ask whether the engineer uses"
        " Cadence Allegro / OrCAD on Windows (connect via gemcad_setup) or"
        " prefers zero-license KiCad + Ngspice (kicad_pcb_and_drc +"
        " ngspice_run_simulation)."
    )
  else:
    ecad_rec = (
        "kicad_ngspice_ready_or_pro_setup: No active Cadence bridge, paired"
        " Windows workstation, or ~/ee workspace detected locally. Ask whether"
        " the engineer uses Cadence Allegro / OrCAD / DE-HDL on Windows"
        " (connect via gemcad_setup / gemcad-connect) or prefers zero-license"
        " KiCad + Ngspice (kicad_pcb_and_drc + ngspice_run_simulation)."
    )

  tier_1_pro_ids = [
      it["id"] for it in tier_1_in_use if it.get("tier_kind") == "commercial"
  ]
  tier_2_pro_ids = [
      it["id"]
      for it in tier_2_accessible
      if it.get("tier_kind") == "commercial"
  ]

  if local_win_probe["is_local_windows"]:
    has_local_pro = bool(tier_1_pro_ids or local_win_probe["installed_suites"])
    if has_local_pro:
      installed_csv = ", ".join(sorted(local_win_probe["installed_suites"]))
      installed_note = (
          f" with installed Pro tools ({installed_csv})"
          if installed_csv
          else ""
      )
      local_directive = "execute_local_windows_pro_tools_directly"
      local_summary = (
          "Engineer is working directly on a local Windows desktop"
          f"{installed_note}. Run the local Pro commercial tool directly on"
          " this Windows machine unless the user explicitly asks for"
          " open-source."
      )
    else:
      local_directive = (
          "ask_tool_and_device_preference_unless_opensource_requested"
      )
      local_summary = (
          "Engineer is on a local Windows desktop with no Pro CAD/ECAD tools"
          " detected in standard install paths. Ask whether they want to"
          " install/locate a Pro desktop suite or use open-source tools."
      )
    preferred_device_and_routing: dict[str, Any] = {
        "preferred_device_kind": "local_windows_desktop",
        "preferred_device_host": cfg.windows_host or "localhost",
        "likely_pro_tool_engineer": has_local_pro,
        "recommended_pro_suites": (
            tier_1_pro_ids or sorted(local_win_probe["installed_suites"])
        ),
        "auto_connect_recommended": has_local_pro,
        "ask_user_before_opensource": True,
        "routing_directive": local_directive,
        "summary": local_summary,
    }
  elif (
      bool(cfg.windows_host)
      or tier_1_pro_ids
      or tier_2_pro_ids
      or has_ee_workspace
      or has_ee_cds
  ):
    if cfg.windows_host:
      paired_kind = "paired_windows_workstation"
      paired_auto_connect = True
      paired_directive = "use_pro_tools_on_paired_windows_device"
      if external_mode:
        paired_summary = (
            f"Engineer has paired Windows CAD workstation `{cfg.windows_host}`"
            " (or native Pro CAD/ECAD project signals). Target Pro commercial"
            " tools on that Windows device first (`gemcad_setup` manages"
            " bridge startup). Never silently fall back to open-source."
        )
      else:
        paired_summary = (
            f"Engineer has paired Windows CAD workstation `{cfg.windows_host}`"
            " (or native Pro CAD/ECAD project signals). Target Pro commercial"
            " tools on that Windows device first (`gemcad_setup` auto-wakes &"
            " bridges automatically; prompt `gemcad-connect` only if SSH auth"
            " is needed). Never silently fall back to open-source."
        )
    else:
      paired_kind = "pro_hardware_workspace"
      paired_auto_connect = bool(worker_probes)
      paired_directive = "use_pro_tools_in_active_workspace"
      if external_mode:
        paired_summary = (
            "Engineer has active Pro CAD/ECAD worker bridges or native project"
            " signals. Prefer Pro commercial tools before falling back to"
            " open-source."
        )
      else:
        paired_summary = (
            "Engineer has active Pro CAD/ECAD worker bridges or native project"
            " signals (`~/ee` or workspace files). Prefer Pro commercial tools"
            " before falling back to open-source."
        )
    preferred_device_and_routing = {
        "preferred_device_kind": paired_kind,
        "preferred_device_host": cfg.windows_host,
        "likely_pro_tool_engineer": True,
        "recommended_pro_suites": tier_1_pro_ids or tier_2_pro_ids,
        "auto_connect_recommended": paired_auto_connect,
        "ask_user_before_opensource": True,
        "routing_directive": paired_directive,
        "summary": paired_summary,
    }
  else:
    preferred_device_and_routing = {
        "preferred_device_kind": "unpaired_linux_host",
        "preferred_device_host": "",
        "likely_pro_tool_engineer": False,
        "recommended_pro_suites": [],
        "auto_connect_recommended": False,
        "ask_user_before_opensource": True,
        "routing_directive": (
            "ask_tool_and_device_preference_unless_opensource_requested"
        ),
        "summary": (
            "No paired Windows workstation or native Pro project files"
            " detected yet on this Linux host. If the prompt did not name an"
            " open-source tool, ask whether the engineer wants to connect"
            " their Windows CAD workstation (SOLIDWORKS, NX, Creo, Allegro,"
            " Autodesk) or run zero-license Linux open-source tools."
        ),
    }

  cae_pro_ids = [
      it["id"]
      for it in (*tier_1_in_use, *tier_2_accessible)
      if it.get("tier_kind") in _COMMERCIAL_TIER_KINDS
      and (
          it["id"] in _ENTERPRISE_CAE_CLI_CANDIDATES
          or it["id"] in ("solidworks", "siemens_nx", "ptc_creo")
      )
  ]
  if cae_pro_ids:
    if external_mode:
      cae_rec = (
          "pro_commercial_cae_first: Available commercial simulation tools"
          f" ({', '.join(dict.fromkeys(cae_pro_ids))}) detected. Prefer"
          " higher-fidelity commercial FEA/CFD/motion solvers"
          " (`sw_run_cosmos_fea`, `sw_assembly_motion_and_kinematics`,"
          " `ansys_mechanical_or_fluent_run`, `abaqus_or_floefd_run`,"
          " `comsol_or_matlab_batch_run`, `creo_run_simulate_fea`) over"
          " `calculix_gmsh_run_fea` or MuJoCo whenever licensed and available."
      )
    else:
      cae_rec = (
          "pro_commercial_cae_first: Available commercial simulation tools"
          f" ({', '.join(dict.fromkeys(cae_pro_ids))}) detected. Prefer"
          " higher-fidelity commercial FEA/CFD/motion solvers"
          " (`sw_run_cosmos_fea`, `sw_assembly_motion_and_kinematics`,"
          " `ansys_mechanical_or_fluent_run`, `abaqus_or_floefd_run`,"
          " `comsol_or_matlab_batch_run`, `em_tool_control`,"
          " `creo_run_simulate_fea`) over `calculix_gmsh_run_fea` or MuJoCo"
          " whenever licensed and available (note: `nx_run_nastran_fea`"
          " currently delegates via STEP to CalculiX until native `nastran.exe`"
          " invocation is wired)."
      )
  else:
    cae_rec = (
        "ask_or_opensource_cae: No installed/paired commercial CAE solver"
        " detected locally. Check `cae_solvers_entitlement_audit` or ask"
        " whether the engineer wants to connect a paired Windows CAE"
        " workstation before falling back to `calculix_gmsh_run_fea`."
    )

  if external_mode:
    ext_backend = (
        "local" if cfg.default_backend == "cloudtop" else cfg.default_backend
    )
    return {
        "status": "ok",
        "mode": "external",
        "windows_host": cfg.windows_host,
        "default_backend": ext_backend,
        "preferred_device_and_routing": preferred_device_and_routing,
        "workspace_file_signals": dir_signals,
        "local_windows_pro_probe": local_win_probe,
        "local_opensource_probe": os_probe,
        "tier_1_currently_in_use": tier_1_in_use,
        "tier_2_installed_and_accessible": tier_2_accessible,
        "tier_3_supported_ecosystem": tier_3_inventory,
        "model_decision_context": {
            "philosophy": (
                "The core model owns all tool selection and multi-disciplinary"
                " decomposition decisions. GemCAD surfaces live environment"
                " facts and defaults to Pro commercial tools on the engineer's"
                " preferred device whenever available or likely in use."
            ),
            "pro_tool_preference": "commercial_first_when_available",
            "preferred_device_and_routing": preferred_device_and_routing,
            "ecad_routing_recommendation": ecad_rec,
            "cae_routing_recommendation": cae_rec,
            "affinity_order": [
                (
                    "1. Bias strongly toward tools in"
                    " `tier_1_currently_in_use` when the user has an open"
                    " CAD/ECAD window, installed local Windows Pro tools +"
                    " local files, or existing native project files"
                    " (.SLDPRT/.SLDASM, .ipt/.iam/.idw/.f3d/.dwg, .brd,"
                    " .dsn, .cpm, .csa, .prt, .kicad_pcb, .kicad_sch,"
                    " .FCStd)."
                ),
                (
                    "2. Execute on the device the engineer is most likely to"
                    " want: if running on a local Windows desktop with Pro"
                    " tools installed, run those local Pro tools directly; if"
                    " paired with a Windows workstation, run the Pro tool on"
                    " that Windows workstation (connecting via `gemcad_setup`)"
                    " unless the user explicitly asks otherwise."
                ),
                (
                    "3. For greenfield work in"
                    " `tier_2_installed_and_accessible`, PREFER Pro commercial"
                    " tools (`tier_kind == 'commercial'`: SOLIDWORKS, Siemens"
                    " NX, PTC Creo, Cadence Allegro/OrCAD, Autodesk"
                    " Inventor/Fusion/AutoCAD) FIRST whenever installed,"
                    " paired, or active."
                ),
                (
                    "4. Ask the user when tool or device preference is"
                    " ambiguous (e.g. unpaired Linux host with a"
                    " vendor-neutral prompt) whether to connect/use their Pro"
                    " tool or use zero-license open-source (`kicad_ngspice`,"
                    " `build123d_cadquery`, `freecad_openscad`,"
                    " `calculix_gmsh_mujoco`), referencing"
                    " `tier_3_supported_ecosystem` when helpful."
                ),
            ],
            "multidisciplinary_exchange_tip": (
                "Bridge disciplines via neutral physical contracts: STEP"
                " AP214/AP242 (.step) for 3D B-Rep geometry between"
                " MCAD/ECAD/FEA, IDF (.emn/.emp) or DXF for board outlines &"
                " height keepouts, STL/3MF for mesh & kinematics checks, and"
                " JSON/CSV component power maps for ECAD-to-thermal CFD/FEA."
            ),
        },
    }

  return {
      "status": "ok",
      "user_windows_cloudtop": cfg.windows_host,
      "default_backend": cfg.default_backend,
      "preferred_device_and_routing": preferred_device_and_routing,
      "workspace_file_signals": dir_signals,
      "local_windows_pro_probe": local_win_probe,
      "local_opensource_probe": os_probe,
      "ee_environment": {
          "has_ee_workspace": has_ee_workspace,
          "has_ee_cds": has_ee_cds,
          "has_ee_schematic_suite": has_ee_schematic_suite,
          "has_gwindows_control": has_gwindows_control,
          "has_em_tool_control": has_em_tool_control,
          "has_cloud_uri": has_cloud_uri,
          "has_pcb_layout": has_pcb_layout,
      },
      "tier_1_currently_in_use": tier_1_in_use,
      "tier_2_installed_and_accessible": tier_2_accessible,
      "tier_3_google_corp_inventory": tier_3_inventory,
      "model_decision_context": {
          "philosophy": (
              "The core model owns all tool selection and multi-disciplinary"
              " decomposition decisions. GemCAD surfaces live environment facts"
              " and defaults to Pro commercial tools on the engineer's"
              " preferred device whenever available or likely in use."
          ),
          "pro_tool_preference": "commercial_first_when_available",
          "preferred_device_and_routing": preferred_device_and_routing,
          "ecad_routing_recommendation": ecad_rec,
          "cae_routing_recommendation": cae_rec,
          "affinity_order": [
              (
                  "1. Bias strongly toward tools in `tier_1_currently_in_use`"
                  " when the user has an open CAD/ECAD window, installed local"
                  " Windows Pro tools + local files, or existing native project"
                  " files (.SLDPRT/.SLDASM, .ipt/.iam/.idw/.f3d/.dwg, .brd,"
                  " .dsn, .cpm, .csa, .prt, .kicad_pcb, .kicad_sch, .FCStd)."
              ),
              (
                  "2. Execute on the device the engineer is most likely to"
                  " want: if running on a local Windows desktop with Pro tools"
                  " installed, run those local Pro tools directly; if paired"
                  " with a Windows Cloudtop or corporate gWindows workstation,"
                  " run the Pro tool on that Windows workstation (waking or"
                  " connecting via `gemcad_setup` / `gemcad-connect`) unless"
                  " the user explicitly asks otherwise."
              ),
              (
                  "3. For greenfield work in `tier_2_installed_and_accessible`,"
                  " PREFER Pro commercial tools (`tier_kind == 'commercial'`:"
                  " SOLIDWORKS, Siemens NX, PTC Creo, Cadence Allegro/DE-HDL,"
                  " Autodesk Inventor/Fusion/AutoCAD) FIRST whenever installed,"
                  " paired, or active—never silently substitute open-source"
                  " when a Windows bridge needs `gemcad-connect`."
              ),
              (
                  "4. Ask the user (`ask_question`) when tool or device"
                  " preference is ambiguous (e.g. unpaired Linux host with a"
                  " vendor-neutral prompt, or multiple Pro tools installed with"
                  " no active window/files) whether to connect/use their Pro"
                  " tool or use zero-license open-source (`kicad_ngspice`,"
                  " `build123d_cadquery`, `freecad_openscad`,"
                  " `calculix_gmsh_mujoco`), referencing"
                  " `tier_3_google_corp_inventory` for Google provisioning"
                  " links when helpful."
              ),
          ],
          "multidisciplinary_exchange_tip": (
              "Bridge disciplines via neutral physical contracts: STEP"
              " AP214/AP242 (.step) for 3D B-Rep geometry between"
              " MCAD/ECAD/FEA, IDF (.emn/.emp) or DXF for board outlines &"
              " height keepouts, STL/3MF for mesh & kinematics checks, and"
              " JSON/CSV component power maps for ECAD-to-thermal CFD/FEA."
          ),
      },
  }


def _inspect_step_header(path: pathlib.Path) -> dict[str, Any]:
  """Extracts lightweight ISO-10303 STEP metadata (`FILE_SCHEMA`, `PRODUCT`)."""
  try:
    with path.open("rb") as f:
      head = f.read(65536).decode("latin-1", errors="ignore")
  except OSError as exc:
    return {"error": str(exc)}

  schema_m = re.search(
      r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", head, re.IGNORECASE
  )
  orig_m = re.search(
      r"FILE_NAME\s*\([^,]*,[^,]*,[^,]*,[^,]*,\s*'([^']*)'\s*,\s*'([^']*)'",
      head,
      re.IGNORECASE | re.DOTALL,
  )
  products = re.findall(r"PRODUCT\s*\(\s*'([^']*)'", head, re.IGNORECASE)[:12]
  has_mm = "MILLI" in head.upper() and "METRE" in head.upper()
  return {
      "iso_10303_valid_header": "ISO-10303-21" in head[:256],
      "step_schema": schema_m.group(1) if schema_m else "",
      "preprocessor": orig_m.group(1).strip() if orig_m else "",
      "originating_system": orig_m.group(2).strip() if orig_m else "",
      "unit_hint": "mm" if has_mm else "unspecified_in_header",
      "product_names": products,
  }


def _inspect_stl_bounds(path: pathlib.Path) -> dict[str, Any]:
  """Computes triangle count and XYZ bounding box from binary or ASCII `.stl`."""
  try:
    raw = path.read_bytes()
  except OSError as exc:
    return {"error": str(exc)}
  if len(raw) < 84:
    return {"format": "invalid_or_tiny_stl", "size_bytes": len(raw)}

  tri_count_bin = struct.unpack("<I", raw[80:84])[0]
  expected_bin_len = 84 + (tri_count_bin * 50)
  mins = [float("inf"), float("inf"), float("inf")]
  maxs = [float("-inf"), float("-inf"), float("-inf")]

  if expected_bin_len == len(raw) and tri_count_bin > 0:
    offset = 84
    step = max(1, tri_count_bin // 25000)
    for idx in range(0, tri_count_bin, step):
      pos = offset + idx * 50 + 12
      vals = struct.unpack("<9f", raw[pos : pos + 36])
      for v_i in range(0, 9, 3):
        for ax in range(3):
          c = vals[v_i + ax]
          if c < mins[ax]:
            mins[ax] = c
          if c > maxs[ax]:
            maxs[ax] = c
    return {
        "format": "binary_stl",
        "triangles": int(tri_count_bin),
        "bbox_min": [round(v, 4) for v in mins],
        "bbox_max": [round(v, 4) for v in maxs],
        "extents": [round(maxs[i] - mins[i], 4) for i in range(3)],
    }

  text = raw[:524288].decode("latin-1", errors="ignore")
  verts = re.findall(
      r"vertex\s+([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s+"
      r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s+"
      r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
      text,
  )
  for vx, vy, vz in verts:
    coords = (float(vx), float(vy), float(vz))
    for ax in range(3):
      if coords[ax] < mins[ax]:
        mins[ax] = coords[ax]
      if coords[ax] > maxs[ax]:
        maxs[ax] = coords[ax]
  if verts:
    return {
        "format": "ascii_stl",
        "sampled_vertices": len(verts),
        "bbox_min": [round(v, 4) for v in mins],
        "bbox_max": [round(v, 4) for v in maxs],
        "extents": [round(maxs[i] - mins[i], 4) for i in range(3)],
    }
  return {"format": "stl_unparsed", "size_bytes": len(raw)}


def _inspect_idf_emn(path: pathlib.Path) -> dict[str, Any]:
  """Extracts board thickness and outline bounds from an ECAD IDF `.emn` file."""
  try:
    text = path.read_text(encoding="latin-1", errors="ignore")
  except OSError as exc:
    return {"error": str(exc)}
  unit = "MM" if "MM" in text[:512].upper() else "THOU"
  bo_m = re.search(
      r"\.BOARD_OUTLINE.*?\n\s*([+-]?\d+(?:\.\d+)?)\n(.*?)\.END_BOARD_OUTLINE",
      text,
      re.DOTALL | re.IGNORECASE,
  )
  thickness = float(bo_m.group(1)) if bo_m else 0.0
  xs: list[float] = []
  ys: list[float] = []
  if bo_m:
    for line in bo_m.group(2).splitlines():
      toks = line.split()
      if len(toks) >= 3:
        try:
          xs.append(float(toks[1]))
          ys.append(float(toks[2]))
        except ValueError:
          continue
  placements = len(
      re.findall(r"^\.(?:PLACEMENT|DRILLED_HOLES)", text, re.MULTILINE)
  )
  out: dict[str, Any] = {
      "idf_unit": unit,
      "board_thickness": thickness,
      "sections_detected": placements,
  }
  if xs and ys:
    out["outline_dx"] = round(max(xs) - min(xs), 4)
    out["outline_dy"] = round(max(ys) - min(ys), 4)
  return out


def inspect_multidisciplinary_artifacts(
    *,
    directory: str = "",
    workspace_dir: str = "",
    artifact_paths: Sequence[str] = (),
    **kwargs: Any,
) -> dict[str, Any]:
  """Inspects neutral and native engineering files for multi-disciplinary handoffs.

  Args:
    directory: Optional directory to scan for exchange and native artifacts.
    workspace_dir: Optional alias for `directory`.
    artifact_paths: Optional explicit file paths to inspect.

  Returns:
    Dictionary listing discovered artifacts, extracted geometric/electrical/FEA
    metadata, and compatible producer/consumer tools per file.
  """
  directory = (
      directory or workspace_dir or str(kwargs.get("workspace_dir") or "")
  )
  targets: list[pathlib.Path] = []
  seen: set[str] = set()

  for raw_p in artifact_paths:
    if not raw_p or not str(raw_p).strip():
      continue
    cp = pathlib.Path(str(raw_p).strip()).expanduser()
    key = str(cp.resolve()) if cp.exists() else str(cp)
    if key not in seen:
      seen.add(key)
      targets.append(cp)

  if directory.strip():
    dp = pathlib.Path(directory.strip()).expanduser()
    if dp.is_dir() and not (
        dp.name == "google3" and (dp / "WORKSPACE").exists()
    ):
      try:
        candidate_entries: list[pathlib.Path] = []
        for top_entry in sorted(dp.iterdir()):
          if top_entry.is_file():
            candidate_entries.append(top_entry)
          elif top_entry.is_dir() and not top_entry.name.startswith("."):
            for sub_entry in sorted(top_entry.iterdir()):
              if sub_entry.is_file():
                candidate_entries.append(sub_entry)
              elif sub_entry.is_dir() and not sub_entry.name.startswith("."):
                for sub2_entry in sorted(sub_entry.iterdir()):
                  if sub2_entry.is_file():
                    candidate_entries.append(sub2_entry)
        for idx, entry in enumerate(candidate_entries):
          if idx >= 200:
            break
          low = entry.name.lower()
          ext = pathlib.Path(low).suffix
          if (
              ext in _EXT_TO_TOOL_AFFINITY
              or _CREO_VERSIONED_FILE_RE.match(entry.name)
              or ("thermal" in low and ext == ".json")
          ):
            rkey = str(entry.resolve())
            if rkey not in seen:
              seen.add(rkey)
              targets.append(entry)
      except OSError:
        pass

  artifacts_out: list[dict[str, Any]] = []
  domains_present: set[str] = set()

  for p in targets:
    if not p.is_file():
      artifacts_out.append({"path": str(p), "exists": False})
      continue
    size_b = p.stat().st_size
    low = p.name.lower()
    ext = pathlib.Path(low).suffix
    info: dict[str, Any] = {
        "name": p.name,
        "path": str(p),
        "exists": True,
        "size_bytes": size_b,
    }
    if ext in (".step", ".stp"):
      domains_present.update({"mcad", "ecad", "fea"})
      info["kind"] = "ISO-10303 STEP 3D B-Rep"
      info["metadata"] = _inspect_step_header(p)
      info["compatible_consumers"] = [
          "solidworks",
          "ptc_creo",
          "siemens_nx",
          "cadence_allegro",
          "ansys_mechanical",
          "simulia_abaqus",
          "simcenter_floefd",
          "comsol_multiphysics",
          "build123d_cadquery",
          "freecad",
          "calculix_gmsh",
      ]
    elif ext == ".stl":
      domains_present.update({"mcad", "kinematics", "mesh"})
      info["kind"] = "STL Surface Mesh"
      info["metadata"] = _inspect_stl_bounds(p)
      info["compatible_consumers"] = [
          "solidworks",
          "freecad",
          "trimesh_manifold3d",
          "mujoco_coacd",
      ]
    elif ext == ".emn":
      domains_present.update({"ecad", "mcad"})
      info["kind"] = "IDF 3.0 ECAD-MCAD Board Exchange"
      info["metadata"] = _inspect_idf_emn(p)
      info["compatible_consumers"] = [
          "solidworks",
          "ptc_creo",
          "siemens_nx",
          "cadence_allegro",
          "freecad",
      ]
    elif ext in (".kicad_pcb", ".brd"):
      domains_present.add("ecad")
      info["kind"] = (
          "KiCad PCB Layout" if ext == ".kicad_pcb" else "Cadence Allegro Board"
      )
      info["compatible_consumers"] = (
          ["kicad_cli", "kiutils"]
          if ext == ".kicad_pcb"
          else ["cadence_allegro", "kicad_10_importer"]
      )
    elif ext in (".cir", ".sp", ".net"):
      domains_present.add("spice_analog")
      try:
        sp_txt = p.read_text(encoding="utf-8", errors="ignore")[:32768]
        analyses = re.findall(
            r"^\s*\.(tran|ac|dc|op|noise|tf)\b",
            sp_txt,
            re.IGNORECASE | re.MULTILINE,
        )
      except OSError:
        analyses = []
      info["kind"] = "SPICE Circuit Netlist"
      info["metadata"] = {"analyses": [a.lower() for a in analyses]}
      info["compatible_consumers"] = [
          "pspice"
          if corp_overlay.is_external_mode()
          else "pspice_em_tool_control",
          "ltspice",
          "ngspice",
          "pyspice",
      ]
    elif ext == ".inp":
      domains_present.add("fea")
      try:
        inp_txt = p.read_text(encoding="utf-8", errors="ignore")[:65536]
        procs = re.findall(
            r"^\s*\*(STATIC|FREQUENCY|BUCKLE|HEAT TRANSFER|COUPLED"
            r" TEMPERATURE-DISPLACEMENT)",
            inp_txt,
            re.IGNORECASE | re.MULTILINE,
        )
      except OSError:
        procs = []
      info["kind"] = "CalculiX / Abaqus FEA Deck"
      info["metadata"] = {"procedures": [pr.upper() for pr in procs]}
      info["compatible_consumers"] = ["simulia_abaqus", "calculix_ccx"]
    elif ext == ".json" and "thermal" in low:
      domains_present.update({"ecad", "cfd_thermal"})
      try:
        tdata = json.loads(p.read_text(encoding="utf-8"))
        comps = (
            tdata.get("components", []) if isinstance(tdata, Mapping) else []
        )
        tot_w = sum(
            float(c.get("power_w", 0.0))
            for c in comps
            if isinstance(c, Mapping)
        )
        info["metadata"] = {
            "component_count": len(comps),
            "total_power_w": round(tot_w, 3),
        }
      except (OSError, ValueError, TypeError):
        info["metadata"] = {}
      info["kind"] = "ECAD-to-Thermal Power Dissipation Map"
      info["compatible_consumers"] = [
          "ansys_icepak_fluent",
          "simcenter_floefd",
          "solidworks_cosmos_thermal_and_flow",
          "ptc_creo_simulate_thermal",
          "calculix_heat_transfer",
      ]
    else:
      tool_id, label = _EXT_TO_TOOL_AFFINITY.get(ext, ("native_cad", ext))
      info["kind"] = label
      info["primary_tool"] = tool_id

    artifacts_out.append(info)

  return {
      "status": "ok",
      "artifact_count": len(artifacts_out),
      "domains_detected": sorted(domains_present),
      "artifacts": artifacts_out,
  }


def compact_tool_landscape(landscape: Mapping[str, Any]) -> dict[str, Any]:
  """Returns a token-efficient view of `inspect_tool_landscape` for MCP calls.

  Keeps all tier assignments, routing directives, and live readiness signals
  while stripping multi-sentence inventory essays, duplicate routing copies,
  and verbose CLI paths so `gemcad_discover_capabilities()` fits well below
  Antigravity's tool-output truncation threshold.

  Args:
    landscape: Full landscape dictionary from `inspect_tool_landscape()`.

  Returns:
    Compacted landscape dictionary preserving core decision keys.
  """
  is_ext = bool(
      landscape.get("mode") == "external"
      or "tier_3_supported_ecosystem" in landscape
      or corp_overlay.is_external_mode()
  )
  out: dict[str, Any] = {
      "status": landscape.get("status", "ok"),
  }
  if is_ext:
    out["mode"] = "external"
    out["windows_host"] = landscape.get(
        "windows_host", landscape.get("user_windows_cloudtop", "")
    )
    raw_backend = str(landscape.get("default_backend", "local"))
    out["default_backend"] = (
        "local" if raw_backend == "cloudtop" else raw_backend
    )
  else:
    out["user_windows_cloudtop"] = landscape.get("user_windows_cloudtop", "")
    out["default_backend"] = landscape.get("default_backend", "cloudtop")
  out["preferred_device_and_routing"] = dict(
      landscape.get("preferred_device_and_routing") or {}
  )
  ws = landscape.get("workspace_file_signals")
  if isinstance(ws, Mapping) and (
      ws.get("scanned_dir")
      or ws.get("file_counts_by_ext")
      or ws.get("matched_tools")
  ):
    out["workspace_file_signals"] = dict(ws)
  lwp = landscape.get("local_windows_pro_probe")
  if isinstance(lwp, Mapping) and (
      lwp.get("is_local_windows")
      or lwp.get("installed_suites")
      or lwp.get("matched_local_file_suites")
  ):
    out["local_windows_pro_probe"] = dict(lwp)
  osp = landscape.get("local_opensource_probe")
  if isinstance(osp, Mapping):
    py_pkgs = osp.get("python_packages")
    cli_bins = osp.get("cli_binaries")
    out["local_opensource_probe"] = {
        "ready_packages": (
            sorted(k for k, v in py_pkgs.items() if v)
            if isinstance(py_pkgs, Mapping)
            else []
        ),
        "ready_clis": (
            sorted(k for k, v in cli_bins.items() if v)
            if isinstance(cli_bins, Mapping)
            else []
        ),
        "missing_cli_binaries": list(osp.get("missing_cli_binaries") or ()),
    }
  if not is_ext:
    ee_env = landscape.get("ee_environment")
    if isinstance(ee_env, Mapping):
      active_ee = {k: v for k, v in ee_env.items() if v}
      if active_ee:
        out["ee_environment"] = active_ee

  def _compact_active_item(item: Mapping[str, Any]) -> dict[str, Any]:
    res: dict[str, Any] = {
        "id": item.get("id", ""),
        "tier_kind": item.get("tier_kind", ""),
        "verification_tier": item.get("verification_tier", ""),
    }
    if item.get("gemcad_adapter"):
      res["adapter"] = item["gemcad_adapter"]
    if item.get("affinity_signals"):
      res["affinity_signals"] = list(item["affinity_signals"])[:4]
    if item.get("readiness_signals"):
      res["readiness_signals"] = [
          str(sig).split(":/", 1)[0] if ":/" in str(sig) else str(sig)
          for sig in (item.get("readiness_signals") or ())[:3]
      ]
    return res

  def _compact_inventory_item(item: Mapping[str, Any]) -> dict[str, Any]:
    res: dict[str, Any] = {
        "id": item.get("id", ""),
        "tier_kind": item.get("tier_kind", ""),
    }
    if item.get("gemcad_adapter"):
      res["adapter"] = item["gemcad_adapter"]
    prov = str(item.get("provisioning_path") or "").strip()
    if prov:
      res["provisioning"] = prov[:96] + ("..." if len(prov) > 96 else "")
    return res

  out["tier_1_currently_in_use"] = [
      _compact_active_item(it)
      for it in landscape.get("tier_1_currently_in_use") or ()
      if isinstance(it, Mapping)
  ]
  out["tier_2_installed_and_accessible"] = [
      _compact_active_item(it)
      for it in landscape.get("tier_2_installed_and_accessible") or ()
      if isinstance(it, Mapping)
  ]
  if is_ext:
    raw_t3 = (
        landscape.get("tier_3_supported_ecosystem")
        or landscape.get("tier_3_google_corp_inventory")
        or ()
    )
    out["tier_3_supported_ecosystem"] = [
        _compact_inventory_item(it) for it in raw_t3 if isinstance(it, Mapping)
    ]
  else:
    out["tier_3_google_corp_inventory"] = [
        _compact_inventory_item(it)
        for it in landscape.get("tier_3_google_corp_inventory") or ()
        if isinstance(it, Mapping)
    ]

  mdc = landscape.get("model_decision_context")
  if isinstance(mdc, Mapping):
    out["model_decision_context"] = {
        "pro_tool_preference": mdc.get(
            "pro_tool_preference", "commercial_first_when_available"
        ),
        "ecad_routing_recommendation": mdc.get(
            "ecad_routing_recommendation", ""
        ),
        "affinity_order": [
            "1. Prefer tier_1_currently_in_use (open windows / native files).",
            "2. Run Pro tools on the engineer's local or paired Windows host.",
            "3. Prefer Pro commercial tools in tier_2 FIRST over open-source.",
            "4. Ask the user when tool/device preference is ambiguous.",
        ],
    }
  out["inventory_details_omitted"] = True
  return out


build_tool_landscape = inspect_tool_landscape
