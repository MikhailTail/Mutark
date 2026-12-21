"""Dynamic SOLIDWORKS client capability, version, TypeLib, and FlexNet license discovery.

Different engineers and evaluation workers (Windows Cloudtops, physical Z-series
workstations, XBox eval VMs) run different SOLIDWORKS years, service packs,
installed MSI components, and floating SolidNetWork (FlexNet) license tiers.

This module eliminates hardcoded paths, versions, TypeLib versions, and assumed
license entitlements across both the Cloudtop/XBox evaluation harness and the
GemCAD Antigravity MCP plugin:
  1. Dynamically discovers SOLIDWORKS revision, release year (`1992 + major`),
     version-specific COM ProgIDs (`SldWorks.Simulation.<major-15>`), install
     roots, `.sldmat` material databases, and `.prtdot`/`.asmdot`/`.drwdot`
     document templates.
  2. Patches `win32com.gen_py.__spec__` on Python 3.12–3.15+ and dynamically
     discovers registered COM TypeLibs via `HKCR\\TypeLib` + `LoadRegTypeLib`,
     wrapping ATL dual interfaces with `_BoundDispatch` (`GetIDsOfNames`) so
     `cosworks.tlb` DISPID collisions never break Simulation calls.
  3. Queries `SW_D_LICENSE_FILE` and `lmutil.exe lmstat -a` dynamically to
     distinguish `installed_and_licensed`, `licensed_but_seats_exhausted`,
     `licensed_but_client_msi_not_installed`, `installed_but_unlicensed`, and
     `not_installed` client by client.
  4. Provides a zero-dependency pure-Python OLE2 Compound File reader for `.CWR`
     (`OUT` solver report stream) alongside the canonical 22-book SOLIDWORKS API
     documentation and internal Google code pointer catalog.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import contextlib
import ctypes
import glob
import importlib
import importlib.machinery
import inspect
import json
import math
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

# pylint: disable=g-import-not-at-top
try:
  import license_preflight
except ImportError:
  try:
    import license_preflight  # type: ignore[import-not-found,no-redef]
  except ImportError:
    license_preflight = None  # type: ignore[assignment]
# pylint: enable=g-import-not-at-top

_FLEXNET_RESULT_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def _opt_mod(module_name: str) -> Any:
  """Imports an optional or Windows-only module dynamically for cross-OS pyrefly safety."""
  return importlib.import_module(module_name)


# ---------------------------------------------------------------------------
# Canonical 22-Book SOLIDWORKS API Documentation & Internal Code Catalog
# ---------------------------------------------------------------------------

_SW_HELP_YEAR = os.environ.get("GEMCAD_SW_HELP_YEAR", "").strip() or "2025"
SW_API_DOC_BASE = (
    os.environ.get("GEMCAD_SW_API_DOC_BASE", "").strip().rstrip("/")
    or f"https://help.solidworks.com/{_SW_HELP_YEAR}/english/api"
)

CANONICAL_API_DOCS_CATALOG: dict[str, Any] = {
    "official_dassault_api_books": [
        {
            "id": "sldworksapiprogguide",
            "title": "SOLIDWORKS API Programmer's Guide & Examples",
            "namespace": "Overview / Examples",
            "typelib": "sldworks.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/sldworksapiprogguide/Overview/SolidWorks_API_Examples_and_Projects_Overview.htm"
            ),
            "add_in_guide_url": (
                f"{SW_API_DOC_BASE}/sldworksapiprogguide/Overview/Accessing_Add-ins.htm"
            ),
            "capabilities": [
                "COM attachment, ROT discovery, version-specific add-in"
                " ProgIDs, SafeArrays, selections, persistent IDs,"
                " macro/standalone patterns"
            ],
        },
        {
            "id": "sldworksapi",
            "title": "SOLIDWORKS Core API Help",
            "namespace": "SolidWorks.Interop.sldworks",
            "typelib": "sldworks.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/sldworksapi/FunctionalCategories-sldworksapi.html?id=2.0"
            ),
            "capabilities": [
                "Parts, Assemblies, 2D Drawings, BOMs, Sketches, Features,"
                " Sheet Metal, Weldments, Structure Systems, Surfacing, Mold"
                " Tools, B-Rep Topology, IMassProperty2, IMeasure,"
                " RayIntersections, InterferenceDetectionMgr"
            ],
        },
        {
            "id": "swconst",
            "title": "SOLIDWORKS Enumerations & Constants Help",
            "namespace": "SolidWorks.Interop.swconst",
            "typelib": "swconst.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/swconst/SolidWorks.Interop.swconst~SolidWorks.Interop.swconst_namespace.html"
            ),
            "capabilities": [
                "swDocumentTypes_e, swSelectType_e,"
                " swUserPreferenceStringValue_e, swSaveAsOptions_e,"
                " swMateType_e, swEndConditions_e"
            ],
        },
        {
            "id": "swsimulationapi",
            "title": "SOLIDWORKS Simulation API Help (COSMOSWorks)",
            "namespace": "SolidWorks.Interop.cosworks",
            "typelib": "Simulation\\cosworks.tlb",
            "progid_formula": "SldWorks.Simulation.<major_version - 15>",
            "typelib_guid": "{6EA0D008-D348-4CA7-A3A9-75C3A5E8D344}",
            "url": (
                f"{SW_API_DOC_BASE}/swsimulationapi/FunctionalCategories-swsimulationapi.html?id=11.1"
            ),
            "getting_started_url": (
                f"{SW_API_DOC_BASE}/swsimulationapi/GettingStarted-swsimulationapi.html?id=11.3"
            ),
            "capabilities": [
                "Linear Static, Frequency (Modal), Buckling, Steady/Transient"
                " Thermal, Design/Optimization, Nonlinear Static/Dynamic, Drop"
                " Test, Fatigue, Linear Dynamic, Pressure Vessel, Topology"
                " Study, Contacts, Connectors, Beams, Shells, Mesh Controls,"
                " ICWResults, .CWR solver databases"
            ],
        },
        {
            "id": "swmotionstudyapi",
            "title": "SOLIDWORKS Motion Studies API Help",
            "namespace": "SolidWorks.Interop.swmotionstudy",
            "typelib": "swmotionstudy.tlb",
            "entry_point": "IModelDocExtension::GetMotionStudyManager",
            "url": (
                f"{SW_API_DOC_BASE}/swmotionstudyapi/SolidWorks.Interop.swmotionstudy~SolidWorks.Interop.swmotionstudy_namespace.html"
            ),
            "capabilities": [
                "Animation, Basic Motion, Motion Analysis (rigid-body"
                " kinematics/dynamics), Motors, Springs, Dampers, Gravity, 3D"
                " Contact, Motion Plots"
            ],
        },
        {
            "id": "swdimxpertapi",
            "title": "SOLIDWORKS DimXpert & MBD GD&T API Help",
            "namespace": "SolidWorks.Interop.swdimxpert",
            "typelib": "swdimxpert.tlb",
            "entry_point": "IFeatureManager::DimXpertManager",
            "url": (
                f"{SW_API_DOC_BASE}/swdimxpertapi/SolidWorks.Interop.swdimxpert~SolidWorks.Interop.swdimxpert_namespace.html"
            ),
            "capabilities": [
                "ASME Y14.5 / ISO 1101 3D PMI, AutoDimensionScheme, Datums,"
                " Geometric Tolerances, Plus/Minus Dimensions, STEP AP242 / 3D"
                " PDF export"
            ],
        },
        {
            "id": "sustainabilityapi",
            "title": "SOLIDWORKS Sustainability API Help",
            "namespace": "SolidWorks.Interop.sustainability",
            "typelib": "sustainability.tlb",
            "entry_point": "IModelDocExtension::GetSustainability",
            "url": (
                f"{SW_API_DOC_BASE}/sustainabilityapi/GettingStarted-sustainabilityapi.html?id=12.2"
            ),
            "capabilities": [
                "Lifecycle Carbon Footprint, Energy Consumption, Air"
                " Acidification, Water Eutrophication,"
                " Manufacturing/Transport/End-of-Life region modeling"
            ],
        },
        {
            "id": "swcostingapi",
            "title": "SOLIDWORKS Costing API Help",
            "namespace": "SolidWorks.Interop.sldcostingapi",
            "typelib": "sldcostingapi.tlb",
            "entry_point": "IModelDocExtension::GetCostingManager",
            "url": (
                f"{SW_API_DOC_BASE}/swcostingapi/GettingStarted-swcostingapi.html?id=7.2"
            ),
            "capabilities": [
                "Automated Machined, Sheet Metal, Cast, Plastic, and 3D-Printed"
                " unit cost estimation"
            ],
        },
        {
            "id": "fworksapi",
            "title": "FeatureWorks API Help",
            "namespace": "SolidWorks.Interop.fworks",
            "typelib": "fworks.tlb",
            "progid_formula": "FeatureWorks.FeatureWorksApp",
            "url": (
                f"{SW_API_DOC_BASE}/fworksapi/GettingStarted-fworksapi.html?id=6.2"
            ),
            "capabilities": [
                "Automatic and interactive parametric feature recognition from"
                " imported STEP/IGES B-Reps"
            ],
        },
        {
            "id": "routingapi",
            "title": "SOLIDWORKS Routing API Help",
            "namespace": "SolidWorks.Interop.SWRoutingLib",
            "typelib": "SWRoutingLib.tlb",
            "entry_point": (
                "IAssemblyDoc::GetRouteManager (after loading sldrtadd.dll)"
            ),
            "url": (
                f"{SW_API_DOC_BASE}/routingapi/GettingStarted-routingapi.html?id=10.2"
            ),
            "capabilities": [
                "Electrical wire harnesses, cables, piping, flexible tubing,"
                " and conduit routing"
            ],
        },
        {
            "id": "toolboxapi",
            "title": "SOLIDWORKS Toolbox API Help",
            "namespace": (
                "SolidWorks.Interop.sldtoolboxconfigureaddin / swbrowser"
            ),
            "typelib": "sldtoolboxconfigureaddin.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/toolboxapi/Welcome-toolboxapi.html?id=13.0"
            ),
            "capabilities": [
                "Standard hardware fasteners (ANSI, ISO, DIN, JIS), bearings,"
                " gears, structural steel"
            ],
        },
        {
            "id": "swutilitiesapi",
            "title": "SOLIDWORKS Utilities API Help",
            "namespace": "SolidWorks.Interop.gtswutilities",
            "typelib": "gtswutilities.tlb",
            "progid_formula": "Utilities.UtilitiesApp",
            "url": (
                f"{SW_API_DOC_BASE}/swutilitiesapi/Welcome-swutilitiesapi.html?id=14.0"
            ),
            "capabilities": [
                "Compare Geometry/Features/Documents, Thickness Analysis,"
                " Symmetry Check, Geometry Analysis"
            ],
        },
        {
            "id": "dsgnchkapi",
            "title": "SOLIDWORKS Design Checker API Help",
            "namespace": "SolidWorks.Interop.dsgnchk",
            "typelib": "dsgnchk.tlb",
            "progid_formula": (
                "SWDesignChecker.SWDesignCheck.<1992 + major_version>"
            ),
            "url": (
                f"{SW_API_DOC_BASE}/dsgnchkapi/SolidWorks.Interop.dsgnchk~SolidWorks.Interop.dsgnchk_namespace.html"
            ),
            "capabilities": [
                "Automated drawing, dimensioning, font, layer, and company"
                " standards validation"
            ],
        },
        {
            "id": "swinspectionapi",
            "title": "SOLIDWORKS Inspection Add-In API Help",
            "namespace": "SolidWorks.Interop.swinspectionAddIn",
            "typelib": "swinspectionaddin.tlb",
            "progid_formula": "Inspection.ExtSwAddin",
            "url": (
                f"{SW_API_DOC_BASE}/swinspectionapi/SolidWorks.Interop.swinspectionAddIn~SolidWorks.Interop.swinspectionAddIn_namespace.html"
            ),
            "capabilities": [
                "First Article Inspection (FAI / AS9102) ballooned drawings and"
                " Excel inspection sheets"
            ],
        },
        {
            "id": "swscanto3dapi",
            "title": "ScanTo3D API Help",
            "namespace": "SolidWorks.Interop.swscanto3d",
            "typelib": "swscanto3d.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/swscanto3dapi/SolidWorks.Interop.swscanto3d~SolidWorks.Interop.swscanto3d_namespace.html"
            ),
            "capabilities": [
                "Point-cloud and mesh surface reverse-engineering"
            ],
        },
        {
            "id": "sw3dprinterapi",
            "title": "SOLIDWORKS 3D Printer API Help",
            "namespace": "SolidWorks.Interop.sw3dprinter",
            "typelib": "sw3dprinter.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/sw3dprinterapi/SolidWorks.Interop.sw3dprinter~SolidWorks.Interop.sw3dprinter_namespace.html"
            ),
            "capabilities": [
                "Additive manufacturing build-volume, slicing, and support"
                " orientation APIs"
            ],
        },
        {
            "id": "swpublishedapi",
            "title": "SOLIDWORKS Published / Add-In Broker API Help",
            "namespace": "SolidWorks.Interop.swpublished",
            "typelib": "swpublished.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/swpublishedapi/SolidWorks.Interop.swpublished~SolidWorks.Interop.swpublished_namespace.html"
            ),
            "capabilities": [
                "ISwAddin, PropertyManagerPage handlers, macro features,"
                " manipulators"
            ],
        },
        {
            "id": "swhtmlcontrolapi",
            "title": "SOLIDWORKS HTML Control API Help",
            "namespace": "SolidWorks.Interop.swhtmlcontrol",
            "typelib": "swhtmlcontrol.tlb",
            "url": (
                f"{SW_API_DOC_BASE}/swhtmlcontrolapi/SolidWorks.Interop.swhtmlcontrol~SolidWorks.Interop.swhtmlcontrol_namespace.html"
            ),
            "capabilities": [
                "Embedded HTML UI controls inside PropertyManager/Taskpane"
            ],
        },
        {
            "id": "epdmapi",
            "title": "SOLIDWORKS PDM Professional API Help",
            "namespace": "EPDM.Interop.epdm",
            "typelib": "EdmInterface.tlb",
            "progid_formula": "ConisioLib.EdmVault",
            "url": (
                f"{SW_API_DOC_BASE}/epdmapi/EPDM.Interop.epdm~EPDM.Interop.epdm_namespace.html"
            ),
            "capabilities": [
                "Vault login, read-only local cache, CheckOut/LockFile,"
                " UndoLockFile, CheckIn, BOM/Where-Used"
            ],
        },
        {
            "id": "swdocmgrapi",
            "title": "SOLIDWORKS Document Manager API Help",
            "namespace": "SolidWorks.Interop.swdocumentmgr",
            "typelib": "swdocumentmgr.dll",
            "progid_formula": "SwDocumentMgr.SwDMClassFactory",
            "url": (
                f"{SW_API_DOC_BASE}/swdocmgrapi/SolidWorks.Interop.swdocumentmgr~SolidWorks.Interop.swdocumentmgr_namespace.html"
            ),
            "capabilities": [
                "Lightweight headless metadata, custom property, configuration,"
                " and reference reading"
            ],
        },
        {
            "id": "ewdrawingsapi",
            "title": "eDrawings API Help",
            "namespace": "eDrawings.Interop.EModelViewControl",
            "typelib": "EModelView.dll",
            "url": (
                f"{SW_API_DOC_BASE}/emodelapi/eDrawings.Interop.EModelViewControl~eDrawings.Interop.EModelViewControl_namespace.html"
            ),
            "capabilities": [
                "Lightweight CAD & Simulation plot viewing/markup"
            ],
        },
        {
            "id": "flowsimulation_and_floxpress",
            "title": "SOLIDWORKS Flow Simulation & FloXpress",
            "namespace": "FloWorks / FlowSimulation",
            "typelib": "FloXpress\\bin\\floworks.tlb",
            "url": (
                "https://help.solidworks.com/2025/english/SolidWorks/cworks/c_Flow_Simulation_Overview.htm"
            ),
            "capabilities": [
                "Internal/external Navier-Stokes CFD, conjugate heat transfer,"
                " electronic cooling (requires separate SOLIDWORKS Flow"
                " Simulation MSI + cae_cosmosfloworkspe seat)"
            ],
        },
    ],
    "google_internal_code_pointers": [
        {
            "name": "GemCAD & SOLIDWORKS AI Benchmark Suite",
            "piper_path": (
                "repo/prototypes/projects/physical_engineering/"
            ),
            "key_modules": [
                "harness/sw_client_capabilities.py",
                "harness/sw_worker_pool.py",
                "harness/sw_full_toolkit.py",
                "harness/sw_tool_catalog.json",
                "tool_harness/sw_stateful_tools.py",
                "gemcad/solidworks_adapter.py",
                "gemcad/gemcad_mcp_server.py",
            ],
        },
        {
            "name": "SOLIDWORKS Verifier Prototype",
            "piper_path": (
                "repo/prototypes/gdm/users/piccinno/solidworks_verifier/"
            ),
            "key_modules": [
                "COM model verification and geometry grading utilities"
            ],
        },
        {
            "name": "GDM CAD Eval Common Reference Library",
            "drive_folder_id": "1lp-nRb-vIdyYK8hYHOblyaamk6mCFt9F",
            "archive_subpath": "gdm-cad-set-20261020/common/",
            "key_modules": [
                "solidworks_session.py (ROT attach, byref_i4/byref_bstr)",
                (
                    "solidworks_simulation.py (late-bound ICosmosWorks &"
                    " HKCR\\TypeLib scan)"
                ),
                (
                    "solidworks_cwr.py (OLE2 .CWR OUT stream reader &"
                    " fortran_float)"
                ),
                (
                    "solidworks_materials.py, solidworks_assembly.py,"
                    " solidworks_measure.py, solidworks_rays.py"
                ),
            ],
        },
    ],
}

# Mapping of FlexNet feature names on SolidNetWork license servers to capabilities.
FLEXNET_FEATURE_DESCRIPTIONS: dict[str, dict[str, Any]] = {
    "solidworks": {
        "label": (
            "SOLIDWORKS Standard (Core 3D CAD, Assemblies, Drawings, Sheet"
            " Metal, Weldments)"
        ),
        "tier_rank": 1,
    },
    "swofficepro": {
        "label": (
            "SOLIDWORKS Professional (Toolbox, FeatureWorks, Costing, Design"
            " Checker, Utilities)"
        ),
        "tier_rank": 2,
    },
    "swofficepremium": {
        "label": (
            "SOLIDWORKS Premium (Routing, ScanTo3D, Advanced Surface"
            " Flattening, Linear Static & Motion)"
        ),
        "tier_rank": 3,
    },
    "cae_cwstd": {
        "label": (
            "SOLIDWORKS Simulation Standard (Linear Static, Fatigue, Motion)"
        ),
        "sim_rank": 1,
    },
    "cae_cwpro": {
        "label": (
            "SOLIDWORKS Simulation Professional (Frequency/Modal, Buckling,"
            " Thermal, Drop Test, Optimization, Topology, Pressure Vessel)"
        ),
        "sim_rank": 2,
    },
    "cae_cwadvpro": {
        "label": (
            "SOLIDWORKS Simulation Premium (Nonlinear Static/Dynamic, Linear"
            " Dynamic, Composites + all Sim Pro studies)"
        ),
        "sim_rank": 3,
    },
    "cae_cosmosmotion": {
        "label": (
            "SOLIDWORKS Motion (Rigid-body kinematic & dynamic motion analysis)"
        ),
        "sim_rank": 1,
    },
    "cae_cosmosfloworkspe": {
        "label": (
            "SOLIDWORKS Flow Simulation (3D Navier-Stokes CFD & Conjugate Heat"
            " Transfer)"
        ),
    },
    "cae_cosmosfloworks_elec": {
        "label": (
            "SOLIDWORKS Flow Simulation Electronic Cooling Module (Joule"
            " heating, heat pipes, two-resistor IC packages)"
        ),
    },
    "cae_cosmosfloworks_hvac": {
        "label": (
            "SOLIDWORKS Flow Simulation HVAC Module (Radiation, comfort"
            " parameters)"
        ),
    },
    "plastics_std": {"label": "SOLIDWORKS Plastics Standard (Injection fill)"},
    "plastics_advanced": {
        "label": "SOLIDWORKS Plastics Professional (Fill + Pack)"
    },
    "plastics_premium": {
        "label": "SOLIDWORKS Plastics Premium (Fill + Pack + Cool + Warp)"
    },
    "camstd": {"label": "SOLIDWORKS CAM Standard (2.5-axis milling)"},
    "campro": {
        "label": (
            "SOLIDWORKS CAM Professional (Assembly machining, turning,"
            " high-speed)"
        )
    },
    "swpdmstd_cadeditor": {"label": "SOLIDWORKS PDM Standard CAD Editor"},
    "swepdm_cadeditorandweb": {
        "label": "SOLIDWORKS PDM Professional CAD Editor & Web"
    },
    "swepdm_contributor": {"label": "SOLIDWORKS PDM Professional Contributor"},
    "swepdm_viewer": {"label": "SOLIDWORKS PDM Professional Viewer"},
    "swinspection_std": {"label": "SOLIDWORKS Inspection Standard"},
    "swinspection_pro": {"label": "SOLIDWORKS Inspection Professional"},
    "swmbd_std": {"label": "SOLIDWORKS MBD Standard (3D PDF / STEP AP242 PMI)"},
    "sustainability": {"label": "SOLIDWORKS Sustainability Full"},
}

# Official SOLIDWORKS API Enum Return-Code Symbol Tables (verbatim from swconst.tlb / cosworks.tlb / swmotionstudy.tlb).
SW_LOAD_ADDIN_ERROR_ENUM: dict[int, str] = {
    0: "swAddin_Success",
    1: "swAddin_UnknownError",
    2: "swAddin_InvalidFileName",
    3: "swAddin_RegistrationError",
    4: "swAddin_LicenseError",
    5: "swAddin_AlreadyLoaded",
}

SWS_STUDY_CREATION_ERROR_ENUM: dict[int, str] = {
    0: "swsStudyCreationError_None",
    1: "swsStudyCreationError_InvalidStudyName",
    2: "swsStudyCreationError_InvalidStudyType",
    3: "swsStudyCreationError_NoLicense",
}

SW_MOTION_STUDY_TYPE_ENUM: dict[int, str] = {
    1: "swMotionStudyTypeAnimation",
    2: "swMotionStudyTypeBasicMotion",
    4: "swMotionStudyTypeAnalysis",
    8: "swMotionStudyTypeLegacyCOSMOSMotion",
}


def extract_native_com_error(exc: BaseException | None) -> dict[str, Any]:
  """Extracts verbatim Win32/OLE COM error fields from `pywintypes.com_error` or `OSError` without inventing prose."""
  if exc is None:
    return {}
  out: dict[str, Any] = {
      "exception_type": type(exc).__name__,
  }
  args = getattr(exc, "args", ()) or ()
  hresult: int | None = None
  if len(args) >= 1 and isinstance(args[0], int):
    hresult = int(args[0])
  elif isinstance(getattr(exc, "hresult", None), int):
    hresult = int(getattr(exc, "hresult"))
  elif isinstance(getattr(exc, "winerror", None), int):
    hresult = int(getattr(exc, "winerror"))

  if hresult is not None:
    out["hresult"] = hresult
    out["hresult_hex"] = f"0x{hresult & 0xFFFFFFFF:08X}"

  os_strerror = ""
  if len(args) >= 2 and isinstance(args[1], str) and args[1].strip():
    os_strerror = args[1].strip()
  elif hresult is not None and platform.system().lower() == "windows":
    try:
      win32api = _opt_mod("win32api")
      msg = str(win32api.FormatMessage(hresult) or "").strip()
      if msg:
        os_strerror = msg
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  if os_strerror:
    out["os_strerror"] = os_strerror

  if len(args) >= 3 and isinstance(args[2], tuple) and len(args[2]) >= 6:
    wcode, src, desc, help_file, help_ctx, scode = args[2][:6]
    excep: dict[str, Any] = {}
    if wcode is not None:
      excep["wcode"] = int(wcode) if isinstance(wcode, int) else wcode
    if src:
      excep["source"] = str(src)
    if desc:
      excep["description"] = str(desc).strip()
    if help_file:
      excep["help_file"] = str(help_file)
    if help_ctx is not None:
      excep["help_context"] = help_ctx
    if isinstance(scode, int):
      excep["scode"] = int(scode)
      excep["scode_hex"] = f"0x{scode & 0xFFFFFFFF:08X}"
    if excep:
      out["excepinfo"] = excep

  if len(args) >= 4 and args[3] is not None:
    out["argerror"] = args[3]

  if "os_strerror" not in out and "excepinfo" not in out:
    raw_txt = str(exc).strip()
    if raw_txt:
      out["raw_exception_str"] = raw_txt
  return out


def format_native_api_failure(
    api_method: str,
    return_value: Any = "__unset__",
    enum_code: int | None = None,
    enum_map: Mapping[int, str] | None = None,
    com_exc: BaseException | None = None,
    capability_status: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Formats an API failure strictly from verbatim COM/SOLIDWORKS return codes and OS/IErrorInfo records."""
  info: dict[str, Any] = {"api_method": str(api_method)}
  parts: list[str] = [str(api_method)]
  if return_value != "__unset__":
    info["api_return"] = return_value
    parts.append(f"returned {return_value!r}")
  if (
      enum_code is None
      and isinstance(return_value, int)
      and not isinstance(return_value, bool)
  ):
    enum_code = int(return_value)
  if enum_code is not None:
    info["sw_error_code"] = int(enum_code)
    sym = (enum_map or {}).get(int(enum_code), "")
    if sym:
      info["sw_enum_symbol"] = sym
      parts.append(f"[{sym}={int(enum_code)}]")
  if com_exc is not None:
    com_dict = extract_native_com_error(com_exc)
    if com_dict:
      info["native_com_error"] = com_dict
      hr_hex = com_dict.get("hresult_hex", "")
      os_msg = com_dict.get("os_strerror", "")
      ex_desc = (com_dict.get("excepinfo") or {}).get("description", "")
      ex_scode = (com_dict.get("excepinfo") or {}).get("scode_hex", "")
      err_bits = [
          b
          for b in (
              hr_hex,
              os_msg,
              ex_scode,
              ex_desc,
              com_dict.get("raw_exception_str", ""),
          )
          if b
      ]
      if err_bits:
        parts.append("COM " + " | ".join(err_bits))
  if capability_status is not None:
    info["capability_status"] = dict(capability_status)
  info["api_error"] = " ".join(parts)
  return info


_CAPABILITY_CONTEXT_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "module",
        "flow_simulation_cfd",
        (
            "fwsim",
            "floefd",
            "floworks.app",
            "fw03.dll",
            "efdapi",
            "nikapi",
            "flowsimulation",
            "cosmosfloworks",
            "d08d09b9-5944-48df-9269-936c312a2fee",
            "d93c4797-c108-4bcd-a2d4-238427b71e1a",
            "6d1ee5d5-2b98-4012-a2de-b122dfbc04b9",
            "5c1bb860-261b-4e38-a350-5db7d6c66567",
        ),
    ),
    ("module", "floxpress", ("floxpress", "floworks.tlb")),
    (
        "module",
        "motion_studies",
        (
            "solidworks.motion",
            "motionstudy",
            "setstudytype",
            "cmotionsw_wrapper",
            "swmotionstudy",
        ),
    ),
    (
        "module",
        "sustainability",
        ("getsustainability", "sustainabilityapp", "sustainability.dll"),
    ),
    ("module", "costing", ("getcostingmanager", "costing.addin", "sldcosting")),
    ("module", "plastics", ("plastics.addin", "swplastics")),
    ("module", "cam", ("solidworkscam", "cwcam.dll")),
    ("module", "routing", ("swrouting", "sldrtadd")),
    ("module", "pdm_vault_client", ("conisiolib", "edmvault")),
    ("study", "thermal", ("hstar.exe",)),
    ("study", "nonlinear", ("nstardll.dll",)),
    ("study", "topology", ("smatsotoscapython", "topologystudymanager")),
    ("study", "fatigue", ("fat.exe",)),
)


def match_unavailable_capability_from_context(
    context_text: str,
    capabilities: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
  """Matches failed code/API targets against discovered client capabilities when a referenced module/solver is unavailable."""
  if not context_text or not isinstance(capabilities, Mapping):
    return None
  low = context_text.lower()
  raw_mods = capabilities.get("modules")
  mods: Mapping[str, Any] = raw_mods if isinstance(raw_mods, Mapping) else {}
  raw_sim = capabilities.get("simulation_tier")
  sim_tier: Mapping[str, Any] = raw_sim if isinstance(raw_sim, Mapping) else {}
  raw_ents = sim_tier.get("study_entitlements")
  study_ents: Mapping[str, Any] = (
      raw_ents if isinstance(raw_ents, Mapping) else {}
  )
  matched_unavailable: dict[str, Any] = {}
  for kind, key, needles in _CAPABILITY_CONTEXT_RULES:
    if not any(n in low for n in needles):
      continue
    if kind == "module":
      mod_val = mods.get(key)
      if isinstance(mod_val, Mapping):
        entry = dict(mod_val)
        if not entry.get("available", True) or (
            key == "motion_studies"
            and not entry.get(
                "motion_analysis_available", entry.get("available", True)
            )
        ):
          matched_unavailable[key] = entry
    elif kind == "study":
      study_val = study_ents.get(key)
      if isinstance(study_val, Mapping):
        entry = dict(study_val)
        if not entry.get("native_solver_available", True):
          matched_unavailable[f"simulation_study_{key}"] = entry
  return matched_unavailable or None


# Simulation study types (swsAnalysisStudyType_e), minimum Simulation rank, and required solver binaries.
# sim_rank: 1 = Sim Standard / SW Premium, 2 = Sim Professional, 3 = Sim Premium.
SIMULATION_STUDY_REQUIREMENTS: dict[str, dict[str, Any]] = {
    "static": {
        "study_type_id": 0,
        "min_sim_rank": 1,
        "allow_sw_premium": True,
        "required_solver_binaries": ("star.exe",),
        "label": "Linear Static (Stress, Displacement, FOS, CTE)",
    },
    "frequency": {
        "study_type_id": 1,
        "min_sim_rank": 2,
        "allow_sw_premium": False,
        "required_solver_binaries": ("star.exe",),
        "label": "Frequency / Modal Eigenvalue Analysis",
    },
    "buckling": {
        "study_type_id": 2,
        "min_sim_rank": 2,
        "allow_sw_premium": False,
        "required_solver_binaries": ("star.exe",),
        "label": "Linearized Eigenvalue Buckling",
    },
    "thermal": {
        "study_type_id": 3,
        "min_sim_rank": 2,
        "allow_sw_premium": False,
        "required_solver_binaries": ("hstar.exe",),
        "label": (
            "Steady-State & Transient Conduction/Convection/Radiation Thermal"
        ),
    },
    "optimization": {
        "study_type_id": 4,
        "min_sim_rank": 2,
        "allow_sw_premium": False,
        "required_solver_binaries": ("star.exe",),
        "label": "Parametric Design & Optimization Study",
    },
    "nonlinear": {
        "study_type_id": 5,
        "min_sim_rank": 3,
        "allow_sw_premium": False,
        "required_solver_binaries": ("star.exe", "nstardll.dll"),
        "label": (
            "Nonlinear Static & Nonlinear Dynamic (Large"
            " Strain/Plasticity/Contact)"
        ),
    },
    "drop_test": {
        "study_type_id": 6,
        "min_sim_rank": 2,
        "allow_sw_premium": False,
        "required_solver_binaries": ("dstar.exe",),
        "label": "Explicit Dynamic Impact / Drop Test",
    },
    "fatigue": {
        "study_type_id": 7,
        "min_sim_rank": 1,
        "allow_sw_premium": False,
        "required_solver_binaries": ("fat.exe",),
        "label": "High/Low-Cycle S-N Fatigue",
    },
    "dynamic": {
        "study_type_id": 8,
        "min_sim_rank": 3,
        "allow_sw_premium": False,
        "required_solver_binaries": ("dstar.exe",),
        "label": (
            "Linear Dynamic (Modal Time History, Harmonic, Random Vibration,"
            " Response Spectrum)"
        ),
    },
    "pressure_vessel": {
        "study_type_id": 9,
        "min_sim_rank": 2,
        "allow_sw_premium": False,
        "required_solver_binaries": ("star.exe",),
        "label": "ASME Stress Linearization Pressure Vessel Design",
    },
    "topology": {
        "study_type_id": 13,
        "min_sim_rank": 2,
        "allow_sw_premium": False,
        "required_solver_binaries": (
            r"Topology\code\bin\SMATsoToscaPython.exe",
        ),
        "label": "SIMP Stiffness-to-Weight Topology Optimization",
    },
}


# ---------------------------------------------------------------------------
# Python 3.12+ / 3.15 win32com.gen_py Fix & Name-Bound COM Dispatch Helpers
# ---------------------------------------------------------------------------


def ensure_gen_py_spec() -> bool:
  """Ensures `win32com.gen_py.__spec__` is initialized on Python 3.12–3.15+.

  Python 3.12+ `importlib.resources` raises `TypeError: Cannot access resources
  for 'win32com.gen_py' as it does not appear to correspond to an importable
  module (its __spec__ is None)` inside `gencache.EnsureModule` unless patched.
  """
  try:
    gen_py = _opt_mod("win32com.gen_py")
  except ImportError:
    return False
  if getattr(gen_py, "__spec__", None) is None:
    spec = importlib.machinery.ModuleSpec(
        "win32com.gen_py", None, is_package=True
    )
    spec.submodule_search_locations = list(getattr(gen_py, "__path__", []))
    gen_py.__spec__ = spec
  return True


class _MethodNameOleProxy:
  """Redirects `Invoke` / `InvokeTypes` to a runtime-resolved `GetIDsOfNames` DISPID."""

  def __init__(self, ole_obj: Any, resolved_dispid: int | None):
    self._ole = ole_obj
    self._dispid = resolved_dispid

  def InvokeTypes(
      self,
      dispid: int,
      lcid: int,
      flags: int,
      ret_type: Any,
      arg_types: Any,
      *args: Any,
  ) -> Any:
    target = self._dispid if self._dispid is not None else dispid
    norm_args: list[Any] = []
    for idx, arg in enumerate(args):
      vt = None
      if isinstance(arg_types, (list, tuple)) and idx < len(arg_types):
        at_i = arg_types[idx]
        if isinstance(at_i, (list, tuple)) and at_i:
          vt = at_i[0]
      if (
          vt == 9
      ):  # VT_DISPATCH expects PyIDispatch or None (never a Python VARIANT/wrapper instance)
        if (
            hasattr(arg, "varianttype")
            and getattr(arg, "value", "__non_none__") is None
        ):
          norm_args.append(None)
          continue
        if hasattr(arg, "_oleobj_"):
          norm_args.append(getattr(arg, "_oleobj_"))
          continue
      norm_args.append(arg)
    return self._ole.InvokeTypes(
        target, lcid, flags, ret_type, arg_types, *norm_args
    )

  def Invoke(
      self, dispid: int, lcid: int, flags: int, result_wanted: int, *args: Any
  ) -> Any:
    target = self._dispid if self._dispid is not None else dispid
    return self._ole.Invoke(target, lcid, flags, result_wanted, *args)

  def __getattr__(self, attr: str) -> Any:
    return getattr(self._ole, attr)


def _unwrap_com_dispatch_target(raw_obj: Any) -> Any:
  """Unwraps win32com `[out]` ByRef tuples such as `(com_obj, err)` to the COM object."""
  if not isinstance(raw_obj, tuple):
    return raw_obj
  for elem in raw_obj:
    if elem is not None and (
        hasattr(elem, "_oleobj_") or hasattr(elem, "QueryInterface")
    ):
      return elem
  for elem in raw_obj:
    if isinstance(elem, tuple):
      nested = _unwrap_com_dispatch_target(elem)
      if nested is not None:
        return nested
  return None


class BoundComDispatch:
  """Wraps a `makepy` `DispatchBaseClass` so every member resolves its DISPID by name.

  Why this is essential for SOLIDWORKS Simulation (`cosworks.tlb`):
  Derived interfaces (`ICWForce`, `ICWRestraint`, `ICWTemperature`,
  `ICWHeatPower`,
  `ICWConvection`) reuse `[id(1)]..[id(8)]` in `cosworks.tlb`, which collide
  with
  the base `ICWLoadsAndRestraints` interface (`Name`, `Type`, `State`). At
  runtime
  SOLIDWORKS C++ ATL offsets derived DISPIDs (`0x10001+`) dynamically via
  `IDispatch::GetIDsOfNames`, so static TypeLib DISPIDs hit the wrong vtable
  slot!
  """

  def __init__(self, iface_cls: Any, raw_obj: Any):
    pythoncom = _opt_mod("pythoncom")

    target = _unwrap_com_dispatch_target(raw_obj)
    if target is None:
      raise TypeError(
          f"Cannot bind {getattr(iface_cls, '__name__', iface_cls)} to None or"
          f" empty COM tuple {raw_obj!r}"
      )
    ole = getattr(target, "_oleobj_", target)
    ole = ole.QueryInterface(pythoncom.IID_IDispatch)
    inst = iface_cls(ole)
    object.__setattr__(self, "_inst", inst)
    object.__setattr__(self, "_ole", ole)
    object.__setattr__(self, "_cls", iface_cls)
    object.__setattr__(self, "_id_cache", {})

  def _resolve_dispid(
      self, member_name: str, fallback_id: int | None
  ) -> int | None:
    cache: dict[str, int | None] = object.__getattribute__(self, "_id_cache")
    if member_name in cache:
      return cache[member_name]
    ole = object.__getattribute__(self, "_ole")
    try:
      real_id = int(ole.GetIDsOfNames(0, member_name))
    except Exception:  # pylint: disable=broad-exception-caught
      real_id = fallback_id
    cache[member_name] = real_id
    return real_id

  def __getattr__(self, name: str) -> Any:
    ole = object.__getattribute__(self, "_ole")
    if name == "_oleobj_":
      return ole
    inst = object.__getattribute__(self, "_inst")
    cls = object.__getattribute__(self, "_cls")
    prop_get = getattr(cls, "_prop_map_get_", {})
    if name in prop_get:
      entry = prop_get[name]
      rid = self._resolve_dispid(name, entry[0])
      target_id = rid if rid is not None else entry[0]
      if len(entry) >= 6:
        return inst._ApplyTypes_(target_id, *entry[1:])
      result_clsid = entry[5] if len(entry) > 5 else None
      return inst._ApplyTypes_(
          target_id, entry[1], entry[2], entry[3], name, result_clsid
      )
    fn = getattr(cls, name, None)
    if callable(fn):

      def _caller(*args: Any, **kwargs: Any) -> Any:
        rid = self._resolve_dispid(name, None)
        tmp = cls(_MethodNameOleProxy(ole, rid))
        return getattr(tmp, name)(*args, **kwargs)

      return _caller
    return getattr(inst, name)

  def __setattr__(self, name: str, value: Any) -> None:
    cls = object.__getattribute__(self, "_cls")
    ole = object.__getattribute__(self, "_ole")
    prop_put = getattr(cls, "_prop_map_put_", {})
    if name in prop_put:
      default_args, def_extra = prop_put[name]
      rid = self._resolve_dispid(name, default_args[0])
      target_id = rid if rid is not None else default_args[0]
      ole.Invoke(*(
          (target_id,) + tuple(default_args[1:]) + (value,) + tuple(def_extra)
      ))
      return
    object.__setattr__(self, name, value)


def bind_iface(typelib_mod: Any, raw_obj: Any, iface_name: str) -> Any:
  """Binds `raw_obj` to `iface_name` in `typelib_mod` with runtime `GetIDsOfNames` resolution."""
  target = _unwrap_com_dispatch_target(raw_obj)
  if target is None:
    return None
  iface_cls = getattr(typelib_mod, iface_name)
  return BoundComDispatch(iface_cls, target)


def discover_typelib_from_registry(
    description_prefix: str = "SolidWorks Simulation",
    fallback_guids: tuple[str, ...] = (
        "{6EA0D008-D348-4CA7-A3A9-75C3A5E8D344}",
    ),
    max_major: int = 40,
) -> dict[str, Any]:
  """Discovers a registered COM TypeLib `(guid, major, minor, description)` without hardcoding."""
  if platform.system().lower() != "windows":
    return {"found": False, "reason": "non_windows_host"}

  ensure_gen_py_spec()
  try:
    winreg = _opt_mod("winreg")
    try:
      pythoncom_probe = _opt_mod("pythoncom")
      pywintypes_probe = _opt_mod("pywintypes")
    except Exception:  # pylint: disable=broad-exception-caught
      pythoncom_probe = None
      pywintypes_probe = None

    best: tuple[str, int, int, str] | None = None
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "TypeLib") as root:
      num_keys = winreg.QueryInfoKey(root)[0]
      for i in range(num_keys):
        try:
          guid = winreg.EnumKey(root, i)
          with winreg.OpenKey(root, guid) as gkey:
            for j in range(winreg.QueryInfoKey(gkey)[0]):
              ver_str = winreg.EnumKey(gkey, j)
              desc = str(winreg.QueryValue(gkey, ver_str) or "")
              if desc.lower().startswith(description_prefix.lower()):
                maj_raw, _, min_raw = ver_str.partition(".")
                min_tok = min_raw or "0"
                cand_pairs: list[tuple[int, int]] = []
                if maj_raw.isdigit() and min_tok.isdigit():
                  cand_pairs.append((int(maj_raw, 10), int(min_tok, 10)))
                try:
                  hex_pair = (int(maj_raw, 16), int(min_tok, 16))
                  if hex_pair not in cand_pairs:
                    cand_pairs.append(hex_pair)
                except ValueError:
                  pass
                for maj, mnr in cand_pairs:
                  if (
                      pythoncom_probe is not None
                      and pywintypes_probe is not None
                  ):
                    try:
                      pythoncom_probe.LoadRegTypeLib(
                          pywintypes_probe.IID(guid), maj, mnr
                      )
                    except Exception:  # pylint: disable=broad-exception-caught
                      continue
                  if best is None or (maj, mnr) > (best[1], best[2]):
                    best = (guid, maj, mnr, desc)
        except OSError:
          continue
    if best is not None:
      return {
          "found": True,
          "guid": best[0],
          "major": best[1],
          "minor": best[2],
          "description": best[3],
          "discovery_method": "hkcr_typelib_scan",
      }
  except Exception:  # pylint: disable=broad-exception-caught
    pass

  # Fallback: probe known GUIDs across descending major versions via LoadRegTypeLib.
  try:
    pythoncom = _opt_mod("pythoncom")
    pywintypes = _opt_mod("pywintypes")

    for guid in fallback_guids:
      for maj in range(max_major, 0, -1):
        try:
          tlib = pythoncom.LoadRegTypeLib(pywintypes.IID(guid), maj, 0)
          doc = tlib.GetDocumentation(-1)
          desc = str(doc[1] or doc[0] or "")
          return {
              "found": True,
              "guid": guid,
              "major": maj,
              "minor": 0,
              "description": desc,
              "discovery_method": "load_reg_typelib_probe",
          }
        except Exception:  # pylint: disable=broad-exception-caught
          continue
  except Exception:  # pylint: disable=broad-exception-caught
    pass

  return {
      "found": False,
      "reason": f"typelib_not_registered:{description_prefix}",
  }


def load_cosworks_typelib_dynamic(
    pool_root: str = r"C:\sw_pool",
) -> tuple[Any, dict[str, Any]]:
  """Loads the registered `cosworks` Simulation `makepy` module dynamically.

  Supports SOLIDWORKS 2022–2025+ across both gWindows Cloudtops and XBox Win11
  VMs by trying:
    1. `HKCR\\TypeLib` description scan (`SolidWorks Simulation ...`)
    2. `LoadRegTypeLib` descending major-version probe
    3. On-disk `cosworks.tlb` or `RegAsm.exe SolidWorks.Interop.cosworks.dll
    /tlb`
       followed by `makepy.GenerateFromTypeLibSpec`.
  """
  ensure_gen_py_spec()
  info = discover_typelib_from_registry("SolidWorks Simulation")
  if info.get("found"):
    try:
      gencache = _opt_mod("win32com.client.gencache")
      mod = gencache.EnsureModule(
          info["guid"], 0, int(info["major"]), int(info["minor"])
      )
      if mod is not None and hasattr(mod, "ICosmosWorks"):
        return mod, info
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  if platform.system().lower() == "windows":
    pythoncom = _opt_mod("pythoncom")
    pywintypes = _opt_mod("pywintypes")
    gencache = _opt_mod("win32com.client.gencache")
    makepy = _opt_mod("win32com.client.makepy")

    cos_guid = "{6EA0D008-D348-4CA7-A3A9-75C3A5E8D344}"
    for maj_probe in range(30, 12, -1):
      try:
        pythoncom.LoadRegTypeLib(pywintypes.IID(cos_guid), maj_probe, 0)
        mod = gencache.EnsureModule(cos_guid, 0, maj_probe, 0)
        if mod is not None and hasattr(mod, "ICosmosWorks"):
          return mod, {
              "found": True,
              "guid": cos_guid,
              "major": maj_probe,
              "minor": 0,
              "discovery_method": "load_reg_typelib_probe",
          }
      except Exception:  # pylint: disable=broad-exception-caught
        continue

    tlb_candidates: list[str] = []
    for pat in (r"C:\Program Files\SOLIDWORKS*\**\cosworks.tlb",):
      for hit in glob.glob(pat, recursive=True):
        if hit not in tlb_candidates:
          tlb_candidates.append(hit)

    regasm = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\RegAsm.exe"
    if not tlb_candidates and os.path.isfile(regasm):
      os.makedirs(pool_root, exist_ok=True)
      tlb_out = os.path.join(pool_root, "cosworks.tlb")
      if os.path.isfile(tlb_out) and os.path.getsize(tlb_out) > 4096:
        tlb_candidates.append(tlb_out)
      else:
        for dll_p in glob.glob(
            r"C:\Program Files\SOLIDWORKS*\**\SolidWorks.Interop.cosworks.dll",
            recursive=True,
        ):
          try:
            tmp_dir = tempfile.mkdtemp(dir=pool_root, prefix=".cosworks_tlb_")
          except OSError:
            continue
          tlb_tmp = os.path.join(tmp_dir, "cosworks.tlb")
          try:
            try:
              subprocess.run(
                  [regasm, dll_p, f"/tlb:{tlb_tmp}", "/silent"],
                  stdin=subprocess.DEVNULL,
                  check=False,
                  capture_output=True,
                  text=True,
                  encoding="utf-8",
                  errors="replace",
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                  timeout=30,
              )
            except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
              continue
            if os.path.isfile(tlb_tmp) and os.path.getsize(tlb_tmp) > 4096:
              try:
                os.replace(tlb_tmp, tlb_out)
              except OSError:
                if os.path.isfile(tlb_out) and os.path.getsize(tlb_out) > 4096:
                  tlb_candidates.append(tlb_out)
                  break
                continue
              tlb_candidates.append(tlb_out)
              break
          finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    for tlb_path in tlb_candidates:
      try:
        tlb = pythoncom.LoadTypeLib(tlb_path)
        try:
          pythoncom.RegisterTypeLib(tlb, tlb_path)
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        attr = list(tlb.GetLibAttr())
        t_iid, t_lcid, t_maj, t_min = (
            str(attr[0]),
            int(attr[1]),
            int(attr[3]),
            int(attr[4]),
        )
        makepy.GenerateFromTypeLibSpec(tlb_path)
        mod = gencache.GetModuleForTypelib(t_iid, t_lcid, t_maj, t_min)
        if mod is None:
          mod = gencache.EnsureModule(t_iid, t_lcid, t_maj, t_min)
        if mod is not None and hasattr(mod, "ICosmosWorks"):
          return mod, {
              "found": True,
              "guid": t_iid,
              "major": t_maj,
              "minor": t_min,
              "tlb_path": tlb_path,
              "discovery_method": "tlb_or_regasm_export",
          }
      except Exception:  # pylint: disable=broad-exception-caught
        continue

  raise RuntimeError(
      "SOLIDWORKS Simulation TypeLib (cosworks.tlb) is not registered on this"
      " machine. Ensure SOLIDWORKS Simulation MSI is installed."
  )


# ---------------------------------------------------------------------------
# Pure-Python OLE2 Compound File (.CWR) Solver Report Reader
# ---------------------------------------------------------------------------


def fortran_float(text_val: str) -> float | None:
  """Parses Fortran-printed floats such as `-.27695E+01` or `1.2345-102`."""
  s = str(text_val or "").strip()
  if not s:
    return None
  if s.startswith("-."):
    s = "-0." + s[2:]
  elif s.startswith("+."):
    s = "0." + s[2:]
  elif s.startswith("."):
    s = "0" + s
  # Handle Fortran exponent without 'E' (e.g., `1.2345-005` -> `1.2345E-005`)
  s = re.sub(r"(?<=\d)([+-]\d{2,3})$", r"E\1", s)
  try:
    return float(s)
  except ValueError:
    return None


def _read_ole2_stream_pure_python(
    cfb_path: str, target_stream_name: str = "OUT", max_bytes: int = 4_000_000
) -> bytes | None:
  """Reads a named stream from an OLE2 Compound File Binary (`.CWR`) using stdlib `struct` only."""
  with open(cfb_path, "rb") as fh:
    header = fh.read(512)
    if len(header) < 512 or header[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
      return None
    sector_shift = struct.unpack_from("<H", header, 30)[0]
    mini_sector_shift = struct.unpack_from("<H", header, 32)[0]
    sector_size = 1 << sector_shift
    mini_sector_size = 1 << mini_sector_shift
    num_fat_sectors = struct.unpack_from("<I", header, 44)[0]
    first_dir_sector = struct.unpack_from("<I", header, 48)[0]
    mini_cutoff = struct.unpack_from("<I", header, 56)[0]
    first_minifat_sector = struct.unpack_from("<I", header, 60)[0]
    num_minifat_sectors = struct.unpack_from("<I", header, 64)[0]
    first_difat_sector = struct.unpack_from("<I", header, 68)[0]
    num_difat_sectors = struct.unpack_from("<I", header, 72)[0]

    difat = list(struct.unpack_from("<109I", header, 76))
    difat_sec = first_difat_sector
    entries_per_difat = (sector_size // 4) - 1
    for _ in range(num_difat_sectors):
      if difat_sec >= 0xFFFFFFFC:
        break
      fh.seek((difat_sec + 1) * sector_size)
      buf = fh.read(sector_size)
      if len(buf) < sector_size:
        break
      vals = struct.unpack(f"<{sector_size // 4}I", buf)
      difat.extend(vals[:entries_per_difat])
      difat_sec = vals[-1]

    fat: list[int] = []
    ints_per_sec = sector_size // 4
    for sec in difat[:num_fat_sectors]:
      if sec >= 0xFFFFFFFC:
        continue
      fh.seek((sec + 1) * sector_size)
      buf = fh.read(sector_size)
      if len(buf) < sector_size:
        break
      fat.extend(struct.unpack(f"<{ints_per_sec}I", buf))

    def _read_chain(start_sec: int, byte_limit: int) -> bytes:
      out = bytearray()
      cur = start_sec
      seen: set[int] = set()
      while 0 <= cur < len(fat) and cur < 0xFFFFFFFC and len(out) < byte_limit:
        if cur in seen:
          break
        seen.add(cur)
        fh.seek((cur + 1) * sector_size)
        take = min(sector_size, byte_limit - len(out))
        out.extend(fh.read(take))
        cur = fat[cur]
      return bytes(out)

    dir_bytes = _read_chain(first_dir_sector, 4_000_000)
    root_start = 0
    root_size = 0
    target_entry: tuple[int, int] | None = None
    want_upper = target_stream_name.upper()

    for idx, off in enumerate(range(0, len(dir_bytes) - 127, 128)):
      entry = dir_bytes[off : off + 128]
      name_cb = struct.unpack_from("<H", entry, 64)[0]
      obj_type = entry[66]
      if obj_type == 0 or name_cb < 2 or name_cb > 64:
        continue
      name = entry[: max(0, name_cb - 2)].decode("utf-16-le", errors="ignore")
      start_sec = struct.unpack_from("<I", entry, 116)[0]
      size_val = (
          struct.unpack_from("<Q", entry, 120)[0]
          if sector_shift >= 12
          else struct.unpack_from("<I", entry, 120)[0]
      )
      if idx == 0 or obj_type == 5:
        root_start = start_sec
        root_size = int(size_val)
      elif obj_type == 2 and name.upper() == want_upper:
        target_entry = (start_sec, int(size_val))

    if target_entry is None:
      return None

    t_start, t_size = target_entry
    read_len = min(t_size, max_bytes)
    if t_size >= mini_cutoff or num_minifat_sectors == 0:
      return _read_chain(t_start, read_len)

    # Read from MiniStream via MiniFAT
    minifat_bytes = _read_chain(
        first_minifat_sector, num_minifat_sectors * sector_size
    )
    minifat = list(struct.unpack(f"<{len(minifat_bytes) // 4}I", minifat_bytes))
    ministream = _read_chain(root_start, max(root_size, read_len))
    out = bytearray()
    mcur = t_start
    seen_m: set[int] = set()
    while (
        0 <= mcur < len(minifat) and mcur < 0xFFFFFFFC and len(out) < read_len
    ):
      if mcur in seen_m:
        break
      seen_m.add(mcur)
      moff = mcur * mini_sector_size
      take = min(mini_sector_size, read_len - len(out))
      out.extend(ministream[moff : moff + take])
      mcur = minifat[mcur]
    return bytes(out[:read_len])


def read_cwr_solver_report(cwr_path: str) -> dict[str, Any]:
  """Extracts the native COSMOSWorks solver `OUT` or `TEM` report from a `.CWR` file or sibling `.OUT`/`.TEM` file."""
  if not cwr_path:
    return {"ok": False, "path": cwr_path, "error": "cwr_file_not_found"}

  stem_path = os.path.splitext(cwr_path)[0]
  sibling_out = stem_path + ".OUT"
  sibling_tem = stem_path + ".TEM"
  cwr_exists = os.path.isfile(cwr_path)
  out_exists = os.path.isfile(sibling_out)
  tem_exists = os.path.isfile(sibling_tem)
  if not cwr_exists and not out_exists and not tem_exists:
    return {"ok": False, "path": cwr_path, "error": "cwr_file_not_found"}

  raw_bytes: bytes | None = None
  stream_name_found = ""
  report_source = "cwr_ole_stream"
  report_path = cwr_path
  if cwr_exists:
    try:
      olefile = _opt_mod("olefile")

      if olefile.isOleFile(cwr_path):
        ole = olefile.OleFileIO(cwr_path)
        try:
          for cand_stream in ("OUT", "TEM"):
            if ole.exists(cand_stream):
              raw_bytes = ole.openstream(cand_stream).read()
              stream_name_found = cand_stream
              break
        finally:
          ole.close()
    except (ImportError, Exception):  # pylint: disable=broad-exception-caught
      for cand_stream in ("OUT", "TEM"):
        raw_bytes = _read_ole2_stream_pure_python(cwr_path, cand_stream)
        if raw_bytes:
          stream_name_found = cand_stream
          break

  if not raw_bytes and out_exists:
    try:
      with open(sibling_out, "rb") as fh:
        raw_bytes = fh.read()
      report_source = "loose_out_file"
      stream_name_found = "OUT"
      report_path = sibling_out
    except OSError:
      raw_bytes = None

  if not raw_bytes and tem_exists:
    try:
      with open(sibling_tem, "rb") as fh:
        raw_bytes = fh.read()
      report_source = "loose_tem_file"
      stream_name_found = "TEM"
      report_path = sibling_tem
    except OSError:
      raw_bytes = None

  if not raw_bytes:
    return {"ok": False, "path": cwr_path, "error": "no_out_stream_in_cwr"}

  # Inside `.CWR`, `hstar.exe` prefixes the `TEM` stream with a 4-byte uint32 size header.
  if (
      stream_name_found == "TEM"
      and len(raw_bytes) > 8
      and raw_bytes[4:6] in (b"\r\n", b"**", b"\n*")
  ):
    raw_bytes = raw_bytes[4:]

  text = raw_bytes.decode("latin-1", errors="replace")
  pkg_match = re.search(r"SOLIDWORKS Simulation[^\r\n*]*", text)
  eq_match = re.search(
      r"(?:Number of Equations|No\.\s*of\s*DOF)\s*=\s*(\d+)",
      text,
      re.IGNORECASE,
  )
  nod_match = re.search(
      r"(?:Total\s+)?Number of Nodes\s*=\s*(\d+)", text, re.IGNORECASE
  )
  elm_match = re.search(
      r"(?:Total\s+)?Number of Elements\s*=\s*(\d+)", text, re.IGNORECASE
  )
  tmax_match = re.search(
      r"\bTmax\s*=\s*([+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?)", text
  )
  tmin_match = re.search(
      r"\bTmin\s*=\s*([+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?)", text
  )
  heat_in_match = re.search(
      r"Total Heating applied to the"
      r" system\s*=\s*([+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?)",
      text,
      re.IGNORECASE,
  )
  heat_conv_match = re.search(
      r"Heat convected from system to"
      r" environment\s*=\s*([+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?)",
      text,
      re.IGNORECASE,
  )
  heat_bal_match = re.search(
      r"System heat balance\s*=+\s*([+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?)",
      text,
      re.IGNORECASE,
  )
  upper_text = text.upper()
  completed = (
      ("SOLVER COMPLETED" in upper_text)
      or ("ANALYSIS COMPLETED" in upper_text)
      or ("TOTAL CPU TIME" in upper_text)
      or ("TOTAL SOLUTION TIME" in upper_text)
      or ("TOT_TIME" in upper_text)
      or ("S O L U T I O N    T I M E" in upper_text)
      or bool(
          re.search(
              r"T\s*O\s*T\s*A\s*L\s+(?:S\s*O\s*L\s*U\s*T\s*I\s*O\s*N|R\s*U\s*N|C\s*P\s*U)\s+T\s*I\s*M\s*E",
              upper_text,
          )
      )
      or ("MAXIMUM MEMORY USED" in upper_text)
  )

  out_dict: dict[str, Any] = {
      "ok": True,
      "path": report_path,
      "source": report_source,
      "stream": stream_name_found or "OUT",
      "out_bytes": len(text),
      "units_si": "Length:meter" in text,
      "package_banner": pkg_match.group(0).strip() if pkg_match else "",
      "num_nodes": int(nod_match.group(1)) if nod_match else None,
      "num_elements": int(elm_match.group(1)) if elm_match else None,
      "num_equations": int(eq_match.group(1)) if eq_match else None,
      "solver_completed_banner": completed,
      "tail_excerpt": text[-1200:],
  }
  if tmax_match and tmin_match:
    tmax_k = float(tmax_match.group(1))
    tmin_k = float(tmin_match.group(1))
    out_dict["tmax_k"] = round(tmax_k, 4)
    out_dict["tmin_k"] = round(tmin_k, 4)
    out_dict["tmax_c"] = round(tmax_k - 273.15, 3)
    out_dict["tmin_c"] = round(tmin_k - 273.15, 3)
  if heat_in_match:
    out_dict["total_heating_w"] = float(heat_in_match.group(1))
  if heat_conv_match:
    out_dict["heat_convected_w"] = float(heat_conv_match.group(1))
  if heat_bal_match:
    out_dict["heat_balance_w"] = float(heat_bal_match.group(1))
  return out_dict


# ---------------------------------------------------------------------------
# Dynamic SOLIDWORKS Installation, Add-In DLL, and FlexNet License Discovery
# ---------------------------------------------------------------------------


def parse_sw_revision(revision_str: str) -> dict[str, Any]:
  """Computes release year and Dassault version-specific add-in ProgIDs from `RevisionNumber()`."""
  raw = str(revision_str or "").strip()
  m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", raw)
  if not m:
    return {
        "revision": raw,
        "major_version": None,
        "service_pack": None,
        "sw_year": None,
        "simulation_version_progid": "SldWorks.Simulation",
        "design_checker_version_progid": "SWDesignChecker.SWDesignCheck",
    }
  major = int(m.group(1))
  sp = int(m.group(2) or 0)
  year = 1992 + major
  sim_ver = max(1, major - 15)
  return {
      "revision": raw,
      "major_version": major,
      "service_pack": sp,
      "sw_year": year,
      "simulation_version_progid": f"SldWorks.Simulation.{sim_ver}",
      "design_checker_version_progid": f"SWDesignChecker.SWDesignCheck.{year}",
  }


def discover_addin_dll(
    progid: str, sw_dir: str | None = None, rel_fallbacks: tuple[str, ...] = ()
) -> str | None:
  """Finds a COM add-in's DLL path via `HKCR\\<progid>\\CLSID` -> `InprocServer32`, `HKLM\\SOFTWARE\\SolidWorks\\AddIns`, or `sw_dir`."""
  if platform.system().lower() == "windows":
    try:
      winreg = _opt_mod("winreg")
      clsid = ""
      if progid.startswith("{") and progid.endswith("}"):
        clsid = progid
      else:
        try:
          with winreg.OpenKey(
              winreg.HKEY_CLASSES_ROOT, rf"{progid}\CLSID"
          ) as k:
            clsid = str(winreg.QueryValueEx(k, "")[0]).strip()
        except OSError:
          clsid = ""
      if clsid:
        for view in ("CLSID", r"WOW6432Node\CLSID"):
          for sub in ("InprocServer32", "LocalServer32"):
            try:
              with winreg.OpenKey(
                  winreg.HKEY_CLASSES_ROOT, rf"{view}\{clsid}\{sub}"
              ) as sk:
                raw_path = (
                    str(winreg.QueryValueEx(sk, "")[0]).strip().strip('"')
                )
                # Strip command-line switches for LocalServer32
                exe_match = re.match(
                    r'^([A-Za-z]:\\[^"\r\n]+?\.(?:dll|exe))',
                    raw_path,
                    re.IGNORECASE,
                )
                cand = exe_match.group(1) if exe_match else raw_path
                if cand and os.path.isfile(cand):
                  return cand
            except OSError:
              continue
    except OSError:
      pass

  if sw_dir:
    for rel in rel_fallbacks:
      cand = os.path.join(sw_dir, rel)
      if os.path.isfile(cand):
        return cand
  return None


def discover_sw_registered_addin(
    title_substring: str,
    progids: Sequence[str] = (),
    sw_dir: str | None = None,
    dll_rel_fallbacks: tuple[str, ...] = (),
) -> dict[str, str]:
  """Resolves a SOLIDWORKS add-in's registered `{CLSID}`, `Title`, and `.dll` path from `HKLM\\SOFTWARE\\SolidWorks\\AddIns` or `HKCR`."""
  found_clsid = ""
  found_title = ""
  found_dll = ""
  if platform.system().lower() == "windows":
    try:
      winreg = _opt_mod("winreg")
      needle = title_substring.strip().lower()
      addins_key_paths: list[str] = [
          r"SOFTWARE\SolidWorks\AddIns",
          r"SOFTWARE\SolidWorks\AddInsStartup",
      ]
      try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\SolidWorks"
        ) as sw_root:
          sw_subkeys: list[str] = []
          s_idx = 0
          while True:
            try:
              sname = winreg.EnumKey(sw_root, s_idx)
              s_idx += 1
              if sname.lower().startswith("solidworks "):
                sw_subkeys.append(sname)
            except OSError:
              break
          for sname in sorted(sw_subkeys, reverse=True):
            addins_key_paths.append(rf"SOFTWARE\SolidWorks\{sname}\AddIns")
      except OSError:
        pass
      for addins_key_path in addins_key_paths:
        try:
          with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, addins_key_path) as ak:
            idx = 0
            while True:
              try:
                sub_clsid = winreg.EnumKey(ak, idx)
                idx += 1
              except OSError:
                break
              if not (sub_clsid.startswith("{") and sub_clsid.endswith("}")):
                continue
              title_parts: list[str] = []
              try:
                with winreg.OpenKey(ak, sub_clsid) as sk:
                  for vname in ("Title", "", "Description"):
                    try:
                      raw_v = winreg.QueryValueEx(sk, vname)[0]
                      if isinstance(raw_v, int):
                        continue
                      val_str = str(raw_v or "").strip()
                      if (
                          val_str
                          and not val_str.isdigit()
                          and not val_str.lower().endswith(".dll")
                      ):
                        title_parts.append(val_str)
                    except OSError:
                      continue
              except OSError:
                pass
              title_val = title_parts[0] if title_parts else ""
              joined_titles = " ".join(title_parts).lower()
              if needle and needle in joined_titles:
                dll_cand = discover_addin_dll(sub_clsid)
                if dll_cand and dll_cand.lower().endswith(".dll"):
                  found_clsid = sub_clsid
                  found_title = title_val
                  found_dll = dll_cand
                  break
        except OSError:
          continue
        if found_dll:
          break
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  if not found_dll:
    for pid in progids:
      if not pid:
        continue
      cand = discover_addin_dll(pid, sw_dir, ())
      if cand and cand.lower().endswith(".dll"):
        found_dll = cand
        if pid.startswith("{") and pid.endswith("}"):
          found_clsid = pid
        break

  if not found_dll and sw_dir:
    for rel in dll_rel_fallbacks:
      cand = os.path.join(sw_dir, rel)
      if os.path.isfile(cand) and cand.lower().endswith(".dll"):
        found_dll = cand
        break

  return {
      "clsid": found_clsid,
      "title": found_title,
      "dll_path": found_dll,
  }


def probe_or_load_sw_addin(
    sw_app: Any,
    progids: Sequence[str] = (),
    dll_path: str = "",
    auto_load: bool = True,
) -> dict[str, Any]:
  """Probes `ISldWorks.GetAddInObject` and optionally calls `ISldWorks.LoadAddIn`, returning verbatim API return codes."""
  res: dict[str, Any] = {
      "addin_object": None,
      "addin_loaded": False,
      "matched_progid": "",
      "dll_path": str(dll_path or ""),
      "load_addin_attempted": False,
      "load_addin_rc": None,
      "load_addin_enum": "",
  }
  if sw_app is None:
    return res

  last_com_exc: BaseException | None = None
  clean_pids = [str(p).strip() for p in progids if str(p or "").strip()]
  for pid in clean_pids:
    try:
      obj = sw_app.GetAddInObject(pid)
      if obj is not None:
        res["addin_object"] = obj
        res["addin_loaded"] = True
        res["matched_progid"] = pid
        return res
    except Exception as exc:  # pylint: disable=broad-exception-caught
      last_com_exc = exc

  if (
      auto_load
      and dll_path
      and dll_path.lower().endswith(".dll")
      and os.path.isfile(dll_path)
  ):
    res["load_addin_attempted"] = True
    prev_cip = False
    try:
      prev_cip = bool(getattr(sw_app, "CommandInProgress", False))
      if prev_cip:
        sw_app.CommandInProgress = False
      raw_rc = sw_app.LoadAddIn(dll_path)
      if isinstance(raw_rc, tuple) and raw_rc:
        raw_rc = raw_rc[0]
      rc = int(raw_rc) if raw_rc is not None else -1
      res["load_addin_rc"] = rc
      res["load_addin_enum"] = SW_LOAD_ADDIN_ERROR_ENUM.get(rc, "")
      if rc in (0, 5):
        res["addin_loaded"] = True
      for pid in clean_pids:
        try:
          obj = sw_app.GetAddInObject(pid)
          if obj is not None:
            res["addin_object"] = obj
            res["addin_loaded"] = True
            res["matched_progid"] = pid
            break
        except Exception as exc:  # pylint: disable=broad-exception-caught
          last_com_exc = exc
    except Exception as exc:  # pylint: disable=broad-exception-caught
      last_com_exc = exc
      res["native_com_error"] = extract_native_com_error(exc)
    finally:
      if prev_cip:
        try:
          sw_app.CommandInProgress = True
        except Exception:  # pylint: disable=broad-exception-caught
          pass

  if (
      not res["addin_loaded"]
      and last_com_exc is not None
      and "native_com_error" not in res
  ):
    com_info = extract_native_com_error(last_com_exc)
    if com_info:
      res["native_com_error"] = com_info
  return res


def discover_sw_installation(sw_app: Any = None) -> dict[str, Any]:
  """Discovers SOLIDWORKS executable, install dir, version, `.sldmat` DBs, and templates dynamically."""
  exe_path: str | None = None
  revision_str = ""

  if sw_app is not None:
    try:
      rev = sw_app.RevisionNumber
      revision_str = str(rev() if callable(rev) else rev)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    try:
      ep = sw_app.GetExecutablePath
      exe_path = str(ep() if callable(ep) else ep)
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  if not exe_path and platform.system().lower() == "windows":
    exe_path = discover_addin_dll("SldWorks.Application")
    if not exe_path:
      cands = sorted(
          glob.glob(r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS\SLDWORKS.exe"),
          reverse=True,
      )
      if cands:
        exe_path = cands[0]

  if exe_path and not exe_path.lower().endswith(".exe"):
    sw_dir = exe_path.rstrip("\\/")
    cand_exe = os.path.join(sw_dir, "SLDWORKS.exe")
    if os.path.isfile(cand_exe):
      exe_path = cand_exe
  else:
    sw_dir = os.path.dirname(exe_path) if exe_path else ""
  rev_info = parse_sw_revision(revision_str)

  # Material databases (.sldmat)
  material_dbs: list[str] = []
  if sw_app is not None:
    try:
      # swFileLocationsMaterialDatabases = 12
      pref_dirs = str(sw_app.GetUserPreferenceStringValue(12) or "")
      for folder in pref_dirs.split(";"):
        folder = folder.strip()
        if folder and os.path.isdir(folder):
          for fn in sorted(os.listdir(folder)):
            if fn.lower().endswith(".sldmat"):
              fp = os.path.join(folder, fn)
              if fp not in material_dbs:
                material_dbs.append(fp)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  if sw_dir:
    for pat in (
        os.path.join(sw_dir, "lang", "english", "sldmaterials", "*.sldmat"),
        os.path.join(sw_dir, "lang", "*", "sldmaterials", "*.sldmat"),
    ):
      for fp in sorted(glob.glob(pat)):
        if fp not in material_dbs:
          material_dbs.append(fp)

  default_material_db = ""
  for fp in material_dbs:
    if os.path.basename(fp).lower() == "solidworks materials.sldmat":
      default_material_db = fp
      break
  if not default_material_db and material_dbs:
    default_material_db = material_dbs[0]

  # Default Part / Assembly / Drawing templates
  templates: dict[str, str] = {"part": "", "assembly": "", "drawing": ""}
  pref_map = [
      ("part", 8, "*.prtdot"),
      ("assembly", 9, "*.asmdot"),
      ("drawing", 10, "*.drwdot"),
  ]
  for key, pref_id, ext_glob in pref_map:
    if sw_app is not None:
      try:
        val = str(sw_app.GetUserPreferenceStringValue(pref_id) or "").strip()
        if val and os.path.isfile(val):
          templates[key] = val
          continue
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if platform.system().lower() == "windows":
      cands = sorted(
          glob.glob(
              rf"C:\ProgramData\SOLIDWORKS\SOLIDWORKS*\templates\{ext_glob}"
          )
          + glob.glob(
              rf"C:\ProgramData\SOLIDWORKS\SOLIDWORKS*\lang\english\Tutorial\{ext_glob}"
          ),
          reverse=True,
      )
      if cands:
        templates[key] = cands[0]

  return {
      **rev_info,
      "executable_path": exe_path or "",
      "sw_dir": sw_dir,
      "default_material_db": default_material_db,
      "material_databases": material_dbs,
      "templates": templates,
  }


def parse_lmstat_output(
    raw_text: str, local_hostname: str = ""
) -> dict[str, Any]:
  """Parses `lmutil lmstat -a` output into per-feature seat counts and host checkouts."""
  features: dict[str, dict[str, Any]] = {}
  current_feat: str | None = None
  host_lower = (
      (local_hostname or socket.gethostname() or "").split(".")[0].lower()
  )

  header_re = re.compile(
      r"Users of ([A-Za-z0-9_.-]+):\s*\(Total of (\d+) licenses?"
      r" issued;\s*Total of (\d+) licenses? in use\)",
      re.IGNORECASE,
  )
  for line in (raw_text or "").splitlines():
    m = header_re.search(line)
    if m:
      fname = m.group(1).strip().lower()
      total = int(m.group(2))
      in_use = int(m.group(3))
      meta = FLEXNET_FEATURE_DESCRIPTIONS.get(fname, {})
      features[fname] = {
          "feature": fname,
          "label": meta.get("label", fname),
          "total_seats": total,
          "in_use_seats": in_use,
          "available_seats": max(0, total - in_use),
          "checked_out_by_this_host": False,
          "this_host_checkouts": [],
      }
      current_feat = fname
      continue

    if current_feat and host_lower and ", start " in line.lower():
      tokens = line.strip().split()
      # Typical FlexNet line: `<user> <host> <display> (v33.0) (<server>/<port> <handle>), start ...`
      if len(tokens) >= 2 and tokens[1].split(".")[0].lower() == host_lower:
        features[current_feat]["checked_out_by_this_host"] = True
        features[current_feat]["this_host_checkouts"].append(line.strip())

  checked_out_features = sorted(
      k for k, v in features.items() if v.get("checked_out_by_this_host")
  )
  return {
      "features": features,
      "checked_out_by_this_host": checked_out_features,
  }


def discover_flexnet_licenses(
    sw_dir: str = "",
    timeout_s: float = 12.0,
    *,
    tcp_probe_fn: Any = None,
    allow_preflight_in_tests: bool = False,
) -> dict[str, Any]:
  """Discovers `SW_D_LICENSE_FILE` and queries `lmutil.exe lmstat -a` dynamically."""
  if platform.system().lower() != "windows":
    return {
        "probed": False,
        "reason": "non_windows_host",
        "features": {},
        "checked_out_by_this_host": [],
    }

  # Prefer vendor-specific SW_D_LICENSE_FILE (env, then registry) before
  # falling back to generic LM_LICENSE_FILE (env, then registry) so a generic
  # LM_LICENSE_FILE set for NX/Creo on a multi-CAD workstation never masks
  # SolidWorks' own SolidNetWork registry configuration.
  license_servers = os.environ.get("SW_D_LICENSE_FILE", "").strip()
  if not license_servers:
    try:
      winreg = _opt_mod("winreg")
      sw_reg_locations = [
          (
              winreg.HKEY_LOCAL_MACHINE,
              r"SOFTWARE\FLEXlm License Manager",
              "SW_D_LICENSE_FILE",
          ),
          (
              winreg.HKEY_CURRENT_USER,
              r"Software\FLEXlm License Manager",
              "SW_D_LICENSE_FILE",
          ),
      ]
      for hive, subkey, valname in sw_reg_locations:
        try:
          with winreg.OpenKey(hive, subkey) as k:
            val = str(winreg.QueryValueEx(k, valname)[0]).strip()
            if "@" in val:
              license_servers = val
              break
        except OSError:
          continue
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  if not license_servers:
    license_servers = os.environ.get("LM_LICENSE_FILE", "").strip()

  if not license_servers:
    try:
      winreg = _opt_mod("winreg")
      generic_reg_locations = [
          (
              winreg.HKEY_LOCAL_MACHINE,
              r"SOFTWARE\FLEXlm License Manager",
              "LM_LICENSE_FILE",
          ),
          (
              winreg.HKEY_CURRENT_USER,
              r"Software\FLEXlm License Manager",
              "LM_LICENSE_FILE",
          ),
          (
              winreg.HKEY_LOCAL_MACHINE,
              r"SOFTWARE\SolidWorks\Licenses\Serial Numbers",
              "SolidWorks",
          ),
      ]
      for hive, subkey, valname in generic_reg_locations:
        try:
          with winreg.OpenKey(hive, subkey) as k:
            val = str(winreg.QueryValueEx(k, valname)[0]).strip()
            if "@" in val:
              license_servers = val
              break
        except OSError:
          continue
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  lmutil_cands: list[str] = []
  if sw_dir:
    lmutil_cands.extend([
        os.path.join(sw_dir, "setup", "i386", "lmutil.exe"),
        os.path.join(
            os.path.dirname(sw_dir), "SOLIDWORKS", "setup", "i386", "lmutil.exe"
        ),
    ])
  lmutil_cands.extend(
      sorted(
          glob.glob(
              r"C:\Program Files (x86)\Common Files\SOLIDWORKS"
              r" Shared\*\lmutil.exe"
          )
          + glob.glob(
              r"C:\Program Files\Common Files\SOLIDWORKS Shared\*\lmutil.exe"
          )
          + glob.glob(
              r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS\setup\i386\lmutil.exe"
          ),
          reverse=True,
      )
  )
  which_lm = shutil.which("lmutil")
  if which_lm:
    lmutil_cands.append(which_lm)
  lmutil_exe = next((p for p in lmutil_cands if p and os.path.isfile(p)), "")

  if not license_servers or not lmutil_exe:
    return {
        "probed": False,
        "license_servers": license_servers,
        "lmutil_exe": lmutil_exe,
        "reason": "missing_license_server_or_lmutil",
        "features": {},
        "checked_out_by_this_host": [],
    }

  # Reuse fresh FlexNet query within 60s when using real subprocess.run (avoids repeated dead-triad timeouts).
  is_real_subproc = getattr(subprocess.run, "__module__", "") == "subprocess"
  cache_key = (license_servers, lmutil_exe)
  now_mono = time.monotonic()
  if is_real_subproc:
    cached_hit = _FLEXNET_RESULT_CACHE.get(cache_key)
    if cached_hit is not None and (now_mono - cached_hit[0]) < 60.0:
      return dict(cached_hit[1])

  # Query reachable server in semicolon/comma-separated FlexNet triad list
  srv_list = [
      s.strip() for s in re.split(r"[;,]", license_servers) if s.strip()
  ]

  # Run bounded <1.5s parallel TCP pre-check BEFORE sequential lmstat (12s x N)
  # so dead/VPN-disconnected FlexNet triads fail fast without waiting up to 36s.
  if license_preflight is not None and srv_list:
    parsed_by_srv: list[tuple[str, tuple[tuple[str, int], ...], bool]] = []
    all_eps: list[tuple[str, int]] = []
    any_nodelocked = False
    for cand_srv in srv_list:
      parsed_cand = license_preflight.parse_license_spec(
          cand_srv, default_port=25734, is_windows=True
      )
      parsed_by_srv.append((
          cand_srv,
          parsed_cand.endpoints,
          parsed_cand.has_nodelocked_or_local_file,
      ))
      all_eps.extend(parsed_cand.endpoints)
      if parsed_cand.has_nodelocked_or_local_file:
        any_nodelocked = True
    if all_eps and not any_nodelocked:
      pf_timeout = max(0.05, min(1.5, float(timeout_s)))
      custom_probe = callable(tcp_probe_fn)
      pf_res = license_preflight.check_license_endpoints_reachable(
          all_eps,
          suite="solidworks",
          timeout_s=pf_timeout,
          positive_ttl_s=0.0 if custom_probe else 45.0,
          negative_ttl_s=0.0 if custom_probe else 3.0,
          force_refresh=custom_probe,
          allow_in_tests=bool(
              allow_preflight_in_tests or tcp_probe_fn is not None
          ),
          probe_fn=tcp_probe_fn,
      )
      if not pf_res.get("ok", True):
        return {
            "probed": False,
            "license_servers": license_servers,
            "lmutil_exe": lmutil_exe,
            "reason": "license_unreachable",
            "error_code": license_preflight.ERROR_CODE_LICENSE_UNREACHABLE,
            "checked_endpoints": list(pf_res.get("checked_endpoints", [])),
            "license_endpoints_checked": list(
                pf_res.get("checked_endpoints", [])
            ),
            "elapsed_ms": pf_res.get("elapsed_ms", 0.0),
            "remediation": str(pf_res.get("remediation") or ""),
            "probe_results": dict(pf_res.get("probe_results") or {}),
            "features": {},
            "checked_out_by_this_host": [],
        }
      probe_results = pf_res.get("probe_results")
      if isinstance(probe_results, dict) and probe_results:
        reachable_srvs: list[str] = []
        unknown_srvs: list[str] = []
        for cand_srv, cand_eps, _ in parsed_by_srv:
          if not cand_eps:
            unknown_srvs.append(cand_srv)
            continue
          ep_keys = [
              f"[{h}]:{p}" if ":" in h else f"{h}:{p}" for h, p in cand_eps
          ]
          if any(bool(probe_results.get(k)) for k in ep_keys):
            reachable_srvs.append(cand_srv)
          elif any(k not in probe_results for k in ep_keys):
            unknown_srvs.append(cand_srv)
          # Confirmed TCP-unreachable servers (all endpoints False) are skipped.
        filtered = reachable_srvs + unknown_srvs
        if filtered:
          srv_list = filtered

  last_err = ""
  per_srv_timeout = max(3.0, min(float(timeout_s), 12.0))
  for cand_srv in srv_list:
    try:
      proc = subprocess.run(
          [lmutil_exe, "lmstat", "-a", "-c", cand_srv],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=per_srv_timeout,
          check=False,
      )
      parsed = parse_lmstat_output(proc.stdout or "")
      if parsed.get("features"):
        res_ok = {
            "probed": True,
            "license_servers": license_servers,
            "queried_server": cand_srv,
            "lmutil_exe": lmutil_exe,
            "returncode": proc.returncode,
            **parsed,
        }
        if is_real_subproc:
          _FLEXNET_RESULT_CACHE[cache_key] = (time.monotonic(), dict(res_ok))
        return res_ok
      last_err = f"empty_features_rc_{proc.returncode}"
    except Exception as exc:  # pylint: disable=broad-exception-caught
      last_err = str(exc)
      continue
  return {
      "probed": False,
      "license_servers": license_servers,
      "lmutil_exe": lmutil_exe,
      "reason": f"lmstat_failed:{last_err}",
      "features": {},
      "checked_out_by_this_host": [],
  }


def classify_capability_status(
    client_installed: bool,
    flexnet_features: dict[str, dict[str, Any]],
    required_any_features: tuple[str, ...],
    included_in_core_cad: bool = False,
) -> dict[str, Any]:
  """Classifies a capability dynamically against client MSI presence and FlexNet seats."""
  if included_in_core_cad:
    core_feat = flexnet_features.get("solidworks")
    if not client_installed:
      return {
          "status": "not_installed",
          "available": False,
          "matched_license_features": [],
      }
    if (
        core_feat
        and core_feat.get("available_seats", 1) == 0
        and not core_feat.get("checked_out_by_this_host")
    ):
      return {
          "status": "licensed_but_seats_exhausted",
          "available": False,
          "matched_license_features": ["solidworks"],
      }
    return {
        "status": "installed_and_licensed",
        "available": True,
        "matched_license_features": ["solidworks"],
    }

  if not flexnet_features:
    # Standalone license or FlexNet not probed: rely on client MSI installation.
    return {
        "status": (
            "installed_and_licensed" if client_installed else "not_installed"
        ),
        "available": bool(client_installed),
        "matched_license_features": [],
    }

  matched = [
      f
      for f in required_any_features
      if f in flexnet_features and flexnet_features[f].get("total_seats", 0) > 0
  ]
  has_seat_now = any(
      flexnet_features[f].get("checked_out_by_this_host")
      or flexnet_features[f].get("available_seats", 0) > 0
      for f in matched
  )

  if client_installed and matched and has_seat_now:
    return {
        "status": "installed_and_licensed",
        "available": True,
        "matched_license_features": matched,
    }
  if client_installed and matched and not has_seat_now:
    return {
        "status": "licensed_but_seats_exhausted",
        "available": False,
        "matched_license_features": matched,
    }
  if not client_installed and matched:
    return {
        "status": "licensed_but_client_msi_not_installed",
        "available": False,
        "matched_license_features": matched,
    }
  if client_installed and not matched:
    return {
        "status": "installed_but_unlicensed",
        "available": False,
        "matched_license_features": [],
    }
  return {
      "status": "not_installed",
      "available": False,
      "matched_license_features": [],
  }


def discover_simulation_solver_binaries(sim_dll: str | None) -> dict[str, bool]:
  """Checks which `CWANALYSISPROC.exe` child solver binaries exist in `Simulation\\` on disk.

  On some corporate SOLIDWORKS deployments (e.g. base SOLIDWORKS Premium images
  without the standalone Simulation Professional/Premium solver MSI feature),
  `cosworks.dll`, `star.exe`, and `nstardll.dll` are installed while `hstar.exe`
  (Thermal), `dstar.exe` (Dynamic/Drop Test), `fat.exe` (Fatigue), and
  `Topology\\code\\bin\\SMATsoToscaPython.exe` (Topology) are absent on disk
  even
  when a floating `cae_cwadvpro` license is checked out.
  """
  if not sim_dll:
    return {}
  sim_dir = os.path.dirname(sim_dll)
  if not sim_dir or not os.path.isdir(sim_dir):
    return {}

  top_lower = {fn.lower() for fn in os.listdir(sim_dir)}
  tracked = (
      "cwanalysisproc.exe",
      "star.exe",
      "nstardll.dll",
      "hstar.exe",
      "dstar.exe",
      "fat.exe",
      r"Topology\code\bin\SMATsoToscaPython.exe",
  )
  out: dict[str, bool] = {}
  for rel in tracked:
    norm_parts = [p for p in re.split(r"[\\/]+", rel) if p]
    if len(norm_parts) == 1:
      out[rel] = norm_parts[0].lower() in top_lower
    else:
      cur = sim_dir
      found = True
      for part in norm_parts:
        if not os.path.isdir(cur):
          found = False
          break
        match = next(
            (e for e in os.listdir(cur) if e.lower() == part.lower()), None
        )
        if match is None:
          found = False
          break
        cur = os.path.join(cur, match)
      out[rel] = bool(found and os.path.isfile(cur))
  return out


MSI_INSTALLSTATE_NAMES: dict[int, str] = {
    -6: "BADCONFIG",
    -2: "INVALIDARG",
    -1: "UNKNOWN",
    1: "ADVERTISED",
    2: "ABSENT",
    3: "LOCAL",
    4: "SOURCE",
}


def discover_local_sw_installer_media(
    release_year: int = 0,
    extra_roots: Sequence[str] = (),
) -> dict[str, Any]:
  """Scans standard local download folders on Windows for SOLIDWORKS MSI media."""
  if platform.system().lower() != "windows" and not extra_roots:
    return {
        "found": False,
        "solidworks_msi_path": "",
        "transform_mst_path": "",
        "flow_simulation_msi_path": "",
        "flow_transform_mst_path": "",
        "candidate_roots": [],
    }

  user_home = os.path.expanduser("~")
  search_patterns = [
      os.path.join(user_home, "Downloads", "SOLIDWORKS*"),
      r"C:\Users\*\Downloads\SOLIDWORKS*",
      r"C:\SOLIDWORKS Downloads\SOLIDWORKS*",
      r"D:\SOLIDWORKS Downloads\SOLIDWORKS*",
  ]
  roots: list[str] = []
  for er in extra_roots:
    if er and os.path.isdir(er) and er not in roots:
      roots.append(er)
  if platform.system().lower() == "windows":
    for pat in search_patterns:
      for hit in sorted(glob.glob(pat), reverse=True):
        if os.path.isdir(hit) and hit not in roots:
          roots.append(hit)
          nested = os.path.join(hit, os.path.basename(hit))
          if os.path.isdir(nested) and nested not in roots:
            roots.insert(0, nested)

  if release_year > 0:
    yr_str = str(release_year)
    roots.sort(key=lambda p: (yr_str not in os.path.basename(p), p))

  sw_msi = ""
  mst_path = ""
  flow_msi = ""
  flow_mst = ""
  for root in roots:
    cand_msi = os.path.join(root, "swwi", "data", "solidworks.msi")
    if os.path.isfile(cand_msi):
      sw_msi = cand_msi
      cand_mst = os.path.join(root, "swwi", "data", "1033.mst")
      if os.path.isfile(cand_mst):
        mst_path = cand_mst
      cand_flow = os.path.join(
          root, "Flow Simulation", "SOLIDWORKS Flow Simulation.msi"
      )
      if os.path.isfile(cand_flow):
        flow_msi = cand_flow
      cand_flow_mst = os.path.join(root, "Flow Simulation", "1033.mst")
      if os.path.isfile(cand_flow_mst):
        flow_mst = cand_flow_mst
      break

  return {
      "found": bool(sw_msi or flow_msi),
      "solidworks_msi_path": sw_msi,
      "transform_mst_path": mst_path,
      "flow_simulation_msi_path": flow_msi,
      "flow_transform_mst_path": flow_mst,
      "candidate_roots": roots[:6],
  }


def discover_windows_noel_policy_status() -> dict[str, Any]:
  """Reads gWindows endpoint_policy binary-allowlist mode (`HKLM\\SOFTWARE\\EndpointPolicy`) read-only when present."""
  if platform.system().lower() != "windows":
    return {
        "probed": False,
        "present": False,
        "actual_client_mode": "",
        "intended_client_mode": "",
    }
  try:
    winreg = _opt_mod("winreg")
    flag = getattr(winreg, "KEY_WOW64_64KEY", 0)
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\EndpointPolicy", 0, winreg.KEY_READ | flag
    ) as nk:
      actual = ""
      intended = ""
      upvote = ""
      for vname in (
          "actual_client_mode",
          "intended_client_mode",
          "UpvoteServerAddress",
      ):
        try:
          val = str(winreg.QueryValueEx(nk, vname)[0] or "").strip()
        except OSError:
          val = ""
        if vname == "actual_client_mode":
          actual = val
        elif vname == "intended_client_mode":
          intended = val
        else:
          upvote = val
      return {
          "probed": True,
          "present": True,
          "actual_client_mode": actual,
          "intended_client_mode": intended,
          "upvote_server": upvote,
      }
  except Exception:  # pylint: disable=broad-exception-caught
    return {
        "probed": True,
        "present": False,
        "actual_client_mode": "",
        "intended_client_mode": "",
    }


def discover_msi_and_installer_remediation(
    sw_dir: str = "",
    release_year: int = 0,
    missing_solver_binaries: Sequence[str] = (),
    flow_simulation_installed: bool = True,
) -> dict[str, Any]:
  """Audits Windows Installer (`msi.dll`) SOLIDWORKS feature states and remediation commands.

  Distinguishes default PkgMgr `INSTALLLEVEL=100` client installs (where
  `i386_CosmosXpressFiles` installs `cosworks.dll`, `star.exe`, and
  `nstardll.dll`, while `Simulation`, `SimulationSolvers`, and
  `SimulationTopology` remain `ABSENT`) and missing companion `SOLIDWORKS Flow
  Simulation` MSI installs from complete full-solver installs, and builds exact
  `msiexec.exe` upgrade commands when local installer media exists.
  """
  del sw_dir  # Reserved for future side-by-side multi-year disambiguation.
  missing_list = [str(b) for b in missing_solver_binaries if b]
  if platform.system().lower() != "windows":
    return {
        "probed": False,
        "reason": "non_windows_host",
        "is_admin": False,
        "noel_policy": discover_windows_noel_policy_status(),
        "products": [],
        "local_installer_media": discover_local_sw_installer_media(
            release_year
        ),
        "remediation": {},
    }

  is_admin = False
  windll = getattr(ctypes, "windll", None)
  try:
    if windll is not None:
      is_admin = bool(windll.shell32.IsUserAnAdmin())
  except Exception:  # pylint: disable=broad-exception-caught
    is_admin = False

  noel_policy = discover_windows_noel_policy_status()
  products: list[dict[str, Any]] = []
  tracked_features = (
      "SolidWorks",
      "i386_CosmosXpressFiles",
      "Simulation",
      "SimulationSolvers",
      "SimulationTopology",
      "Motion",
      "TolAnalyst",
      "COSMOSFloWorks",
      "CFWProgramFiles",
      "CFWAPI",
  )
  flow_msi_product_registered = False
  try:
    if windll is None:
      raise RuntimeError("ctypes.windll unavailable")
    msi = windll.msi
    prod_buf = ctypes.create_unicode_buffer(64)
    idx = 0
    while msi.MsiEnumProductsW(idx, prod_buf) == 0:
      idx += 1
      prod_code = prod_buf.value
      name_len = ctypes.c_uint(512)
      name_buf = ctypes.create_unicode_buffer(512)
      if (
          msi.MsiGetProductInfoW(
              prod_code, "ProductName", name_buf, ctypes.byref(name_len)
          )
          != 0
      ):
        continue
      prod_name = name_buf.value
      if "solidworks" not in prod_name.lower():
        continue
      if "flow simulation" in prod_name.lower():
        flow_msi_product_registered = True
      feat_states: dict[str, str] = {}
      feat_buf = ctypes.create_unicode_buffer(256)
      parent_buf = ctypes.create_unicode_buffer(256)
      f_idx = 0
      seen_features: set[str] = set()
      while msi.MsiEnumFeaturesW(prod_code, f_idx, feat_buf, parent_buf) == 0:
        f_idx += 1
        fname = feat_buf.value
        seen_features.add(fname)
        if (
            fname in tracked_features
            or "sim" in fname.lower()
            or "cfw" in fname.lower()
        ):
          st_code = int(msi.MsiQueryFeatureStateW(prod_code, fname))
          feat_states[fname] = MSI_INSTALLSTATE_NAMES.get(
              st_code, f"STATE_{st_code}"
          )
      for req_f in tracked_features:
        if req_f in seen_features and req_f not in feat_states:
          st_code = int(msi.MsiQueryFeatureStateW(prod_code, req_f))
          feat_states[req_f] = MSI_INSTALLSTATE_NAMES.get(
              st_code, f"STATE_{st_code}"
          )
      products.append({
          "product_code": prod_code,
          "product_name": prod_name,
          "feature_states": feat_states,
      })
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return {
        "probed": False,
        "reason": f"msi_query_failed:{exc}",
        "is_admin": is_admin,
        "noel_policy": noel_policy,
        "products": products,
        "local_installer_media": discover_local_sw_installer_media(
            release_year
        ),
        "remediation": {},
    }

  media = discover_local_sw_installer_media(release_year)
  absent_sim_features: list[str] = []
  core_sw_prod: dict[str, Any] = {}
  for prod in products:
    fstates = prod.get("feature_states") or {}
    if "Simulation" in fstates or "SimulationSolvers" in fstates:
      core_sw_prod = prod
      for fk in ("Simulation", "SimulationSolvers", "SimulationTopology"):
        if fstates.get(fk) == "ABSENT":
          absent_sim_features.append(fk)
      break

  flow_missing = (not flow_simulation_installed) and (
      not flow_msi_product_registered
  )

  sw_addlocal = (
      "AddIns,Simulation,SimulationData,SimulationSupportedLanguages,"
      "SimulationEnglish,SimulationExampleFiles,SimulationLicense,"
      "SimulationProgramFiles,SimulationSolvers,SimulationTopology,"
      "SimulationTopologyCode,SimulationTopologyReffiles,"
      "SimulationTopologySmatsoresources,SimulationTopologyTools,"
      "SimulationUtilities,Motion,MotionProgramFiles,"
      "MotionSupportedLanguages,MotionEnglish,TolAnalyst,TAProgramFiles,"
      "SolidWorksCosting,CTSData,CTSSupportedLanguages,CTSEnglish,"
      "CTSProgramFiles,FeatureWorks,FWProgramFiles,FWSupportedLanguages,"
      "FWEnglish,i386_FWEnglish,i386_FWProgramFiles,SolidWorksUtilities,"
      "UTProgramFiles,UTSupportedLanguages,UTEnglish,i386_UTEnglish,"
      "i386_UTProgramFiles"
  )
  flow_addlocal = (
      "COSMOSFloWorks,CFWProgramFiles,CFWAPI,CFWiNTFiles,CFWiNTSelfRegFiles,"
      "CFWValidationFiles,CFWSupportedLanguages,CFWEnglish,"
      "CFWEngLanguageFiles,EngSWlicense,TemplateFiles,CFWWindowsSystemFiles,"
      "SWLicense,SNL,SupportFiles"
  )
  msiexec_cmds: list[str] = []
  if media.get("found"):
    sw_msi = media.get("solidworks_msi_path") or ""
    if sw_msi and (missing_list or absent_sim_features):
      mst_arg = (
          f'TRANSFORMS="{media["transform_mst_path"]}" '
          if media.get("transform_mst_path")
          else ""
      )
      msiexec_cmds.append(
          f'msiexec.exe /i "{sw_msi}" {mst_arg}SLDIM=1 IMTOKEN=1 OFFICEOPTION=3'
          " MSIFASTINSTALL=7 REBOOT=ReallySuppress INSTALLLEVEL=32767"
          f" ADDLOCAL={sw_addlocal} /qn /norestart"
      )
    if media.get("flow_simulation_msi_path") and (
        missing_list or absent_sim_features or flow_missing
    ):
      flow_msi = media["flow_simulation_msi_path"]
      flow_mst_arg = (
          f'TRANSFORMS="{media["flow_transform_mst_path"]}" '
          if media.get("flow_transform_mst_path")
          else ""
      )
      msiexec_cmds.append(
          f'msiexec.exe /i "{flow_msi}" {flow_mst_arg}SLDIM=1 IMTOKEN=1 '
          f"ADDLOCAL={flow_addlocal} CWUPGRADEINSTALL=1 /qn /norestart"
      )

  remediation: dict[str, Any] = {}
  if missing_list or absent_sim_features or flow_missing:
    diag_parts: list[str] = []
    if absent_sim_features:
      diag_parts.append(
          f"SOLIDWORKS MSI ({core_sw_prod.get('product_code', '')}) was "
          "installed at default PkgMgr base INSTALLLEVEL=100: "
          "i386_CosmosXpressFiles (star.exe, nstardll.dll) is LOCAL, while "
          f"MSI features {absent_sim_features} are ABSENT (omitting "
          f"{missing_list or ['hstar.exe', 'dstar.exe', 'fat.exe']})."
      )
    elif missing_list:
      diag_parts.append(
          f"Simulation solver binaries {missing_list} are missing on disk in "
          "this SOLIDWORKS client installation."
      )
    if flow_missing:
      diag_parts.append(
          "Companion SOLIDWORKS Flow Simulation MSI (SOLIDWORKS Flow"
          " Simulation.msi) is not installed on this Windows host."
      )
    noel_mode = str(noel_policy.get("actual_client_mode") or "").upper()
    noel_locked = noel_mode == "LOCKDOWN"
    remediation = {
        "diagnosis": " ".join(diag_parts),
        "is_admin": is_admin,
        "requires_elevation": not is_admin,
        "flow_simulation_msi_installed": not flow_missing,
        "noel_actual_client_mode": noel_mode,
        "requires_noel_cad_exception": noel_locked,
        "noel_instruction": (
            "gWindows endpoint_policy is in LOCKDOWN mode (HKLM\\SOFTWARE\\EndpointPolicy "
            "actual_client_mode=LOCKDOWN), which rejects companion CAD MSIs "
            "with Windows Installer error 1625 (Note 1718). Request a CAD endpoint_policy "
            "exception at docs.local (justification: "
            "Mechanical CAD) and run 'endpoint_ctl sync' in Windows PowerShell."
            if noel_locked
            else ""
        ),
        "elevation_instruction": (
            "Local administrator is already active on this Windows host."
            if is_admin
            else (
                "Enable temporary local administrator at"
                " docs.local on this Windows Cloudtop before"
                " running msiexec or"
                " gemcad_setup(install_missing_solvers=True)."
            )
        ),
        "local_media_found": bool(media.get("found")),
        "msiexec_commands": msiexec_cmds,
        "download_fallback": (
            ""
            if media.get("found")
            else (
                "Download full SOLIDWORKS installer media via docs.local"
                " or docs.local (using your serial at"
                " docs.local), then run SOLIDWORKS Setup -> Modify ->"
                " check 'SOLIDWORKS Simulation' and 'SOLIDWORKS Flow"
                " Simulation' (or pass swwi\\data\\solidworks.msi and Flow"
                " Simulation\\SOLIDWORKS Flow Simulation.msi to msiexec)."
            )
        ),
        "gemcad_auto_remediation_tool": (
            "gemcad_setup(install_missing_solvers=True)"
        ),
        "strict_policy": (
            "NEVER substitute custom Python FEM/FV PDE solvers or"
            " CreateImportedResultsPlot surrogates when native solver binaries"
            " are missing. Either switch to an online backend that has the"
            " native solver installed (gemcad_session(action='switch_backend',"
            " backend='xbox')) or install the missing SOLIDWORKS Simulation /"
            " Flow Simulation MSI features via"
            " gemcad_setup(install_missing_solvers=True)."
        ),
    }

  return {
      "probed": True,
      "is_admin": is_admin,
      "noel_policy": noel_policy,
      "flow_simulation_msi_installed": not flow_missing,
      "products": products,
      "absent_simulation_msi_features": absent_sim_features,
      "local_installer_media": media,
      "remediation": remediation,
  }


def _discover_flexnet_licenses_bounded(
    sw_dir: str = "",
    timeout_s: float | None = None,
) -> dict[str, Any]:
  """Runs `discover_flexnet_licenses`, optionally bounded by a wall-clock timeout."""
  if timeout_s is None:
    return discover_flexnet_licenses(sw_dir=sw_dir)
  eff_t = max(0.1, float(timeout_s))
  box: dict[str, Any] = {}

  def _run() -> None:
    try:
      box["res"] = discover_flexnet_licenses(sw_dir=sw_dir, timeout_s=eff_t)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      box["res"] = {
          "probed": False,
          "reason": f"flexnet_probe_error:{exc}",
          "features": {},
          "checked_out_by_this_host": [],
      }

  probe_thr = threading.Thread(target=_run, daemon=True)
  probe_thr.start()
  probe_thr.join(timeout=eff_t)
  if probe_thr.is_alive() or "res" not in box:
    return {
        "probed": False,
        "reason": f"flexnet_probe_timeout_{int(eff_t)}s",
        "features": {},
        "checked_out_by_this_host": [],
    }
  return box["res"]


def discover_client_capabilities(
    sw_app: Any = None,
    probe_flexnet: bool = True,
    auto_load_simulation: bool = False,
    probe_study_creation: bool = False,
    auto_load_motion: bool = False,
    auto_load_flow_simulation: bool = False,
    flexnet_timeout_s: float | None = None,
) -> dict[str, Any]:
  """Builds a complete dynamic capability & license matrix for the current Windows client."""
  del probe_study_creation  # Handled in sw_full_toolkit.sw_get_client_capabilities.
  install = discover_sw_installation(sw_app)
  sw_dir = install.get("sw_dir", "")
  sim_progid = install.get("simulation_version_progid", "SldWorks.Simulation")
  flex = (
      _discover_flexnet_licenses_bounded(
          sw_dir=sw_dir, timeout_s=flexnet_timeout_s
      )
      if probe_flexnet
      else {"probed": False, "features": {}, "checked_out_by_this_host": []}
  )
  fmap: dict[str, dict[str, Any]] = flex.get("features", {})

  # Probe local client DLLs / TypeLibs without assuming paths
  sim_dll = discover_addin_dll(
      sim_progid, sw_dir, (r"Simulation\cosworks.dll",)
  ) or discover_addin_dll(
      "SldWorks.Simulation", sw_dir, (r"Simulation\cosworks.dll",)
  )
  sim_tlb = discover_typelib_from_registry("SolidWorks Simulation")
  sim_probe = (
      probe_or_load_sw_addin(
          sw_app,
          progids=(sim_progid, "SldWorks.Simulation"),
          dll_path=sim_dll or "",
          auto_load=bool(auto_load_simulation),
      )
      if (sw_app is not None and sim_dll)
      else {
          "addin_loaded": False,
          "load_addin_rc": None,
          "load_addin_enum": "",
      }
  )
  sim_loaded = bool(sim_probe.get("addin_loaded"))

  motion_reg = discover_sw_registered_addin(
      "SOLIDWORKS Motion",
      progids=("SolidWorks.Motion", "SldWorks.MotionStudy"),
      sw_dir=sw_dir,
      dll_rel_fallbacks=(
          r"Motion\swmotionaddin.dll",
          r"Motion\motionsw.dll",
          r"Motion\cmotionsw_wrapper.dll",
          "cmotionsw.dll",
          "swmotionaddin.dll",
      ),
  )
  motion_addin_dll = motion_reg.get("dll_path", "")
  motion_addin_clsid = motion_reg.get("clsid", "")
  motion_tlb_or_dll = motion_addin_dll or (
      discover_addin_dll(
          "SolidWorks.Motion",
          sw_dir,
          (
              r"Motion\cmotionsw_wrapper.dll",
              "cmotionsw.dll",
              "swmotionstudy.tlb",
          ),
      )
      or ""
  )
  motion_probe = (
      probe_or_load_sw_addin(
          sw_app,
          progids=(motion_addin_clsid, "SolidWorks.Motion"),
          dll_path=motion_addin_dll,
          auto_load=bool(auto_load_motion),
      )
      if (sw_app is not None and motion_addin_dll)
      else {
          "addin_loaded": False,
          "load_addin_rc": None,
          "load_addin_enum": "",
      }
  )
  dimxpert_dll = discover_addin_dll(
      "SolidWorks.DimXpert", sw_dir, ("slddimxpertclru.dll", "swdimxpert.tlb")
  )
  sustainability_tlb = discover_addin_dll(
      "Sustainability.SustainabilityApp",
      sw_dir,
      ("sustainability.tlb", r"Sustainability\sustainability.dll"),
  )
  dfmxpress_dll = discover_addin_dll(
      "DFMXpress.Addin",
      sw_dir,
      (r"DFMXpress\dfmaddinu.dll", r"DFMXpress\dfmaddin.tlb"),
  )
  floxpress_tlb = discover_addin_dll(
      "FloXpress.Addin", sw_dir, (r"FloXpress\bin\floworks.tlb",)
  )
  flow_reg = discover_sw_registered_addin(
      "Flow Simulation",
      progids=(
          "{D08D09B9-5944-48DF-9269-936C312A2FEE}",
          "FloWorks.App",
          "FloWorks.App.1",
          "{D93C4797-C108-4BCD-A2D4-238427B71E1A}",
          "NIKAPI.NIKAPI",
          "FwSim.FlowSimulation",
          "FloEFD.swaddin",
          "FloEFD.AppRef",
          "FlowSimulation.Addin",
          "{6D1EE5D5-2B98-4012-A2DE-B122DFBC04B9}",
          "{5C1BB860-261B-4E38-A350-5DB7D6C66567}",
      ),
      sw_dir=sw_dir,
      dll_rel_fallbacks=(
          r"..\SOLIDWORKS Flow Simulation\binCFW\FW03.dll",
          r"Flow Simulation\binCFW\FW03.dll",
          r"Flow Simulation\binCFW\cosmosfloworks.dll",
          r"..\SOLIDWORKS Flow Simulation\binCFW\cosmosfloworks.dll",
          r"..\SOLIDWORKS Flow Simulation\FloEFD.dll",
          r"Flow Simulation\FloEFD.dll",
      ),
  )
  flow_sim_dll = flow_reg.get("dll_path", "")
  flow_sim_clsid = flow_reg.get("clsid", "") or (
      "{D08D09B9-5944-48DF-9269-936C312A2FEE}"
      if flow_sim_dll.lower().endswith("fw03.dll")
      else ""
  )
  if not flow_sim_dll and platform.system().lower() == "windows":
    for pat in (
        (
            r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow"
            r" Simulation\binCFW\FW03.dll"
        ),
        r"C:\Program Files\SOLIDWORKS*\Flow Simulation\binCFW\FW03.dll",
        (
            r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow"
            r" Simulation\binCFW\cosmosfloworks.dll"
        ),
        r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow Simulation\FloEFD.dll",
        (
            r"C:\Program Files\SOLIDWORKS*\Flow"
            r" Simulation\binCFW\cosmosfloworks.dll"
        ),
    ):
      hits = sorted(glob.glob(pat), reverse=True)
      if hits:
        flow_sim_dll = hits[0]
        if not flow_sim_clsid and flow_sim_dll.lower().endswith("fw03.dll"):
          flow_sim_clsid = "{D08D09B9-5944-48DF-9269-936C312A2FEE}"
        break
  flow_probe = (
      probe_or_load_sw_addin(
          sw_app,
          progids=(
              flow_sim_clsid,
              "{D08D09B9-5944-48DF-9269-936C312A2FEE}",
              "FloWorks.App",
              "FloWorks.App.1",
              "NIKAPI.NIKAPI",
              "FwSim.FlowSimulation",
              "FloEFD.AppRef",
              "FloEFD.swaddin",
              "FlowSimulation.Addin",
          ),
          dll_path=flow_sim_dll,
          auto_load=bool(auto_load_flow_simulation),
      )
      if (sw_app is not None and flow_sim_dll)
      else {
          "addin_loaded": False,
          "load_addin_rc": None,
          "load_addin_enum": "",
      }
  )
  costing_dll = discover_addin_dll(
      "Costing.Addin", sw_dir, (r"Costing\sldcosting.dll", r"sldcostingu.dll")
  )
  featureworks_dll = discover_addin_dll(
      "FeatureWorks.FeatureWorksApp",
      sw_dir,
      (r"FeatureWorks\fworks.dll", r"fworks.dll"),
  )
  utilities_dll = discover_addin_dll(
      "Utilities.UtilitiesApp",
      sw_dir,
      (r"Utilities\gtswutilities.dll", r"gtswutilities.dll"),
  )
  routing_dll = discover_addin_dll(
      "SWRouting.Addin", sw_dir, (r"Routing\sldrtadd.dll", r"sldrtadd.dll")
  )
  plastics_dll = discover_addin_dll(
      "Plastics.Addin",
      sw_dir,
      (r"Plastics\swplastics.dll", r"..\SOLIDWORKS Plastics\swplastics.dll"),
  )
  cam_dll = discover_addin_dll(
      "SOLIDWORKSCAM.Addin", sw_dir, (r"..\SOLIDWORKS CAM\cwcam.dll",)
  )
  pdm_dll = discover_addin_dll("ConisioLib.EdmVault")

  core_installed = bool(install.get("executable_path"))
  sim_installed = bool(sim_dll and sim_tlb.get("found"))
  solver_binaries = discover_simulation_solver_binaries(sim_dll)
  motion_analysis_cap = classify_capability_status(
      bool(motion_addin_dll or motion_tlb_or_dll),
      fmap,
      (
          "cae_cosmosmotion",
          "cae_cwstd",
          "cae_cwpro",
          "cae_cwadvpro",
          "swofficepremium",
          "swofficepremium_cwpro",
          "swofficepremium_cwadvpro",
      ),
  )

  modules: dict[str, dict[str, Any]] = {
      "core_cad_3d_2d": {
          **classify_capability_status(
              core_installed, fmap, ("solidworks",), included_in_core_cad=True
          ),
          "dll_or_tlb": install.get("executable_path", ""),
          "description": (
              "3D Parts, Multi-part Assemblies, 2D Drawings/BOM, Sheet Metal,"
              " Weldments, Surfacing, B-Rep Metrology"
          ),
      },
      "simulation_cosmosworks": {
          **classify_capability_status(
              sim_installed,
              fmap,
              (
                  "cae_cwadvpro",
                  "swofficepremium_cwadvpro",
                  "cae_cwpro",
                  "swofficepremium_cwpro",
                  "cae_cwstd",
                  "swofficepremium",
              ),
          ),
          "dll_or_tlb": sim_dll or "",
          "typelib": sim_tlb,
          "addin_currently_loaded": sim_loaded,
          "load_addin_rc": sim_probe.get("load_addin_rc"),
          "load_addin_enum": sim_probe.get("load_addin_enum", ""),
          "progid": sim_progid,
          "solver_binaries": solver_binaries,
          "description": (
              "Native SOLIDWORKS Simulation (COSMOSWorks) FEA & Thermal solver"
              " add-in"
          ),
      },
      "motion_studies": {
          **classify_capability_status(
              bool(motion_tlb_or_dll or core_installed),
              fmap,
              (
                  "cae_cosmosmotion",
                  "cae_cwstd",
                  "cae_cwpro",
                  "cae_cwadvpro",
                  "swofficepremium",
                  "solidworks",
              ),
          ),
          "dll_or_tlb": motion_tlb_or_dll,
          "addin_dll": motion_addin_dll,
          "addin_clsid": motion_addin_clsid,
          "addin_currently_loaded": bool(motion_probe.get("addin_loaded")),
          "load_addin_rc": motion_probe.get("load_addin_rc"),
          "load_addin_enum": motion_probe.get("load_addin_enum", ""),
          "motion_analysis_available": bool(
              motion_analysis_cap.get("available")
          ),
          "motion_analysis_entitlement": motion_analysis_cap,
          "description": (
              "Animation, Basic Motion, and Rigid-Body Kinematic/Dynamic Motion"
              " Analysis"
          ),
      },
      "dimxpert_mbd_gdt": {
          **classify_capability_status(
              bool(dimxpert_dll),
              fmap,
              ("solidworks",),
              included_in_core_cad=True,
          ),
          "dll_or_tlb": dimxpert_dll or "",
          "description": (
              "3D ASME Y14.5 / ISO 1101 PMI GD&T AutoDimensionScheme &"
              " Tolerance Audit"
          ),
      },
      "sustainability": {
          **classify_capability_status(
              bool(sustainability_tlb),
              fmap,
              ("sustainability", "swofficepremium", "solidworks"),
              included_in_core_cad=True,
          ),
          "dll_or_tlb": sustainability_tlb or "",
          "description": (
              "Environmental Lifecycle Impact (Carbon, Energy, Air"
              " Acidification, Water Eutrophication)"
          ),
      },
      "dfmxpress": {
          **classify_capability_status(
              bool(dfmxpress_dll),
              fmap,
              ("solidworks",),
              included_in_core_cad=True,
          ),
          "dll_or_tlb": dfmxpress_dll or "",
          "description": (
              "Design-for-Manufacturing rule checks (mill/drill holes, pockets,"
              " sheet metal)"
          ),
      },
      "floxpress": {
          **classify_capability_status(
              bool(floxpress_tlb),
              fmap,
              ("solidworks",),
              included_in_core_cad=True,
          ),
          "dll_or_tlb": floxpress_tlb or "",
          "description": (
              "Entry-level internal single-inlet/single-outlet water/air flow"
              " wizard"
          ),
      },
      "flow_simulation_cfd": {
          **classify_capability_status(
              bool(flow_sim_dll),
              fmap,
              ("cae_cosmosfloworkspe", "cae_cosmosfloworks_elec"),
          ),
          "dll_or_tlb": flow_sim_dll or "",
          "addin_dll": flow_sim_dll or "",
          "addin_clsid": flow_sim_clsid,
          "addin_currently_loaded": bool(flow_probe.get("addin_loaded")),
          "load_addin_rc": flow_probe.get("load_addin_rc"),
          "load_addin_enum": flow_probe.get("load_addin_enum", ""),
          "description": (
              "Full SOLIDWORKS Flow Simulation 3D Navier-Stokes CFD &"
              " Electronic Cooling"
          ),
      },
      "costing": {
          **classify_capability_status(
              bool(costing_dll), fmap, ("swofficepro", "swofficepremium")
          ),
          "dll_or_tlb": costing_dll or "",
          "description": (
              "Automated Machined & Sheet Metal manufacturing unit cost"
              " estimation"
          ),
      },
      "featureworks": {
          **classify_capability_status(
              bool(featureworks_dll), fmap, ("swofficepro", "swofficepremium")
          ),
          "dll_or_tlb": featureworks_dll or "",
          "description": (
              "Imported STEP/IGES B-Rep parametric feature recognition"
          ),
      },
      "utilities": {
          **classify_capability_status(
              bool(utilities_dll), fmap, ("swofficepro", "swofficepremium")
          ),
          "dll_or_tlb": utilities_dll or "",
          "description": (
              "Compare Geometry/Features, Thickness Analysis, Symmetry Check"
          ),
      },
      "routing": {
          **classify_capability_status(
              bool(routing_dll), fmap, ("swofficepremium",)
          ),
          "dll_or_tlb": routing_dll or "",
          "description": (
              "Electrical Harness, Piping, and Flexible Tubing Routing"
          ),
      },
      "plastics": {
          **classify_capability_status(
              bool(plastics_dll),
              fmap,
              ("plastics_premium", "plastics_advanced", "plastics_std"),
          ),
          "dll_or_tlb": plastics_dll or "",
          "description": (
              "Injection molding fill, pack, cool, and warp simulation"
          ),
      },
      "cam": {
          **classify_capability_status(
              bool(cam_dll), fmap, ("campro", "camstd")
          ),
          "dll_or_tlb": cam_dll or "",
          "description": (
              "CNC toolpath generation (2.5-axis/3-axis milling & turning)"
          ),
      },
      "pdm_vault_client": {
          **classify_capability_status(
              bool(pdm_dll),
              fmap,
              (
                  "swepdm_cadeditorandweb",
                  "swpdmstd_cadeditor",
                  "swepdm_contributor",
              ),
          ),
          "dll_or_tlb": pdm_dll or "",
          "local_vault_views": [
              p
              for p in (r"C:\SWPDM", r"C:\Vault", r"D:\SWPDM")
              if os.path.isdir(p)
          ],
          "description": "SOLIDWORKS PDM Vault Client (ConisioLib.EdmVault)",
      },
  }

  # Determine effective Simulation tier rank dynamically from checked-out or available FlexNet seats
  effective_sim_rank = 0
  has_sw_premium = False
  if sim_installed:
    if not fmap:
      # Standalone non-FlexNet seat: probe optimistic rank 3 and let CreateNewStudy3 verify at runtime
      effective_sim_rank = 3
    else:
      for feat, rnk in (
          ("cae_cwadvpro", 3),
          ("swofficepremium_cwadvpro", 3),
          ("cae_cwpro", 2),
          ("swofficepremium_cwpro", 2),
          ("cae_cwstd", 1),
      ):
        info = fmap.get(feat)
        if info and (
            info.get("checked_out_by_this_host")
            or info.get("available_seats", 0) > 0
        ):
          effective_sim_rank = max(effective_sim_rank, rnk)
      for prem_k in (
          "swofficepremium",
          "swofficepremium_cwpro",
          "swofficepremium_cwadvpro",
      ):
        prem = fmap.get(prem_k)
        if prem and (
            prem.get("checked_out_by_this_host")
            or prem.get("available_seats", 0) > 0
        ):
          has_sw_premium = True

  sim_tier_name = {
      0: (
          "Simulation Premium (via SW Premium Linear Static only)"
          if has_sw_premium
          else "None / Unlicensed"
      ),
      1: "SOLIDWORKS Simulation Standard",
      2: "SOLIDWORKS Simulation Professional",
      3: "SOLIDWORKS Simulation Premium",
  }.get(effective_sim_rank, "Unknown")

  study_entitlements: dict[str, dict[str, Any]] = {}
  for study_key, req in SIMULATION_STUDY_REQUIREMENTS.items():
    licensed = bool(
        sim_installed
        and (
            effective_sim_rank >= req["min_sim_rank"]
            or (req["allow_sw_premium"] and has_sw_premium)
        )
    )
    req_bins = tuple(req.get("required_solver_binaries") or ())
    missing_bins = [
        b
        for b in req_bins
        if solver_binaries and not solver_binaries.get(b, False)
    ]
    solver_bins_ok = len(missing_bins) == 0
    native_ok = bool(licensed and solver_bins_ok)
    if native_ok:
      backend_code = "native_cosmosworks"
    elif licensed and not solver_bins_ok:
      backend_code = "missing_client_solver_msi"
    else:
      backend_code = "unavailable_license_tier"
    study_entitlements[study_key] = {
        "study_type_id": req["study_type_id"],
        "label": req["label"],
        "licensed": licensed,
        "solver_binaries_installed": solver_bins_ok,
        "missing_solver_binaries": missing_bins,
        "native_solver_available": native_ok,
        "solver_backend_when_called": backend_code,
    }

  license_order_raw = ""
  if platform.system().lower() == "windows":
    try:
      winreg = _opt_mod("winreg")

      with winreg.OpenKey(
          winreg.HKEY_CURRENT_USER, r"Software\SolidWorks\Licenses\Settings"
      ) as lk:
        license_order_raw = str(
            winreg.QueryValueEx(lk, "License Order")[0] or ""
        ).strip()
    except OSError:
      pass

  order_ids = [
      x.strip() for x in license_order_raw.split(",") if x.strip().isdigit()
  ]
  std_idx = order_ids.index("3") if "3" in order_ids else 999
  prem_sim_indices = [
      order_ids.index(c)
      for c in ("24", "40", "39", "136", "137")
      if c in order_ids
  ]
  license_order_optimal = (not order_ids) or (
      bool(prem_sim_indices) and min(prem_sim_indices) < std_idx
  )

  all_missing_solver_bins = sorted({
      b
      for ent in study_entitlements.values()
      for b in ent.get("missing_solver_binaries") or []
  })
  msi_audit = discover_msi_and_installer_remediation(
      sw_dir=sw_dir,
      release_year=int(install.get("release_year") or 0),
      missing_solver_binaries=all_missing_solver_bins,
      flow_simulation_installed=bool(flow_sim_dll),
  )

  return {
      "hostname": socket.gethostname(),
      "python_version": platform.python_version(),
      "installation": install,
      "flexnet": flex,
      "msi_feature_audit": msi_audit,
      "solidnetwork_license_order": {
          "raw": license_order_raw,
          "prioritizes_premium_and_simulation": license_order_optimal,
          "recommended_order_prefix": "24,136,137,40,39,20,3",
      },
      "mkl_solver_env": {
          "MKL_ENABLE_INSTRUCTIONS": os.environ.get(
              "MKL_ENABLE_INSTRUCTIONS", ""
          ),
          "MKL_CBWR": os.environ.get("MKL_CBWR", ""),
          "MKL_DISABLE_FAST_MM": os.environ.get("MKL_DISABLE_FAST_MM", ""),
      },
      "simulation_tier": {
          "tier_name": sim_tier_name,
          "effective_sim_rank": effective_sim_rank,
          "has_sw_premium_static": has_sw_premium,
          "study_entitlements": study_entitlements,
      },
      "modules": modules,
      "canonical_api_docs_summary": {
          "official_books_count": len(
              CANONICAL_API_DOCS_CATALOG["official_dassault_api_books"]
          ),
          "entry_url": (
              f"{SW_API_DOC_BASE}/sldworksapiprogguide/Overview/SolidWorks_API_Examples_and_Projects_Overview.htm"
          ),
          "simulation_api_url": (
              f"{SW_API_DOC_BASE}/swsimulationapi/FunctionalCategories-swsimulationapi.html?id=11.1"
          ),
      },
  }


# ---------------------------------------------------------------------------
# Shared Numeric Normalization, Host Resolution & Live-Session Rebuild Guard
# ---------------------------------------------------------------------------


def _parse_finite_float(val: Any) -> float | None:
  """Parses `val` into a finite float, returning None on non-finite/invalid."""
  if val is None or isinstance(val, bool):
    return None
  if isinstance(val, str):
    stripped = val.strip()
    if not stripped:
      return None
    val = stripped
  try:
    f_val = float(val)
    return f_val if math.isfinite(f_val) else None
  except (TypeError, ValueError, OverflowError):
    return None


def safe_float(val: Any, default: float = 0.0) -> float:
  """Converts `val` to a finite float, returning `default` on invalid input.

  Args:
    val: Value to coerce into a finite floating-point number.
    default: Fallback value returned for None, bool, NaN, Inf, or invalid input.

  Returns:
    Parsed finite float, or `default`.
  """
  parsed = _parse_finite_float(val)
  return default if parsed is None else parsed


def opt_float(val: Any, default: float | None = None) -> float | None:
  """Converts `val` to a finite float if present, else returns `default`.

  Args:
    val: Optional value to coerce into a finite float.
    default: Fallback returned when `val` is None, bool, NaN, Inf, or invalid.

  Returns:
    Parsed finite float or `default`.
  """
  parsed = _parse_finite_float(val)
  return default if parsed is None else parsed


def safe_int(val: Any, default: int = 0) -> int:
  """Converts `val` to an int, returning `default` on invalid input.

  Args:
    val: Value to coerce into an integer (supports exact large ints).
    default: Fallback integer returned for None, bool, NaN, Inf, or invalid
      input.

  Returns:
    Parsed integer, or `default`.
  """
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, int):
    return val
  parsed = _parse_finite_float(val)
  return default if parsed is None else int(parsed)


def resolve_configured_windows_host() -> str:
  """Resolves the active Windows CAD workstation hostname dynamically.

  Checks `GEMCAD_WINDOWS_HOST`, `SW_REMOTE_HOST`, local Windows hostnames on
  Windows hosts, and `~/.gemini/config/gemcad.json` (`windows_host`).

  Returns:
    Resolved Windows hostname string or `"<your-windows-host>"` fallback.
  """
  for env_key in ("GEMCAD_WINDOWS_HOST", "SW_REMOTE_HOST"):
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
      return env_val
  if os.name == "nt":
    try:
      win_host = (socket.gethostname() or "").strip()
    except OSError:
      win_host = ""
    return (
        win_host
        or os.environ.get("COMPUTERNAME", "").strip()
        or "<your-windows-host>"
    )
  cfg_path = os.path.expanduser("~/.gemini/config/gemcad.json")
  if os.path.isfile(cfg_path):
    try:
      with open(cfg_path, "r", encoding="utf-8") as cfg_f:
        cfg_data = json.load(cfg_f)
      if isinstance(cfg_data, dict):
        cfg_host = str(cfg_data.get("windows_host") or "").strip()
        if cfg_host:
          return cfg_host
    except (OSError, ValueError):
      pass
  return "<your-windows-host>"


def _call_com_attr(obj: Any) -> Any:
  """Evaluates a SolidWorks COM property or zero-arg method safely."""
  return obj() if callable(obj) else obj


def _get_com_attr(target: Any, attr_name: str, default: Any = None) -> Any:
  """Reads a COM attribute or zero-arg property, returning `default`."""
  try:
    return _call_com_attr(getattr(target, attr_name, default))
  except Exception:  # pylint: disable=broad-exception-caught
    # pywin32 COM property access raises arbitrary pywintypes/com_error.
    return default


def _set_com_attr(target: Any, attr_name: str, value: Any) -> None:
  """Best-effort COM attribute setter ignoring COM errors."""
  try:
    setattr(target, attr_name, value)
  except Exception:  # pylint: disable=broad-exception-caught
    # pywin32 COM attribute assignment raises arbitrary pywintypes/com_error.
    pass


def _call_com_method(target: Any, method_name: str, *args: Any) -> None:
  """Best-effort COM method invocation ignoring COM errors."""
  try:
    getattr(target, method_name)(*args)
  except Exception:  # pylint: disable=broad-exception-caught
    # pywin32 COM method invocation raises arbitrary pywintypes/com_error.
    pass


def is_protected_live_session() -> bool:
  """Returns True when running in a protected live user SOLIDWORKS session."""
  if bool(globals().get("_GEMCAD_PROTECT_CLOSE", False)):
    return True
  if bool(getattr(sys, "_gemcad_hosting_user_doc", False)):
    return True
  frame = inspect.currentframe()
  try:
    if frame is not None:
      frame = frame.f_back
    for _ in range(12):
      if frame is None:
        break
      if bool(frame.f_globals.get("_GEMCAD_PROTECT_CLOSE", False)) or bool(
          frame.f_locals.get("_GEMCAD_PROTECT_CLOSE", False)
      ):
        return True
      frame = frame.f_back
  except AttributeError:
    pass
  finally:
    # Break frame reference cycles explicitly.
    del frame
  return False


def _restore_doc_ui_updates(
    target: Any,
    enable_feature_tree: bool,
    enable_feature_tree_window: bool,
    enable_graphics_update: bool,
) -> None:
  """Restores FeatureManager tree and ActiveView redraw flags on `target`."""
  feat_mgr = _get_com_attr(target, "FeatureManager")
  if feat_mgr is not None:
    _set_com_attr(feat_mgr, "EnableFeatureTree", enable_feature_tree)
    _set_com_attr(
        feat_mgr, "EnableFeatureTreeWindow", enable_feature_tree_window
    )
  mod_view = _get_com_attr(target, "ActiveView")
  if mod_view is not None:
    _set_com_attr(mod_view, "EnableGraphicsUpdate", enable_graphics_update)


@contextlib.contextmanager
def sw_batch_rebuild_guard(
    sw_app: Any = None,
    doc: Any = None,
    *,
    rebuild_on_exit: bool = True,
    preserve_user_session: bool | None = None,
) -> Iterator[Any]:
  """Suspends FeatureManager tree & OpenGL redraws during batch edits.

  Eliminates O(N^2) UI tree and viewport redraw overhead during multi-component
  and multi-mate assembly loops while restoring `EnableFeatureTree`,
  `EnableFeatureTreeWindow`, and `EnableGraphicsUpdate` cleanly in `finally:`.

  Args:
    sw_app: `ISldWorks` instance (or `IModelDoc2` if passed as sole argument).
    doc: Target `IModelDoc2` / `IAssemblyDoc`; resolved from `sw_app.ActiveDoc`
      when None.
    rebuild_on_exit: If True (default) and no exception occurred, calls
      `ForceRebuild3(False)` and `GraphicsRedraw2()` after restoring UI flags.
    preserve_user_session: If True (or None when `_GEMCAD_PROTECT_CLOSE` / live
      user session hosting is active), acts as a non-mutating no-op so an
      engineer's live interactive window is untouched.

  Yields:
    The target `doc` object (or None if no document is open).
  """
  if (
      doc is None
      and sw_app is not None
      and (hasattr(sw_app, "FeatureManager") or hasattr(sw_app, "ActiveView"))
      and not hasattr(sw_app, "ActiveDoc")
  ):
    target_doc = sw_app
    app_obj = None
  else:
    app_obj = sw_app
    target_doc = doc
  if target_doc is None and app_obj is not None:
    target_doc = _get_com_attr(app_obj, "ActiveDoc")

  effective_preserve = (
      bool(preserve_user_session)
      if preserve_user_session is not None
      else is_protected_live_session()
  )
  if effective_preserve or target_doc is None:
    yield target_doc
    return

  prev_graphics_update = True
  prev_feature_tree = True
  prev_feature_tree_window = True
  mod_view = _get_com_attr(target_doc, "ActiveView")
  if mod_view is not None:
    raw_graphics = _get_com_attr(mod_view, "EnableGraphicsUpdate", True)
    prev_graphics_update = True if raw_graphics is None else bool(raw_graphics)
    _set_com_attr(mod_view, "EnableGraphicsUpdate", False)
  feat_mgr = _get_com_attr(target_doc, "FeatureManager")
  if feat_mgr is not None:
    raw_tree = _get_com_attr(feat_mgr, "EnableFeatureTree", True)
    prev_feature_tree = True if raw_tree is None else bool(raw_tree)
    _set_com_attr(feat_mgr, "EnableFeatureTree", False)
    if hasattr(feat_mgr, "EnableFeatureTreeWindow"):
      raw_tree_window = _get_com_attr(feat_mgr, "EnableFeatureTreeWindow", True)
      prev_feature_tree_window = (
          True if raw_tree_window is None else bool(raw_tree_window)
      )
    _set_com_attr(feat_mgr, "EnableFeatureTreeWindow", False)

  completed_cleanly = False
  try:
    yield target_doc
    completed_cleanly = True
  finally:
    if feat_mgr is not None:
      _set_com_attr(feat_mgr, "EnableFeatureTree", prev_feature_tree)
      _set_com_attr(
          feat_mgr, "EnableFeatureTreeWindow", prev_feature_tree_window
      )
    if mod_view is not None:
      _set_com_attr(mod_view, "EnableGraphicsUpdate", prev_graphics_update)
    # Also restore ActiveDoc if user code switched docs inside the guard.
    if app_obj is not None:
      current_active = _get_com_attr(app_obj, "ActiveDoc")
      if current_active is not None and current_active is not target_doc:
        _restore_doc_ui_updates(current_active, True, True, True)
    if rebuild_on_exit and completed_cleanly and target_doc is not None:
      _call_com_method(target_doc, "ForceRebuild3", False)
      _call_com_method(target_doc, "GraphicsRedraw2")
