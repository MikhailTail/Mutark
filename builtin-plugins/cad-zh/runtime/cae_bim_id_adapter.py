"""Enterprise CAE, Datacenter BIM, and Industrial Design adapter for GemCAD.

Provides strict real-solver and real-tool passthrough (`STRICT_REAL_SOLVE`)
behind the `registry.EngineeringAdapter` protocol, gated by two feature flags:
  - `enterprise_cae_solvers`:
      - `cae_solvers_entitlement_audit`
      - `ansys_mechanical_or_fluent_run`
      - `abaqus_or_floefd_run`
      - `comsol_or_matlab_batch_run`
  - `bim_and_industrial_design`:
      - `revit_or_bim360_inspect`
      - `rhino_or_keyshot_execute`

Never fabricates synthetic FEA/CFD/multiphysics/render numbers when a solver
binary or Python binding is missing; returns structured `status="unavailable"`
payloads with corporate license server (`license-network`, `license_vpn`)
and `go/` provisioning instructions instead.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from concurrent import futures
import dataclasses
import hashlib
import html
import importlib.machinery
import importlib.util
import json
import math
import os
import pathlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.parse

import adapter_protocol
import bim_aps_client
import corp_overlay
import gemcad_uplink
import license_preflight
import registry
import script_loader
import transport_backends
import windows_bootstrap
from cad_checks import fea_trust
from cad_checks import script_preflight

ADAPTER_NAME = "cae_bim_id"
ADAPTER_DISPLAY_NAME = (
    "Enterprise CAE Solvers (Ansys Mechanical/Fluent, FloEFD, Abaqus, COMSOL,"
    " MATLAB), Datacenter BIM (Revit/Navisworks/BIM 360), & Industrial Design"
    " (Rhino/Grasshopper, KeyShot)"
)
STRICT_REAL_SOLVE = True
DEFAULT_IDLE_RELEASE_S = 600.0
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WINDOWS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\[^\\])")
_WIN_JSON_MARKER = "GEMCAD_CAE_JSON:"
_CAE_LICENSE_DENIED_RE = re.compile(
    r"license\s+for\s+.+?\s+is\s+not\s+available"
    r"|license\s+checkout\s+failed"
    r"|license\s+manager\s+error"
    r"|checkout\s+failed[^\n]*license"
    r"|cannot\s+connect\s+to\s+license\s+server"
    r"|license\s+server\s+(?:system\s+)?"
    r"(?:does\s+not\s+support|is\s+down|unreachable|not\s+responding"
    r"|connection\s+refused)"
    r"|no\s+(?:such\s+feature\s+exists|valid\s+license"
    r"|license\s+(?:available|found|tokens?))"
    r"|invalid\s+license"
    r"|all\s+licenses?\s+(?:are\s+)?in\s+use"
    r"|mathworks\s+licensing\s+error(?:\s+\d+)?"
    r"|unable\s+to\s+(?:obtain|check\s*out|find)\s+(?:a\s+)?license"
    r"(?:\s+for\s+[^\n]+)?"
    r"|(?:flexlm|dsls)\s*(?:error|fail|denied|unavailable|timeout"
    r"|license\s+error|:[^\n]*(?:fail|error|denied|unavailable|cannot"
    r"|refused))"
    r"|ansysli_servers"
    r"|(?:nxefdsolver|mgls_license_file|efd_license_server)[^\n]*"
    r"(?:fail|error|denied|unavailable|not\s+found|cannot)",
    re.IGNORECASE,
)
_CAE_OOM_KILLED_RE = re.compile(
    r"\b(?:exitcode\s+137(?::0)?|exit\s+code\s+137|oom[- ]?kill(?:ed)?"
    r"|out\s+of\s+memory)\b|^\s*killed\b",
    re.IGNORECASE | re.MULTILINE,
)

CAE_BIM_ID_TOOL_NAMES: tuple[str, ...] = (
    "cae_solvers_entitlement_audit",
    "ansys_mechanical_or_fluent_run",
    "abaqus_or_floefd_run",
    "comsol_or_matlab_batch_run",
    "revit_or_bim360_inspect",
    "rhino_or_keyshot_execute",
)

# Corporate FlexLM / license server endpoints for reachability probing.
CORP_LICENSE_SERVERS: tuple[dict[str, Any], ...] = (
    {
        "id": "clh_ansys",
        "service": "license-network (ansyslmd)",
        "tools": ["ansys_aedt", "ansys_mechanical", "ansys_fluent"],
        "hosts": [
            ("license-server.local", 1055),
            ("license-server.local.example.invalid", 1055),
            ("license-server.local.example.invalid", 1055),
        ],
        "env_var": "ANSYSLMD_LICENSE_FILE",
    },
    {
        "id": "clh_siemens",
        "service": "license-network (saltd / Siemens)",
        "tools": ["simcenter_floefd", "siemens_nx"],
        "hosts": [
            ("license-server.local", 1717),
            ("license-server.local.example.invalid", 1717),
        ],
        "env_var": "SALT_LICENSE_SERVER",
    },
    {
        "id": "dspa_sys_lic",
        "service": "license_vpn (DSPA FlexLM)",
        "tools": ["simcenter_floefd", "simulia_abaqus"],
        "hosts": [
            ("127.0.0.1", 5280),
            ("127.0.0.1", 28000),
        ],
        "env_var": "LM_LICENSE_FILE",
    },
    {
        "id": "clh_comsol",
        "service": "license-network (LMCOMSOL)",
        "tools": ["comsol"],
        "hosts": [
            ("license-server.local", 1718),
            ("license-server.local.example.invalid", 1718),
        ],
        "env_var": "LMCOMSOL_LICENSE_FILE",
    },
    {
        "id": "clh_matlab",
        "service": "license-network (MLM / MathWorks)",
        "tools": ["matlab", "simulink"],
        "hosts": [
            ("license-server.local", 27000),
            ("license-server.local.example.invalid", 27000),
        ],
        "env_var": "MLM_LICENSE_FILE",
    },
    {
        "id": "clh_autodesk",
        "service": "license-network (adskflex)",
        "tools": ["revit", "navisworks", "autocad"],
        "hosts": [
            ("license-server.local.example.invalid", 27005),
            ("license-server.local.example.invalid", 27005),
        ],
        "env_var": "ADSKFLEX_LICENSE_FILE",
    },
)

PROVISIONING_LINKS: dict[str, str] = {
    "ansys_aedt": (
        "Ansys Electronics Desktop (Icepak/HFSS/SIwave/Q3D) via companion"
        " `em_tool_control` (`ansys-simulation` MCP) + IT software"
        " license ticket (ansyslmd 1055@license-server)"
    ),
    "ansys_mechanical": (
        "IT software license ticket (ansyslmd 1055@license-server)"
    ),
    "ansys_workbench": (
        "IT software license ticket (ansyslmd 1055@license-server)"
    ),
    "ansys_fluent": (
        "IT software license ticket (ansyslmd 1055@license-server)"
    ),
    "simcenter_floefd": (
        "license-network (1717@license-server.local) / license_vpn / gPrEM"
        " (EFD_LICENSE_SERVER / MGLS_LICENSE_FILE) + IT CAE media; for"
        " SOLIDWORKS Flow Simulation use"
        " `sw_run_cosmos_fea(study_type='fluid')`"
    ),
    "simulia_abaqus": (
        "license-network / license_vpn Dassault SIMULIA FlexLM + IT media"
    ),
    "comsol": "docs.local (license-network LMCOMSOL)",
    "matlab": "docs.local (MathWorks Campus/Corp license)",
    "revit_bim360": (
        "docs.local (Enterprise BIM 360) & docs.local"
        " (Autodesk Revit / Navisworks Hybrid Software)"
    ),
    "rhino_grasshopper": (
        "docs.local (McNeel Rhino 3D Zoo/Named-User) or `pip install"
        " rhino3dm` for headless OpenNURBS inspection"
    ),
    "keyshot": (
        "docs.local (Luxion KeyShot Studio floating/named-user license)"
    ),
}

# Co-registered Google3 plugins and skills for clean routing separation.
CO_REGISTERED_COMPANIONS: dict[str, dict[str, str]] = {
    "autodesk_acc": {
        "plugin": "autodesk_acc",
        "source": "experimental/users/lukesmall/plugins/autodesk_acc",
        "scope": (
            "1-click ACC/BIM 360 cloud browsing, Revit model download,"
            " RFIs/Issues, and Revit PropertyDatabase diffing"
        ),
        "gemcad_role": (
            "Local .rvt/.ifc/.nwd geometry inspection and MCAD/CFD handoffs"
        ),
    },
    "comsol_java_batch": {
        "skill": "comsol-java-batch",
        "source": "learning/gemini/agents/skills/comsol_java_batch/SKILL.md",
        "scope": "COMSOL Java API & batch modeling guides",
        "gemcad_role": "Thin headless `comsol batch` execution & telemetry",
    },
    "matlab_skill": {
        "skill": "matlab",
        "source": (
            "third_party/py/google/science_tools/tools/lib/matlab/SKILL.md"
        ),
        "scope": "MATLAB language/toolbox conventions and workflows",
        "gemcad_role": "Thin headless `matlab -batch` execution & telemetry",
    },
    "em_tool_control": {
        "plugin": "em_tool_control",
        "source": (
            "learning/gemini/infotasks/physical_engineering/em_tool_control"
        ),
        "scope": "Ansys AEDT (HFSS, SIwave, Q3D, Icepak) & Cadence Sigrity",
        "gemcad_role": (
            "Greenfield Ansys Mechanical (MAPDL) / Fluent, Simcenter FloEFD,"
            " SIMULIA Abaqus, Rhino, and KeyShot"
        ),
    },
}

_LOCAL_SOLVER_CANDIDATES: dict[str, tuple[str, ...]] = {
    "ansys_aedt": ("ansysedt",),
    "ansys_mechanical": (
        "ansys262",
        "ansys261",
        "ansys252",
        "ansys251",
        "ansys242",
        "ansys241",
        "ansys232",
        "ansys",
        "mapdl",
    ),
    "ansys_fluent": ("fluent",),
    "simcenter_floefd": (
        "run-FloEFD.sh",
        "efdsolver",
        "submit_floefd",
        "submit_floefd.sh",
        "floefd",
    ),
    "simulia_abaqus": ("abaqus", "abq2024", "abq2023", "abq2022"),
    "comsol": ("comsol", "comsolbatch"),
    "matlab": ("matlab",),
    "revit": ("revit",),
    "navisworks": ("roamer", "navisworks"),
    "rhino": ("rhino",),
    "keyshot": ("keyshot", "keyshot_headless"),
}

_LINUX_EXTRA_SEARCH_GLOBS: dict[str, tuple[str, ...]] = {
    "ansys_aedt": (
        "/usr/ansys_inc/v*/AnsysEM/ansysedt",
        "/usr/ansys_inc/v*/v*/AnsysEM/ansysedt",
        "/opt/ansys_inc/v*/AnsysEM/ansysedt",
        "/opt/ansys_inc/v*/v*/AnsysEM/ansysedt",
    ),
    "ansys_mechanical": (
        "/usr/ansys_inc/v*/ansys/bin/ansys*",
        "/opt/ansys_inc/v*/ansys/bin/ansys*",
    ),
    "ansys_fluent": (
        "/usr/ansys_inc/v*/fluent/bin/fluent",
        "/opt/ansys_inc/v*/fluent/bin/fluent",
    ),
    "simcenter_floefd": (
        "/apps/siemens/floefd/bin/run-FloEFD.sh",
        "/apps/siemens/floefd/bin/efdsolver",
        "/apps/scripts/submit_floefd.sh",
        "/opt/siemens/floefd*/bin/run-FloEFD.sh",
        "/opt/siemens/floefd*/bin/efdsolver",
    ),
    "simulia_abaqus": (
        "/opt/abaqus/Commands/abaqus",
        "/usr/SIMULIA/Commands/abaqus",
    ),
    "comsol": (
        "/usr/local/comsol*/multiphysics/bin/comsol",
        "/opt/comsol*/multiphysics/bin/comsol",
    ),
    "matlab": (
        "/usr/local/MATLAB/R*/bin/matlab",
        "/opt/MATLAB/R*/bin/matlab",
    ),
}


def _find_local_binary(solver_key: str) -> str:
  """Locates a real executable binary for `solver_key` on PATH or opt roots."""
  for name in _LOCAL_SOLVER_CANDIDATES.get(solver_key, ()):
    hit = shutil.which(name)
    if hit:
      return hit
    local_bin = pathlib.Path.home() / ".local" / "bin" / name
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
      return str(local_bin)

  for pattern in _LINUX_EXTRA_SEARCH_GLOBS.get(solver_key, ()):
    parts = pathlib.Path(pattern)
    parent_str = str(parts.parent)
    if "*" not in parent_str:
      p_dir = pathlib.Path(parent_str)
      if p_dir.is_dir():
        for cand in sorted(p_dir.glob(parts.name), reverse=True):
          if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    else:
      root = pathlib.Path("/")
      rel = pattern.lstrip("/")
      for cand in sorted(root.glob(rel), reverse=True):
        if cand.is_file() and os.access(cand, os.X_OK):
          return str(cand)
  return ""


def _cad_venv_roots() -> list[pathlib.Path]:
  """Returns candidate isolated CAD Python venv roots in priority order."""
  roots: list[pathlib.Path] = []
  env_venv = os.environ.get("GEMCAD_CAD_VENV", "").strip()
  if env_venv:
    roots.append(pathlib.Path(os.path.expanduser(env_venv)))
  roots.extend([
      pathlib.Path.home() / ".gemini" / "gemcad_cad_venv",
      pathlib.Path("/opt/cad-venv"),
      pathlib.Path("/opt/gemcad_cad_venv"),
  ])
  return roots


def _find_cad_venv_python() -> str:
  """Returns the Python executable inside the isolated GemCAD CAD venv, if any."""
  env_py = os.environ.get("GEMCAD_CAD_VENV_PYTHON", "").strip()
  if env_py:
    expanded_py = os.path.expanduser(env_py)
    if os.path.isfile(expanded_py):
      return os.path.abspath(expanded_py)
  for root in _cad_venv_roots():
    for rel in (
        ("bin", "python3"),
        ("bin", "python"),
        ("Scripts", "python.exe"),
    ):
      cand = root.joinpath(*rel)
      if cand.is_file():
        return os.path.abspath(str(cand))
  return ""


def _cad_venv_site_packages_dirs() -> list[str]:
  """Returns existing site-packages directories inside GemCAD CAD venvs."""
  sp_dirs: list[str] = []
  for root in _cad_venv_roots():
    if not root.is_dir():
      continue
    win_sp = root / "Lib" / "site-packages"
    if win_sp.is_dir():
      sp_dirs.append(str(win_sp))
    lib_dir = root / "lib"
    if lib_dir.is_dir():
      try:
        for child in sorted(lib_dir.iterdir()):
          if child.is_dir() and child.name.startswith("python"):
            sp = child / "site-packages"
            if sp.is_dir():
              sp_dirs.append(str(sp))
      except OSError:
        pass
  return sp_dirs


def _probe_python_module(module_name: str) -> bool:
  """Returns True if `module_name` is in current Python or `~/.gemini/gemcad_cad_venv`."""
  if module_name in sys.modules:
    return True
  try:
    if importlib.util.find_spec(module_name) is not None:
      return True
  except (ImportError, ValueError, ModuleNotFoundError):
    pass
  sp_dirs = _cad_venv_site_packages_dirs()
  if sp_dirs:
    top_pkg = module_name.split(".", 1)[0]
    try:
      if importlib.machinery.PathFinder.find_spec(top_pkg, sp_dirs) is not None:
        return True
    except (ImportError, ValueError, ModuleNotFoundError):
      pass
  return False


def _is_stripped_python_env_var(key: str) -> bool:
  """Returns True if `key` is an inherited Python env var to strip."""
  upper = key.upper()
  return (
      upper.startswith(("PYTHON", "_PYTHON_")) or upper == "__PYVENV_LAUNCHER__"
  )


def _run_cad_venv_python_json(
    py_script: str,
    script_args: Sequence[str],
    *,
    timeout_s: float = 20.0,
) -> dict[str, Any] | None:
  """Executes `py_script` inside the isolated CAD venv and parses its JSON stdout."""
  venv_py = _find_cad_venv_python()
  if not venv_py:
    return None
  # Anchor relative paths via abspath (not resolve) before changing cwd so venv
  # Python symlinks remain intact for pyvenv.cfg discovery.
  venv_py = os.path.abspath(venv_py)
  env = {
      k: v for k, v in os.environ.items() if not _is_stripped_python_env_var(k)
  }
  env["PYTHONNOUSERSITE"] = "1"
  env["PYTHONSAFEPATH"] = "1"
  env["PYTHONUTF8"] = "1"
  try:
    with tempfile.TemporaryDirectory(
        prefix="gemcad_venv_cwd_", ignore_cleanup_errors=True
    ) as safe_cwd:
      proc = subprocess.run(
          [venv_py, "-c", py_script, *script_args],
          cwd=safe_cwd,
          env=env,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=timeout_s,
          check=False,
      )
  except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
    return {
        "status": "error",
        "error": f"Isolated CAD venv Python failed: {exc}",
    }
  if proc.returncode != 0:
    err_tail = (proc.stderr or proc.stdout or "").strip()
    return {
        "status": "error",
        "error": (
            f"Isolated CAD venv Python exited {proc.returncode}: {err_tail}"
        ),
    }
  lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
  if not lines:
    return {"status": "error", "error": "Isolated CAD venv returned no output."}
  try:
    parsed = json.loads(lines[-1])
    if isinstance(parsed, dict):
      return parsed
    return {
        "status": "error",
        "error": "Unexpected non-dict JSON from CAD venv.",
    }
  except json.JSONDecodeError as exc:
    return {
        "status": "error",
        "error": f"Failed to parse CAD venv JSON output: {exc}",
    }


_RHINO_3DM_VENV_INSPECT_PY = script_loader.load_script_source(
    "rhino_3dm_inspect.py",
    subdir="remote_scripts",
    anchor_file=__file__,
).strip()

_IFC_VENV_INSPECT_PY = script_loader.load_script_source(
    "ifc_venv_inspect.py",
    subdir="remote_scripts",
    anchor_file=__file__,
).strip()

def _probe_tcp_reachable(host: str, port: int, timeout_s: float = 1.5) -> bool:
  """Fast TCP reachability probe for a license server host:port."""
  try:
    with socket.create_connection(
        (host, int(port)), timeout=max(0.1, float(timeout_s))
    ):
      return True
  except OSError:
    return False


def _parse_ansys_license_endpoints() -> list[tuple[str, int]]:
  """Returns `(host, port)` endpoints from `ANSYSLMD_LICENSE_FILE` or corp defaults."""
  discovered = license_preflight.discover_license_endpoints(
      "ansys",
      env_vars=("ANSYSLMD_LICENSE_FILE",),
      default_port=1055,
      default_endpoints=_default_corp_license_endpoints_for_solver(
          "ansys_mechanical"
      ),
  )
  return list(discovered.endpoints)


_LOCAL_CAE_LICENSE_ENV_VARS: dict[str, tuple[str, ...]] = {
    "ansys_mechanical": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "ansys_fluent": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "ansys_workbench": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "ansys_aedt": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "simulia_abaqus": (
        "ABAQUSLM_LICENSE_FILE",
        "DSLS_LICENSE_FILE",
        "LM_LICENSE_FILE",
    ),
    "simcenter_floefd": (
        "SALT_LICENSE_SERVER",
        "MGLS_LICENSE_FILE",
        "EFD_LICENSE_SERVER",
        "LM_LICENSE_FILE",
    ),
    "comsol": ("LMCOMSOL_LICENSE_FILE", "LM_LICENSE_FILE"),
    "matlab": ("MLM_LICENSE_FILE", "LM_LICENSE_FILE"),
    "rhino": ("RHINO_ZOO_SERVER",),
    "keyshot": ("KEYSHOT_LICENSE_FILE",),
}
_CAE_LICENSE_DEFAULT_PORTS: dict[str, int] = {
    "ansys_mechanical": 1055,
    "ansys_fluent": 1055,
    "ansys_workbench": 1055,
    "ansys_aedt": 1055,
    "simulia_abaqus": license_preflight.DEFAULT_FLEXLM_PORT,
    "simcenter_floefd": 1717,
    "comsol": 1718,
    "matlab": license_preflight.DEFAULT_FLEXLM_PORT,
    "rhino": 80,
    "keyshot": license_preflight.DEFAULT_FLEXLM_PORT,
}
_CAE_FAIL_OPEN_WHEN_UNCONFIGURED_SOLVERS = frozenset({"rhino", "keyshot"})


def _parse_license_file_servers(
    path: pathlib.Path,
) -> tuple[list[tuple[str, int]], bool]:
  """Parses FlexLM `SERVER` directives from a `.lic`/`.dat` file.

  Args:
    path: Path to an existing local FlexLM license file.

  Returns:
    Tuple `(endpoints, is_nodelocked)`. `is_nodelocked` is True when the file
    is readable and non-empty but declares no `SERVER` host (standalone or
    nodelocked license that does not require TCP reachability).
  """
  endpoints, is_nodelocked = license_preflight.parse_license_file_servers(path)
  return list(endpoints), is_nodelocked


def _collect_local_cae_license_files(
    solver_key: str, *, bin_path: str = ""
) -> list[pathlib.Path]:
  """Collects local `.lic`/`.dat` file candidates for `solver_key`."""
  lic_candidates: list[pathlib.Path] = []
  if solver_key == "matlab":
    matlab_home = pathlib.Path.home() / ".matlab"
    if matlab_home.is_dir():
      try:
        lic_candidates.extend(
            sorted(matlab_home.glob("*_licenses/*.lic"), reverse=True)
        )
      except OSError:
        pass
    if bin_path:
      try:
        matlab_root = pathlib.Path(bin_path).resolve().parent.parent
        lic_dir = matlab_root / "licenses"
        if lic_dir.is_dir():
          lic_candidates.extend(sorted(lic_dir.glob("*.lic")))
      except OSError:
        pass
  elif solver_key == "comsol" and bin_path:
    try:
      comsol_root = pathlib.Path(bin_path).resolve().parent.parent
      lic_dat = comsol_root / "license" / "license.dat"
      if lic_dat.is_file():
        lic_candidates.append(lic_dat)
    except OSError:
      pass
  return lic_candidates


def _discover_local_cae_license_endpoints(
    solver_key: str, *, bin_path: str = ""
) -> tuple[list[tuple[str, int]], bool]:
  """Discovers local FlexLM TCP `(host, port)` endpoints for `solver_key`.

  Delegates parsing and discovery to shared `license_preflight.py`: inspects
  solver license env vars, local `.lic`/`.dat` files (including
  `~/.matlab/*_licenses/*.lic` and `<install_root>/licenses/*.lic`), and
  corporate defaults (when not external and not a fail-open-when-unconfigured
  suite such as Rhino/KeyShot) when no nodelocked license is present.

  Args:
    solver_key: Canonical solver key (e.g. `'matlab'`, `'comsol'`,
      `'simulia_abaqus'`, `'simcenter_floefd'`, `'ansys_mechanical'`,
      `'ansys_aedt'`, `'rhino'`, `'keyshot'`).
    bin_path: Optional resolved path to the local solver executable.

  Returns:
    Tuple `(endpoints, is_nodelocked)`.
  """
  env_vars = _LOCAL_CAE_LICENSE_ENV_VARS.get(solver_key, ())
  default_port = _CAE_LICENSE_DEFAULT_PORTS.get(
      solver_key, license_preflight.DEFAULT_FLEXLM_PORT
  )
  discovered = license_preflight.discover_license_endpoints(
      solver_key,
      env_vars=env_vars,
      default_port=default_port,
      allow_default_endpoints_when_unconfigured=False,
  )
  endpoints = list(discovered.endpoints)
  saw_nodelocked = discovered.has_nodelocked_or_local_file

  if not endpoints and not saw_nodelocked:
    lic_candidates = _collect_local_cae_license_files(
        solver_key, bin_path=bin_path
    )
    if lic_candidates:
      file_discovered = license_preflight.discover_license_endpoints(
          solver_key,
          file_candidates=lic_candidates,
          default_port=default_port,
          allow_default_endpoints_when_unconfigured=False,
      )
      endpoints = list(file_discovered.endpoints)
      saw_nodelocked = file_discovered.has_nodelocked_or_local_file

  if saw_nodelocked:
    return [], True

  allow_defaults = solver_key not in _CAE_FAIL_OPEN_WHEN_UNCONFIGURED_SOLVERS
  if not endpoints and allow_defaults and not corp_overlay.is_external_mode():
    endpoints = _default_corp_license_endpoints_for_solver(solver_key)

  return endpoints, False


def _format_local_cae_license_remediation(
    solver_key: str, checked: Sequence[str]
) -> str:
  """Formats actionable remediation text for unreachable CAE license servers."""
  prov_key = "rhino_grasshopper" if solver_key == "rhino" else solver_key
  remediation = PROVISIONING_LINKS.get(prov_key, "")
  if not corp_overlay.is_external_mode():
    vpn_hint = (
        "Verify corporate VPN / network connectivity (e.g. `vpn_tunnel` / Corp"
        f" VPN) to license server(s) {', '.join(checked)}."
    )
    remediation = f"{remediation} — {vpn_hint}" if remediation else vpn_hint
  return remediation


def _check_local_cae_license_reachable(
    solver_key: str,
    *,
    bin_path: str = "",
    analysis_type: str = "",
    timeout_s: float = 1.5,
) -> dict[str, Any] | None:
  """Runs a fast <1.5s cached TCP FlexLM pre-check before launching a solver.

  Delegates to shared `license_preflight.py` (45s positive / 3s negative TTL
  cache, parallel early-return TCP probing, hard wall-clock deadline cap).
  Skips nodelocked/standalone licenses, unconfigured fail-open suites (e.g.
  Rhino/KeyShot), `GEMCAD_SKIP_LICENSE_PREFLIGHT=1`, and `TEST_TMPDIR` unless
  `GEMCAD_FORCE_CAE_LICENSE_PREFLIGHT=1` or `GEMCAD_FORCE_LICENSE_PREFLIGHT=1`
  is set.

  Args:
    solver_key: Canonical solver key.
    bin_path: Resolved path to the local solver executable.
    analysis_type: Optional analysis tag forwarded to error payloads.
    timeout_s: Overall wall-clock deadline and per-endpoint TCP connect timeout
      in seconds.

  Returns:
    Structured `capability_unavailable` (`error_code='license_unreachable'`)
    payload if all discovered network FlexLM endpoints are unreachable, else
    `None`.
  """
  if str(
      os.environ.get(license_preflight.GLOBAL_SKIP_ENV_VAR, "")
  ).strip().lower() in ("1", "true", "yes", "on"):
    return None
  force_preflight = bool(
      os.environ.get("GEMCAD_FORCE_CAE_LICENSE_PREFLIGHT", "")
      or os.environ.get(license_preflight.GLOBAL_FORCE_ENV_VAR, "")
  )
  if os.environ.get("TEST_TMPDIR") and not force_preflight:
    return None

  endpoints, is_nodelocked = _discover_local_cae_license_endpoints(
      solver_key, bin_path=bin_path
  )
  if is_nodelocked or not endpoints:
    return None

  checked = [f"{h}:{p}" for h, p in endpoints]
  remediation = _format_local_cae_license_remediation(solver_key, checked)

  # Preserve compatibility with unit tests that monkeypatch
  # `_any_tcp_endpoint_reachable` directly.
  if _any_tcp_endpoint_reachable is not _default_any_tcp_endpoint_reachable:
    if _any_tcp_endpoint_reachable(endpoints, timeout_s=timeout_s):
      return None
    out = license_preflight.build_license_unreachable_payload(
        solver_key,
        endpoints,
        elapsed_ms=0.0,
        remediation=remediation,
        status="capability_unavailable",
        extra_fields={
            "strict_real_solve": STRICT_REAL_SOLVE,
            "solver": solver_key,
        },
    )
  else:
    probe_res = license_preflight.check_license_endpoints_reachable(
        endpoints,
        suite=solver_key,
        timeout_s=timeout_s,
        allow_in_tests=True,
        remediation=remediation,
        status_on_failure="capability_unavailable",
        probe_fn=_probe_tcp_reachable,
    )
    if probe_res.get("ok", True):
      return None
    out = dict(probe_res)
    out["strict_real_solve"] = STRICT_REAL_SOLVE
    out["solver"] = solver_key

  if analysis_type:
    out["analysis_type"] = analysis_type
  if solver_key.startswith("ansys_") and not corp_overlay.is_external_mode():
    out["license_server"] = "1055@license-server.local/license-server.local/license-server.local"
  return out


def _any_tcp_endpoint_reachable(
    endpoints: Sequence[tuple[str, int]], *, timeout_s: float = 1.5
) -> bool:
  """Probes `(host, port)` pairs concurrently via shared `license_preflight`."""
  if not endpoints:
    return True
  res = license_preflight.check_license_endpoints_reachable(
      endpoints,
      timeout_s=timeout_s,
      allow_in_tests=True,
      probe_fn=_probe_tcp_reachable,
  )
  return bool(res.get("ok", True))


_default_any_tcp_endpoint_reachable = _any_tcp_endpoint_reachable


_WIN_CAE_LICENSE_ENV_VARS: dict[str, tuple[str, ...]] = {
    "ansys_mechanical": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "ansys_fluent": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "ansys_workbench": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "ansys_aedt": ("ANSYSLMD_LICENSE_FILE", "LM_LICENSE_FILE"),
    "simulia_abaqus": ("ABAQUSLM_LICENSE_FILE", "DSLS_LICENSE_FILE"),
    "simcenter_floefd": (
        "SALT_LICENSE_SERVER",
        "MGLS_LICENSE_FILE",
        "EFD_LICENSE_SERVER",
        "LM_LICENSE_FILE",
    ),
    "comsol": ("LMCOMSOL_LICENSE_FILE",),
    "matlab": ("MLM_LICENSE_FILE",),
    "rhino": ("RHINO_ZOO_SERVER",),
    "keyshot": ("KEYSHOT_LICENSE_FILE",),
}
_DEFAULT_WIN_CAE_SYNC_WAIT_S = 35.0


def _resolve_win_cae_sync_wait_s() -> float:
  """Returns sync wait slice (seconds) before auto-promoting Windows CAE jobs."""
  raw = str(os.environ.get("GEMCAD_CAE_WIN_SYNC_WAIT_S", "")).strip()
  if raw:
    try:
      val = float(raw)
      if val <= 0.0:
        return 0.0
      return max(0.5, min(180.0, val))
    except ValueError:
      pass
  return _DEFAULT_WIN_CAE_SYNC_WAIT_S


def _default_corp_license_endpoints_for_solver(
    solver_key: str,
) -> list[tuple[str, int]]:
  """Returns default corporate FlexLM `(host, port)` pairs for `solver_key`."""
  if corp_overlay.is_external_mode():
    return []
  if solver_key in _CAE_FAIL_OPEN_WHEN_UNCONFIGURED_SOLVERS:
    return []
  corp_eps = corp_overlay.get_corp_default_license_endpoints(solver_key)
  if corp_eps:
    return [(str(h), int(p)) for h, p in corp_eps]
  lookup_key = (
      "ansys_mechanical" if solver_key == "ansys_workbench" else solver_key
  )
  out: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  for entry in CORP_LICENSE_SERVERS:
    tools = entry.get("tools") or ()
    if lookup_key in tools:
      for host_s, port_i in entry.get("hosts", ()):
        pair = (str(host_s), int(port_i))
        if pair not in seen:
          seen.add(pair)
          out.append(pair)
  return out


def _build_windows_license_preflight_ps(
    solver_key: str, *, timeout_ms: int = 1500
) -> str:
  """Builds a fast <1.5s parallel PowerShell TCP license pre-check snippet."""
  env_vars = _WIN_CAE_LICENSE_ENV_VARS.get(solver_key)
  if not env_vars:
    return ""
  default_pairs = _default_corp_license_endpoints_for_solver(solver_key)
  env_arr = ",".join(_ps_single_quote(v) for v in env_vars)
  def_arr = ",".join(
      f"@({_ps_single_quote(h)},{int(p)})" for h, p in default_pairs
  )
  default_port = _CAE_LICENSE_DEFAULT_PORTS.get(
      solver_key, license_preflight.DEFAULT_FLEXLM_PORT
  )
  ms = max(250, min(5000, int(timeout_ms)))
  timeout_s_int = max(1, (ms + 999) // 1000)
  return script_loader.render_powershell_template(
      "cae_license_preflight.ps1",
      {
          "__ENV_VARS__": env_arr,
          "__DEFAULT_ENDPOINTS__": def_arr,
          "__DEFAULT_PORT__": str(int(default_port)),
          "__TIMEOUT_S__": str(timeout_s_int),
          "__WIN_JSON_MARKER__": _ps_single_quote(_WIN_JSON_MARKER),
      },
      subdir="remote_scripts",
      anchor_file=__file__,
  )

def _is_windows_path(path: str) -> bool:
  r"""Returns True when `path` is a Windows drive (`C:\...`) or UNC path."""
  return bool(_WINDOWS_PATH_RE.match((path or "").strip()))


def _ps_single_quote(value: str) -> str:
  """Wraps `value` in a ConstrainedLanguage-safe PowerShell single-quoted string."""
  return "'" + str(value).replace("'", "''") + "'"


def _extract_marked_json(stdout: str) -> dict[str, Any] | None:
  """Extracts the last `_WIN_JSON_MARKER` JSON object from PowerShell stdout."""
  raw = stdout or ""
  for line in reversed(raw.splitlines()):
    stripped = line.strip()
    if stripped.startswith(_WIN_JSON_MARKER):
      payload = stripped[len(_WIN_JSON_MARKER) :].strip()
      try:
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
          return parsed
      except ValueError:
        return None
  trimmed = raw.strip()
  if trimmed.startswith("{") and trimmed.endswith("}"):
    try:
      parsed = json.loads(trimmed)
      if isinstance(parsed, dict):
        return parsed
    except ValueError:
      return None
  return None


_CLIXML_STR_RE = re.compile(
    r'<S\s+S="(?:Error|Warning)"[^>]*>(.*?)</S>', re.DOTALL | re.IGNORECASE
)


def _extract_ps_clixml_errors(raw_text: str) -> str:
  """Extracts human-readable error lines from PowerShell `#< CLIXML` stderr."""
  txt = str(raw_text or "").strip()
  if not txt:
    return ""
  if "#< CLIXML" not in txt and "<Objs " not in txt:
    return txt
  segments = _CLIXML_STR_RE.findall(txt)
  if not segments:
    cleaned = re.sub(r"<[^>]+>", " ", txt.replace("#< CLIXML", ""))
    cleaned = html.unescape(cleaned).replace("_x000D__x000A_", "\n")
    return " ".join(cleaned.split())[:800]
  lines: list[str] = []
  seen: set[str] = set()
  for seg in segments:
    dec = html.unescape(seg).replace("_x000D__x000A_", "\n")
    dec = dec.replace("_x000A_", "\n").replace("_x000D_", "\n")
    for raw_ln in dec.splitlines():
      ln = raw_ln.strip()
      if ln and ln not in seen:
        seen.add(ln)
        lines.append(ln)
  joined = "\n".join(lines).strip()
  if (
      "MethodInvocationNotSupportedInConstrainedLanguage" in txt
      or "ConstrainedLanguage" in txt
      or "supported only on core types in this language mode" in joined
  ):
    return ("PowerShell ConstrainedLanguage error: " + (joined or txt)).strip()[
        :1000
    ]
  return (joined or txt)[:1000]


def _resolve_windows_ssh_control_socket(
    cfg: windows_bootstrap.GemCadConfig,
) -> str:
  """Resolves the expanded SSH ControlMaster socket path for `cfg`, if any."""
  if not cfg or not cfg.windows_host:
    return ""
  sock = os.path.expanduser(cfg.ssh_control_socket or "")
  if not sock and hasattr(windows_bootstrap, "default_ssh_socket_for_host"):
    sock = os.path.expanduser(
        windows_bootstrap.default_ssh_socket_for_host(cfg.windows_host)
    )
  return sock


def _run_cae_windows_python_via_uplink(
    cfg: windows_bootstrap.GemCadConfig,
    python_code: str,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any] | None:
  """Runs Windows CAE helper Python directly via Uplink v2 when supported."""
  if not cfg or bool(getattr(cfg, "is_local_windows", False)):
    return None
  if os.environ.get("TEST_TMPDIR") and not (
      os.environ.get("GEMCAD_FORCE_UPLINK_PYTHON_IN_TESTS")
      or os.environ.get("GEMCAD_FORCE_REMOTE_PYTHON_IN_TESTS")
  ):
    return None
  try:
    state = gemcad_uplink.get_active_uplink_state(
        require_connected_client=True, verify_http=True
    )
    if not isinstance(state, Mapping):
      return None
    cinfo = state.get("client_info") or {}
    if not (
        isinstance(cinfo, Mapping)
        and bool(cinfo.get("supports_run_python", False))
        and hasattr(gemcad_uplink, "run_python_via_uplink")
    ):
      return None
    res = gemcad_uplink.run_python_via_uplink(python_code, timeout_s=timeout_s)
    if isinstance(res, dict) and (res.get("available") or res.get("timed_out")):
      res.setdefault("transport", "uplink_python")
      return res
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  return None


def _run_cae_windows_python(
    cfg: windows_bootstrap.GemCadConfig,
    python_code: str,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any] | None:
  """Runs Windows CAE helper Python over Uplink v2 or SSH stdin."""
  uplink_res = _run_cae_windows_python_via_uplink(
      cfg, python_code, timeout_s=timeout_s
  )
  if uplink_res is not None:
    return uplink_res
  if not cfg or bool(getattr(cfg, "is_local_windows", False)):
    return None
  if os.environ.get("TEST_TMPDIR") and not (
      os.environ.get("GEMCAD_FORCE_UPLINK_PYTHON_IN_TESTS")
      or os.environ.get("GEMCAD_FORCE_REMOTE_PYTHON_IN_TESTS")
  ):
    return None
  sock = _resolve_windows_ssh_control_socket(cfg)
  if not sock or not os.path.exists(sock):
    return None
  if not hasattr(windows_bootstrap, "run_remote_windows_python"):
    return None
  eff_cfg = cfg
  if isinstance(cfg, windows_bootstrap.GemCadConfig) and sock != (
      cfg.ssh_control_socket or ""
  ):
    eff_cfg = dataclasses.replace(cfg, ssh_control_socket=sock)
  try:
    rem = windows_bootstrap.run_remote_windows_python(
        eff_cfg, python_code, timeout_s=timeout_s
    )
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  if not isinstance(rem, Mapping):
    return None
  stdout_txt = str(rem.get("stdout") or "")
  stderr_txt = str(rem.get("stderr") or "")
  rc = int(rem.get("returncode", -1))
  if rem.get("timed_out"):
    return {
        "available": False,
        "windows_host": cfg.windows_host,
        "timed_out": True,
        "timeout_s": rem.get("timeout_s") or timeout_s,
        "reason": (
            stderr_txt or f"Windows remote Python timed out after {timeout_s}s."
        ),
        "transport": str(rem.get("transport") or "ssh_python"),
    }
  if "GEMCAD_NO_PYTHON" in stdout_txt:
    return None
  if rc < 0 or rem.get("uplink_v2_no_outbound_ssh"):
    return {
        "available": False,
        "windows_host": cfg.windows_host,
        "reason": stderr_txt or "windows_remote_python_unavailable",
        "transport": str(rem.get("transport") or "ssh_python"),
    }
  if (
      rc == 255
      and _WIN_JSON_MARKER not in stdout_txt
      and "Traceback" not in stderr_txt
  ):
    return None
  return {
      "available": True,
      "windows_host": cfg.windows_host,
      "returncode": rc,
      "stdout": stdout_txt,
      "stderr": stderr_txt,
      "transport": str(rem.get("transport") or "ssh_python"),
  }


def _has_active_windows_uplink() -> bool:
  """Returns True if an outbound Uplink v2 Windows client is currently connected."""
  try:
    state = gemcad_uplink.get_active_uplink_state(
        require_connected_client=True, verify_http=True
    )
    if not isinstance(state, Mapping):
      return False
    cinfo = state.get("client_info") or {}
    return isinstance(cinfo, Mapping) and bool(
        cinfo.get("supports_run_powershell", False)
    )
  except Exception:  # pylint: disable=broad-exception-caught
    return False


_MAX_BIM_INLINE_STAGE_BYTES = 8 * 1024 * 1024


def _run_windows_bim_python(
    cfg: windows_bootstrap.GemCadConfig,
    python_code: str,
    *,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
  """Runs a rendered Python BIM export script on local or paired Windows."""
  is_local_win = bool(getattr(cfg, "is_local_windows", False))
  if is_local_win:
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not _is_stripped_python_env_var(k)
    }
    clean_env["PYTHONNOUSERSITE"] = "1"
    clean_env["PYTHONSAFEPATH"] = "1"
    clean_env["PYTHONUTF8"] = "1"
    try:
      proc = subprocess.run(
          [sys.executable, "-"],
          input=python_code,
          env=clean_env,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          check=False,
          timeout=max(5.0, float(timeout_s)),
      )
      return {
          "available": True,
          "windows_host": cfg.windows_host or "localhost",
          "returncode": proc.returncode,
          "stdout": proc.stdout,
          "stderr": proc.stderr,
      }
    except subprocess.TimeoutExpired as exc:
      timeout_msg, _ = windows_bootstrap.format_subprocess_timeout_error(
          exc,
          label="Local Windows BIM export",
          host=cfg.windows_host or "localhost",
      )
      return {
          "available": False,
          "windows_host": cfg.windows_host or "localhost",
          "timed_out": True,
          "timeout_s": exc.timeout,
          "reason": timeout_msg,
      }
    except (OSError, subprocess.SubprocessError) as exc:
      return {
          "available": False,
          "windows_host": cfg.windows_host or "localhost",
          "reason": str(exc),
      }

  uplink_res = _run_cae_windows_python_via_uplink(
      cfg, python_code, timeout_s=timeout_s
  )
  if uplink_res is not None:
    return uplink_res

  if not cfg.windows_host:
    return {"available": False, "reason": "no_windows_host_configured"}
  try:
    ssh_host = transport_backends.validate_ssh_host(cfg.windows_host)
  except ValueError as exc:
    return {"available": False, "reason": "invalid_host", "error": str(exc)}

  sock = _resolve_windows_ssh_control_socket(cfg)
  if not sock or not os.path.exists(sock):
    return {
        "available": False,
        "reason": "ssh_control_socket_missing",
        "windows_host": ssh_host,
        "socket": sock,
    }

  cmd = [
      "ssh",
      "-F",
      "/dev/null",
      "-S",
      sock,
      "-o",
      "ControlMaster=no",
      "-o",
      "BatchMode=yes",
      "-o",
      "ConnectTimeout=3",
      "--",
      ssh_host,
      "python",
      "-",
  ]
  try:
    proc = subprocess.run(
        cmd,
        input=python_code,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
        timeout=max(5.0, float(timeout_s)),
    )
    return {
        "available": True,
        "windows_host": cfg.windows_host,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }
  except subprocess.TimeoutExpired as exc:
    timeout_msg, _ = windows_bootstrap.format_subprocess_timeout_error(
        exc,
        label="Windows SSH BIM export",
        host=cfg.windows_host,
    )
    return {
        "available": False,
        "windows_host": cfg.windows_host,
        "timed_out": True,
        "timeout_s": exc.timeout,
        "reason": timeout_msg,
    }
  except (OSError, subprocess.SubprocessError) as exc:
    return {
        "available": False,
        "windows_host": cfg.windows_host,
        "reason": str(exc),
    }


_WIN_SOLVER_DISCOVERY_SPECS: dict[
    str, tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]
] = {
    "ansys_mechanical": (
        "Env:AWP_ROOT*",
        (
            r"ansys\bin\winx64\MAPDL.exe",
            r"ansys\bin\winx64\ansys[0-9]*.exe",
        ),
        (
            r"C:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\MAPDL.exe",
            r"C:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\ansys[0-9]*.exe",
            r"D:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\MAPDL.exe",
            r"D:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\ansys[0-9]*.exe",
            r"C:\Program Files\ANSYS Inc\*\ansys\bin\winx64\ansys*.exe",
        ),
        (
            "mapdl",
            "ansys262",
            "ansys261",
            "ansys252",
            "ansys251",
            "ansys242",
            "ansys241",
            "ansys",
        ),
    ),
    "ansys_workbench": (
        "Env:AWP_ROOT*",
        (r"Framework\bin\Win64\RunWB2.exe",),
        (
            r"C:\Program Files\ANSYS Inc\v*\Framework\bin\Win64\RunWB2.exe",
            r"D:\Program Files\ANSYS Inc\v*\Framework\bin\Win64\RunWB2.exe",
        ),
        ("RunWB2",),
    ),
    "ansys_fluent": (
        "Env:AWP_ROOT*",
        (r"fluent\ntbin\win64\fluent.exe",),
        (
            r"C:\Program Files\ANSYS Inc\v*\fluent\ntbin\win64\fluent.exe",
            r"D:\Program Files\ANSYS Inc\v*\fluent\ntbin\win64\fluent.exe",
        ),
        ("fluent",),
    ),
    "simulia_abaqus": (
        "",
        (),
        (
            r"C:\SIMULIA\Commands\abq*.bat",
            r"C:\SIMULIA\Commands\abaqus.bat",
            r"D:\SIMULIA\Commands\abq*.bat",
            r"D:\SIMULIA\Commands\abaqus.bat",
            (
                r"C:\Program Files\Dassault"
                r" Systemes\SimulationServices\*\win_b64\code\bin\ABQLauncher.exe"
            ),
        ),
        ("abaqus", "abq2025", "abq2024", "abq2023", "abq2022"),
    ),
    "simcenter_floefd": (
        "",
        (),
        (
            r"C:\Program Files\Siemens\Simcenter*\FloEFD*\*\bin\efdsolver.exe",
            r"C:\Program Files\Siemens\Simcenter*\FloEFD*\bin\efdsolver.exe",
            (
                r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow"
                r" Simulation\binCFW\efdsolver.exe"
            ),
            r"C:\Program Files\Mentor Graphics\FloEFD*\bin\efdsolver.exe",
            r"C:\Program Files\*\FloEFD*\*\bin\efdsolver.exe",
            r"C:\Program Files\*\FloEFD*\bin\efdsolver.exe",
            r"D:\Program Files\Siemens\Simcenter*\FloEFD*\*\bin\efdsolver.exe",
            r"D:\Program Files\Siemens\Simcenter*\FloEFD*\bin\efdsolver.exe",
            (
                r"D:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow"
                r" Simulation\binCFW\efdsolver.exe"
            ),
            r"D:\Program Files\*\FloEFD*\*\bin\efdsolver.exe",
            r"D:\Program Files\*\FloEFD*\bin\efdsolver.exe",
        ),
        ("efdsolver", "submit_floefd", "floefd"),
    ),
    "comsol": (
        "",
        (),
        (
            (
                r"C:\Program"
                r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsolbatch.exe"
            ),
            (
                r"C:\Program"
                r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsol.exe"
            ),
            (
                r"D:\Program"
                r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsolbatch.exe"
            ),
            (
                r"D:\Program"
                r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsol.exe"
            ),
        ),
        ("comsolbatch", "comsol"),
    ),
    "matlab": (
        "",
        (),
        (
            r"C:\Program Files\MATLAB\R*\bin\matlab.exe",
            r"D:\Program Files\MATLAB\R*\bin\matlab.exe",
        ),
        ("matlab",),
    ),
    "rhino": (
        "",
        (),
        (
            r"C:\Program Files\Rhino *\System\Rhino.exe",
            r"D:\Program Files\Rhino *\System\Rhino.exe",
        ),
        ("Rhino", "rhino"),
    ),
    "keyshot": (
        "",
        (),
        (
            r"C:\Program Files\KeyShot*\bin\keyshot.exe",
            r"C:\Program Files\KeyShot*\bin\keyshot_headless.exe",
            r"D:\Program Files\KeyShot*\bin\keyshot.exe",
            r"D:\Program Files\KeyShot*\bin\keyshot_headless.exe",
        ),
        ("keyshot", "keyshot_headless"),
    ),
}


def _build_windows_solver_discovery_ps(solver_key: str) -> str:
  """Returns a ConstrainedLanguage-safe PowerShell snippet setting `$exe`."""
  spec = _WIN_SOLVER_DISCOVERY_SPECS.get(solver_key)
  if spec is None:
    return "$exe='';"
  env_glob, env_rels, path_pats, cmd_names = spec
  return script_loader.render_powershell_template(
      "cae_solver_discovery.ps1",
      {
          "__ENV_GLOB__": _ps_single_quote(env_glob),
          "__ENV_REL_PATHS__": ",".join(_ps_single_quote(p) for p in env_rels),
          "__PATH_PATTERNS__": ",".join(_ps_single_quote(p) for p in path_pats),
          "__CMD_NAMES__": ",".join(_ps_single_quote(c) for c in cmd_names),
      },
      subdir="remote_scripts",
      anchor_file=__file__,
  )

_POWERSHELL_UTF8_OUTPUT_PREAMBLE = (
    "try { [Console]::OutputEncoding ="
    " [System.Text.UTF8Encoding]::new($false) } catch {}\n"
)


def _run_remote_windows_powershell(
    cfg: windows_bootstrap.GemCadConfig,
    ps_command: str,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
  """Runs a PowerShell snippet on the local or paired Windows host (bounded)."""
  is_local_win = bool(getattr(cfg, "is_local_windows", False))
  tmp_ps1_path = ""
  if is_local_win:
    try:
      with tempfile.NamedTemporaryFile(
          mode="w",
          suffix=".ps1",
          prefix="gemcad_cae_",
          encoding="utf-8-sig",
          delete=False,
      ) as tmp_ps1:
        tmp_ps1_path = tmp_ps1.name
        tmp_ps1.write(_POWERSHELL_UTF8_OUTPUT_PREAMBLE + ps_command)
    except OSError as exc:
      if tmp_ps1_path:
        try:
          os.unlink(tmp_ps1_path)
        except OSError:
          # Best-effort cleanup if writing the temp PowerShell script failed.
          pass
      return {
          "available": False,
          "windows_host": cfg.windows_host or "localhost",
          "reason": str(exc),
      }
    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        tmp_ps1_path,
    ]
  else:
    encoded_ps = base64.b64encode(ps_command.encode("utf-16-le")).decode(
        "ascii"
    )
    sock = _resolve_windows_ssh_control_socket(cfg)
    if not cfg.windows_host or not sock or not os.path.exists(sock):
      uplink_res = gemcad_uplink.run_powershell_via_uplink(
          ps_command, timeout_s=timeout_s
      )
      if uplink_res is not None:
        return uplink_res
      if not cfg.windows_host:
        return {"available": False, "reason": "no_windows_host_configured"}
      return {
          "available": False,
          "reason": "ssh_control_socket_missing",
          "windows_host": cfg.windows_host,
          "socket": sock,
      }
    try:
      ssh_host = transport_backends.validate_ssh_host(cfg.windows_host)
    except ValueError as exc:
      return {"available": False, "reason": "invalid_host", "error": str(exc)}
    cmd = [
        "ssh",
        "-F",
        "/dev/null",
        "-S",
        sock,
        "-o",
        "ControlMaster=no",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=3",
        "--",
        ssh_host,
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        encoded_ps,
    ]
  creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
  try:
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
        timeout=max(1.0, float(timeout_s)),
    )
    stderr_txt = proc.stderr
    if (
        not is_local_win
        and proc.returncode == 0
        and not (proc.stdout or "").strip()
        and not (stderr_txt or "").strip()
        and len(ps_command.encode("utf-16-le")) * 4 // 3 > 7500
    ):
      stderr_txt = (
          "Remote SSH PowerShell returned rc=0 with empty output; "
          "`-EncodedCommand` likely exceeded Windows cmd.exe's 8,191-character "
          "command-line limit."
      )
    return {
        "available": True,
        "windows_host": (
            cfg.windows_host or ("localhost" if is_local_win else "")
        ),
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": stderr_txt,
    }
  except subprocess.TimeoutExpired as exc:
    timeout_msg, _ = windows_bootstrap.format_subprocess_timeout_error(
        exc,
        label="Windows remote PowerShell command",
        host=cfg.windows_host or ("localhost" if is_local_win else ""),
    )
    return {
        "available": False,
        "windows_host": (
            cfg.windows_host or ("localhost" if is_local_win else "")
        ),
        "timed_out": True,
        "timeout_s": exc.timeout,
        "reason": timeout_msg,
    }
  except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
    return {
        "available": False,
        "windows_host": (
            cfg.windows_host or ("localhost" if is_local_win else "")
        ),
        "reason": str(exc),
    }
  finally:
    if tmp_ps1_path:
      try:
        os.unlink(tmp_ps1_path)
      except OSError:
        # Best-effort cleanup of temp PowerShell script file.
        pass


def _parse_workbench_log(text: str) -> dict[str, Any]:
  """Extracts real completion/error summary from Ansys Workbench (`RunWB2`) log."""
  errors = re.findall(
      r"(?:^|\n).*(?:Exception|Traceback|Error\s*:).*", text, re.IGNORECASE
  )
  completed = bool(
      re.search(
          r"journal\s+completed|finished\s+executing|exit\s+code\s*[:=]\s*0",
          text,
          re.IGNORECASE,
      )
  )
  out: dict[str, Any] = {
      "completed": completed,
      "error_count": len(errors),
  }
  if errors:
    out["errors_sample"] = [e.strip() for e in errors[:5]]
  return out


def _parse_mapdl_output(text: str) -> dict[str, Any]:
  """Extracts real convergence, stress, and displacement metrics from MAPDL log."""
  normal_exit = bool(
      re.search(
          r"NORMAL\s+EXIT|FINISH\s+SOLUTION|SOLUTION\s+IS\s+DONE",
          text,
          re.IGNORECASE,
      )
  )
  errors = re.findall(r"\*{3}\s*ERROR\s*\*{3}.*", text)
  warnings = re.findall(r"\*{3}\s*WARNING\s*\*{3}.*", text)
  seqv_match = re.search(
      r"(?:MAX(?:IMUM)?\s+SEQV|SEQV\s+MAX|VON\s+MISES[^\n]*?)\s*[=:]\s*"
      r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
      text,
      re.IGNORECASE,
  )
  usum_match = re.search(
      r"(?:MAX(?:IMUM)?\s+USUM|USUM\s+MAX|MAX\s+DISPLACEMENT[^\n]*?)\s*[=:]\s*"
      r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
      text,
      re.IGNORECASE,
  )
  parsed: dict[str, Any] = {
      "normal_exit": normal_exit,
      "error_count": len(errors),
      "warning_count": len(warnings),
  }
  if seqv_match:
    parsed["max_von_mises_seqv"] = float(seqv_match.group(1))
  if usum_match:
    parsed["max_displacement_usum"] = float(usum_match.group(1))
  if errors:
    parsed["errors_sample"] = errors[:5]
  return parsed


def _parse_fluent_transcript(text: str) -> dict[str, Any]:
  """Extracts real iteration & residual convergence metrics from Fluent log."""
  converged = bool(
      re.search(r"solution\s+is\s+converged", text, re.IGNORECASE)
  )
  iter_lines = re.findall(
      r"^\s*(\d+)\s+([0-9.eE+-]+)\s+([0-9.eE+-]+)\s+([0-9.eE+-]+)",
      text,
      re.MULTILINE,
  )
  parsed: dict[str, Any] = {
      "converged": converged,
      "recorded_iterations": len(iter_lines),
  }
  if iter_lines:
    last_iter, r_cont, r_x, r_y = iter_lines[-1]
    parsed["last_iteration"] = int(last_iter)
    parsed["final_residuals"] = {
        "continuity": float(r_cont),
        "x_velocity": float(r_x),
        "y_velocity": float(r_y),
    }
  return parsed


def _parse_abaqus_status_file(sta_text: str) -> dict[str, Any]:
  """Parses real SIMULIA Abaqus `.sta` completion and increment summary."""
  completed = "THE ANALYSIS HAS COMPLETED SUCCESSFULLY" in sta_text.upper()
  aborted = "THE ANALYSIS HAS NOT BEEN COMPLETED" in sta_text.upper()
  inc_rows = re.findall(r"^\s*(\d+)\s+(\d+)\s+(\d+)", sta_text, re.MULTILINE)
  return {
      "completed_successfully": completed,
      "aborted": aborted,
      "increment_count": len(inc_rows),
      "last_step_increment": (
          {"step": int(inc_rows[-1][0]), "increment": int(inc_rows[-1][1])}
          if inc_rows
          else None
      ),
  }


def _kelvin_or_c_to_c(val: float, unit: str = "") -> float:
  """Normalizes FloEFD temperature goals to Celsius, honoring explicit units."""
  norm_unit = re.sub(r"[\s°]+", "", (unit or "").strip()).lower()
  if norm_unit in ("k", "kelvin", "degk"):
    return round(val - 273.15, 3)
  if norm_unit in ("c", "degc", "celsius"):
    return round(val, 3)
  return round(val - 273.15, 3) if val > 200.0 else round(val, 3)


def _parse_floefd_info_json(info_data: Mapping[str, Any]) -> dict[str, Any]:
  """Parses real FloEFD / SOLIDWORKS Flow Simulation `<run>.info.json` data."""
  out: dict[str, Any] = {}
  if "finished" in info_data:
    out["finished"] = bool(info_data.get("finished"))
    out["converged"] = bool(info_data.get("finished"))

  mesh = info_data.get("mesh")
  if isinstance(mesh, Mapping):
    for key in ("cells_total", "cells_fluid", "cells_solid"):
      if mesh.get(key) is not None:
        try:
          out[key] = int(mesh[key])
        except (TypeError, ValueError):
          pass

  telemetry = info_data.get("telemetry")
  if isinstance(telemetry, Mapping) and telemetry.get("iteration") is not None:
    try:
      out["iterations"] = int(telemetry["iteration"])
    except (TypeError, ValueError):
      pass

  raw_goals = info_data.get("goals")
  if isinstance(raw_goals, list):
    goals_summary: list[dict[str, Any]] = []
    solid_max_vals: list[float] = []
    fluid_max_vals: list[float] = []
    p_in_vals: list[float] = []
    p_out_vals: list[float] = []
    dp_direct: float | None = None
    for item in raw_goals:
      if not isinstance(item, Mapping) or not item.get("name"):
        continue
      g_name = str(item["name"])
      g_unit = str(item.get("unit") or "")
      raw_val = item.get("value")
      if raw_val is None:
        continue
      try:
        g_val = float(raw_val)
      except (TypeError, ValueError):
        continue
      g_rec: dict[str, Any] = {"name": g_name, "value": g_val, "unit": g_unit}
      for bound_k in ("min_value", "max_value"):
        if item.get(bound_k) is not None:
          try:
            g_rec[bound_k] = float(item[bound_k])
          except (TypeError, ValueError):
            pass
      goals_summary.append(g_rec)
      low = g_name.lower()
      if "temp" in low and "solid" in low and ("max" in low or "die" in low):
        solid_max_vals.append(_kelvin_or_c_to_c(g_val, g_unit))
      elif "temp" in low and "fluid" in low and "max" in low:
        fluid_max_vals.append(_kelvin_or_c_to_c(g_val, g_unit))
      elif "pressure drop" in low or "delta p" in low:
        dp_direct = g_val
      elif "pressure" in low and "inlet" in low:
        p_in_vals.append(g_val)
      elif "pressure" in low and "outlet" in low:
        p_out_vals.append(g_val)
    if goals_summary:
      out["goals"] = goals_summary
    if solid_max_vals:
      out["max_solid_temp"] = max(solid_max_vals)
    if fluid_max_vals:
      out["max_fluid_temp"] = max(fluid_max_vals)
    if dp_direct is not None:
      out["pressure_drop"] = round(dp_direct, 4)
    elif p_in_vals and p_out_vals and p_in_vals[0] > p_out_vals[0]:
      out["pressure_drop"] = round(p_in_vals[0] - p_out_vals[0], 4)
      out["pressure_drop_kpa"] = round(
          (p_in_vals[0] - p_out_vals[0]) / 1000.0, 4
      )
  return out


def _parse_floefd_log(
    log_text: str,
    info_json_data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Extracts real thermal/pressure summary from Simcenter FloEFD logs & info.json."""
  oom_killed = bool(_CAE_OOM_KILLED_RE.search(log_text or ""))
  converged = bool(
      re.search(
          r"calculation\s+(?:has\s+)?finished|goals?\s+converged",
          log_text,
          re.IGNORECASE,
      )
  )
  max_solid = re.search(
      r"max(?:imum)?\s+solid\s+temp(?:erature)?[^\n=:]*[=:]\s*"
      r"([-+]?\d+(?:\.\d+)?)",
      log_text,
      re.IGNORECASE,
  )
  max_fluid = re.search(
      r"max(?:imum)?\s+fluid\s+temp(?:erature)?[^\n=:]*[=:]\s*"
      r"([-+]?\d+(?:\.\d+)?)",
      log_text,
      re.IGNORECASE,
  )
  dp_match = re.search(
      r"pressure\s+drop[^\n=:]*[=:]\s*([-+]?\d+(?:\.\d+)?)",
      log_text,
      re.IGNORECASE,
  )
  out: dict[str, Any] = {"converged": converged}
  if max_solid:
    out["max_solid_temp"] = float(max_solid.group(1))
  if max_fluid:
    out["max_fluid_temp"] = float(max_fluid.group(1))
  if dp_match:
    out["pressure_drop"] = float(dp_match.group(1))

  if isinstance(info_json_data, Mapping) and info_json_data:
    info_parsed = _parse_floefd_info_json(info_json_data)
    for k, v in info_parsed.items():
      if k == "converged":
        out["converged"] = bool(out["converged"] or v)
      else:
        out[k] = v

  if oom_killed:
    out["oom_killed"] = True
    out["converged"] = False
  return out


def _floefd_xmlconfig_remediation(raw_input: str) -> str:
  """Returns actionable guidance when a FloEFD `.xmlconfig` file is missing."""
  return (
      "Simcenter FloEFD batch solver requires a `.xmlconfig` file (got"
      f" {raw_input!r}). In FloEFD, export one via 'Flow Analysis > Solve >"
      " Command-Line Run Export' and pass the `.xmlconfig` path (or its parent"
      " project folder). Note: `.fld` files are solved results, not batch"
      " inputs. If you are modeling in SOLIDWORKS with Flow Simulation"
      " installed, use `sw_run_cosmos_fea(study_type='fluid')` directly on your"
      " `.SLDPRT`/`.SLDASM` instead."
  )


def _resolve_floefd_local_input(input_path: str) -> tuple[str, str, str]:
  """Resolves a local FloEFD `.xmlconfig`, project dir, or `.fld` sibling.

  Args:
    input_path: Path to a FloEFD `.xmlconfig`, project dir, or `.fld` file.

  Returns:
    `(resolved_xmlconfig_path, resolution_note, error_message)`.
  """
  expanded = os.path.abspath(os.path.expanduser(input_path))
  if not os.path.exists(expanded):
    return "", "", f"Required input file not found: {input_path!r}"
  if os.path.isdir(expanded):
    matches = sorted(
        (str(p) for p in pathlib.Path(expanded).rglob("*.xmlconfig")),
        key=lambda p: (len(pathlib.Path(p).parts), p),
    )
    if matches:
      return (
          matches[0],
          f"Auto-discovered `.xmlconfig` in directory: {matches[0]}",
          "",
      )
    return "", "", _floefd_xmlconfig_remediation(input_path)

  low = expanded.lower()
  if low.endswith(".xmlconfig"):
    return expanded, "", ""

  if low.endswith(".fld"):
    parent = pathlib.Path(expanded).parent
    siblings = sorted(str(p) for p in parent.glob("*.xmlconfig"))
    if siblings:
      return (
          siblings[0],
          f"Resolved `.fld` input to sibling `.xmlconfig`: {siblings[0]}",
          "",
      )
    return "", "", _floefd_xmlconfig_remediation(input_path)

  return expanded, "", ""


def _build_floefd_local_command(
    bin_path: str,
    xmlconfig_path: str,
    cores: int,
    extra_tokens: Sequence[str],
) -> list[str]:
  """Builds real Simcenter FloEFD 2506 (`efdsolver` / `run-FloEFD.sh` / `submit_floefd`) CLI args."""
  is_continue = False
  remaining: list[str] = []
  for tok in extra_tokens:
    if tok.lower() in ("--continue", "/continue"):
      is_continue = True
    else:
      remaining.append(tok)

  base_name = os.path.basename(bin_path).lower()
  if base_name.startswith("submit_floefd"):
    cmd = [bin_path, xmlconfig_path, str(cores)]
    if is_continue:
      cmd.append("--continue")
    cmd.extend(remaining)
    return cmd

  mode_flags = ["/s", "/continue"] if is_continue else ["/m", "/s"]
  return [
      bin_path,
      *mode_flags,
      f"/processors:{cores}",
      f"/config:{xmlconfig_path}",
      *remaining,
  ]


def _find_newest_floefd_info_json(
    search_dirs: Sequence[str],
    *,
    min_mtime_s: float | None = None,
) -> tuple[str, dict[str, Any] | None]:
  """Finds and loads the newest FloEFD `*.info.json` summary in `search_dirs`."""
  candidates: list[pathlib.Path] = []
  seen: set[str] = set()
  for d in search_dirs:
    if not d or not os.path.isdir(d):
      continue
    for p in pathlib.Path(d).rglob("*.info.json"):
      sp = str(p)
      if sp not in seen and p.is_file():
        seen.add(sp)
        try:
          if min_mtime_s is not None and p.stat().st_mtime < min_mtime_s:
            continue
        except OSError:
          continue
        candidates.append(p)
  if not candidates:
    return "", None
  newest = max(candidates, key=lambda p: p.stat().st_mtime)
  try:
    loaded = json.loads(newest.read_text(encoding="utf-8", errors="replace"))
    if isinstance(loaded, dict):
      return str(newest), loaded
  except (OSError, ValueError):
    pass
  return str(newest), None


def _build_ps_write_text_file(
    path_var: str, text_payload: str, *, append: bool = False
) -> str:
  """Emits BOM-free PowerShell to write a literal text payload to `path_var`.

  Windows PowerShell 5.1 writes a 3-byte UTF-8 BOM (`0xEF 0xBB 0xBF`) whenever
  `Set-Content -Encoding UTF8` or `Add-Content -Encoding UTF8` is used, which
  breaks native CAE parsers (Fluent `.jou`, MAPDL `.inp`, Abaqus `.inp`,
  MATLAB `.m`) on line 1. ASCII payloads use `-Encoding ASCII` (zero BOM and
  Constrained Language Mode safe), while non-ASCII payloads use BOM-free
  `UTF8Encoding($false)` with a CLM-safe fallback.

  Args:
    path_var: PowerShell variable expression holding the destination file path.
    text_payload: Text content to stage or append on the Windows host.
    append: Whether to append to an existing file instead of overwriting.

  Returns:
    PowerShell statement string writing `text_payload` without a UTF-8 BOM.
  """
  cmdlet = "Add-Content" if append else "Set-Content"
  payload = text_payload.lstrip("\ufeff") if not append else text_payload
  quoted_val = _ps_single_quote(payload)
  if payload.isascii():
    return (
        f"{cmdlet} -LiteralPath {path_var} -Value {quoted_val}"
        " -NoNewline -Encoding ASCII;"
    )
  io_method = "AppendAllText" if append else "WriteAllText"
  return (
      f"try {{ [System.IO.File]::{io_method}({path_var}, {quoted_val},"
      " (New-Object System.Text.UTF8Encoding $false)) } catch {"
      f" {cmdlet} -LiteralPath {path_var} -Value {quoted_val}"
      " -NoNewline -Encoding UTF8 };"
  )


def _build_ps_write_text_var(path_var: str, value_var: str) -> str:
  """Emits BOM-free PowerShell to write a PS string variable to `path_var`."""
  return (
      f"if ({value_var} -match '^[\\x00-\\x7F]*$') {{"
      f" Set-Content -LiteralPath {path_var} -Value {value_var} -NoNewline"
      " -Encoding ASCII; } else {"
      f" try {{ [System.IO.File]::WriteAllText({path_var}, {value_var},"
      " (New-Object System.Text.UTF8Encoding $false)) } catch {"
      f" Set-Content -LiteralPath {path_var} -Value {value_var} -NoNewline"
      " -Encoding UTF8 } };"
  )


def _extract_cae_error_snippet(
    stderr_text: str, stdout_text: str, log_text: str
) -> str:
  """Returns the most informative non-empty diagnostic line from CAE logs."""
  decoded_stderr = _extract_ps_clixml_errors(stderr_text)
  for block in (decoded_stderr, log_text, stdout_text):
    if not block:
      continue
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    for ln in lines:
      low = ln.lower()
      if any(
          tok in low
          for tok in (
              "error",
              "fatal",
              "exception",
              "traceback",
              "abort",
              "fail",
          )
      ):
        return ln[:200]
    if lines:
      return lines[-1][:200]
  return ""


def _classify_cae_solver_failure(
    solver_key: str,
    stdout_text: str,
    stderr_text: str,
    log_text: str = "",
    *,
    returncode: int | None = None,
) -> dict[str, Any]:
  """Classifies non-zero CAE solver failures such as FlexLM/DSLS license denials."""
  combined = "\n".join(
      part for part in (stderr_text, stdout_text, log_text) if part
  )
  match = _CAE_LICENSE_DENIED_RE.search(combined)
  if match:
    matched_snippet = match.group(0).strip()[:160]
    provisioning = PROVISIONING_LINKS.get(solver_key, "")
    prov_note = f" Provisioning: {provisioning}." if provisioning else ""
    if solver_key in ("matlab", "simulink", "matlab_simulink"):
      remediation = (
          f"`{solver_key}` failed to check out a license"
          f" ({matched_snippet[:120]}). Do not retry without updating"
          " licensing; verify MLM license reachability via"
          " `cae_solvers_entitlement_audit` (`27000@license-server.local` /"
          " `license-server.local`), ensure Corp VPN"
          " (`vpn_tunnel connect license-network --dns=LOCALDNS`), or point"
          " `MLM_LICENSE_FILE` / a user-owned"
          " `~/.matlab/<release>_licenses/network.lic` to the license server"
          f" (avoid `sudo`).{prov_note}"
      )
    else:
      remediation = (
          f"`{solver_key}` failed to check out a license"
          f" ({matched_snippet[:120]}). Do not retry with different CPU"
          " counts; verify license server reachability/entitlement via"
          " `cae_solvers_entitlement_audit` or fall back to"
          f" `calculix_gmsh_run_fea`.{prov_note}"
      )
    return {
        "error_code": "license_unavailable",
        "error": (
            f"{solver_key} failed to check out a license ({matched_snippet})."
        ),
        "retryable": False,
        "license_error_detected": True,
        "license_error_match": matched_snippet,
        "remediation": remediation,
    }
  if _CAE_OOM_KILLED_RE.search(combined):
    return {
        "error_code": "out_of_memory",
        "error": (
            f"{solver_key} was killed by out-of-memory (ExitCode 137 / Killed)."
        ),
        "retryable": False,
        "oom_killed": True,
        "remediation": (
            f"`{solver_key}` ran out of memory during meshing or solving."
            " Coarsen the computational mesh (solid refinement and local mesh"
            " settings) or dispatch to a higher-RAM node before retrying."
        ),
    }
  if returncode is not None and returncode != 0:
    snippet = _extract_cae_error_snippet(stderr_text, stdout_text, log_text)
    msg = (
        f"{solver_key} exited with returncode {returncode}: {snippet}"
        if snippet
        else f"{solver_key} exited with returncode {returncode}."
    )
    low_comb = combined.lower()
    if _is_powershell_error_text(low_comb):
      err_code = "powershell_error"
    else:
      err_code = "solver_nonzero_exit"
    return {"error_code": err_code, "error": msg}
  return {}


def _is_powershell_error_text(text_low: str) -> bool:
  """Returns True if lowercased text indicates a PowerShell parser or CLM error."""
  return (
      "parsererror" in text_low
      or "missing closing '}'" in text_low
      or "constrainedlanguage" in text_low
      or "supported only on core types" in text_low
      or "only core types are supported in this language mode" in text_low
  )


CAE_STRUCTURED_ERROR_CODES: frozenset[str] = frozenset({
    "cae_tool_error",
    "dispatch_parse_error",
    "floefd_xmlconfig_missing",
    "input_file_not_found",
    "invalid_arguments",
    "job_not_found",
    "license_unavailable",
    "local_command_timeout",
    "out_of_memory",
    "powershell_error",
    "solver_nonzero_exit",
    "staging_failed",
    "subprocess_error",
    "venv_parse_error",
    "windows_command_timeout",
})


def _decode_subprocess_output_tail(
    raw: bytes | str | None, *, limit: int = 1000
) -> str:
  """Safely extracts the bounded UTF-8 tail from `TimeoutExpired` streams."""
  if not raw or limit <= 0:
    return ""
  if isinstance(raw, bytes):
    # Pre-slice bounded UTF-8 bytes so huge streams do not decode full output.
    text = raw[-(limit * 4) :].decode("utf-8", errors="replace")
  else:
    text = str(raw)
  return text[-limit:]


def _local_cae_subprocess_error_payload(
    exc: Exception,
    *,
    cmd: Sequence[str],
    cwd: str = "",
    timeout_s: float = 0.0,
    error_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds structured local CAE subprocess error or timeout payloads."""
  payload: dict[str, Any] = {
      "status": "error",
      "strict_real_solve": STRICT_REAL_SOLVE,
      **(dict(error_fields) if error_fields else {}),
      "command": list(cmd),
      "error": str(exc),
  }
  subject_val = str(
      payload.get("solver") or payload.get("tool") or "cae"
  ).strip()
  if isinstance(exc, subprocess.TimeoutExpired):
    if cwd and not payload.get("run_dir"):
      payload["run_dir"] = cwd
    eff_to = getattr(exc, "timeout", None)
    eff_timeout_s = float(eff_to) if eff_to is not None else float(timeout_s)
    payload["timed_out"] = True
    payload["timeout_s"] = eff_timeout_s
    payload["error_code"] = "local_command_timeout"
    stdout_tail = _decode_subprocess_output_tail(
        getattr(exc, "stdout", None), limit=2000
    )
    stderr_tail = _decode_subprocess_output_tail(
        getattr(exc, "stderr", None), limit=1000
    )
    if stdout_tail:
      payload["stdout_tail"] = stdout_tail
    if stderr_tail:
      payload["stderr_tail"] = stderr_tail
    corp_lic_hint = (
        " or `ssh_agent` for FlexNet/VpnTunnel stalls"
        if not corp_overlay.is_external_mode()
        else " and VPN/license network connectivity"
    )
    payload["remediation"] = (
        f"Local `{subject_val}` batch command timed out after"
        f" {eff_timeout_s}s. Check `stdout_tail`/`stderr_tail` (and license"
        " server reachability via"
        " `cae_solvers_entitlement_audit(probe_license_servers=True)`"
        f"{corp_lic_hint}), simplify the batch deck, or retry with a higher"
        " `timeout_s`."
    )
  else:
    payload["error_code"] = (
        "input_file_not_found"
        if isinstance(exc, FileNotFoundError)
        else "subprocess_error"
    )
    payload["remediation"] = (
        f"Verify the local `{subject_val}` executable path and command"
        " arguments, then retry."
    )
  return payload


def _infer_cae_error_code(payload: Mapping[str, Any]) -> str:
  """Infers a bounded structural `error_code` for a failed CAE tool payload."""
  existing = str(payload.get("error_code") or "").strip().lower()
  if existing:
    return existing
  if bool(payload.get("timed_out")):
    return "windows_command_timeout"
  if bool(payload.get("license_error_detected")):
    return "license_unavailable"
  parsed_metrics = payload.get("parsed_metrics")
  if bool(payload.get("oom_killed")) or (
      isinstance(parsed_metrics, Mapping)
      and bool(parsed_metrics.get("oom_killed"))
  ):
    return "out_of_memory"
  err_low = str(payload.get("error") or "").strip().lower()
  stderr_low = str(payload.get("stderr_tail") or "").strip().lower()
  combined_low = f"{err_low}\n{stderr_low}"
  if _is_powershell_error_text(combined_low):
    return "powershell_error"
  if (
      "failed to parse windows job status" in err_low
      or "failed to return structured output" in err_low
  ):
    return "dispatch_parse_error"
  if (
      "failed to stage windows cae input" in err_low
      or "exceeds 2 mib inline staging" in err_low
  ):
    return "staging_failed"
  if "xmlconfig" in err_low and "floefd" in err_low:
    return "floefd_xmlconfig_missing"
  if "unknown async cae job_id" in err_low:
    return "job_not_found"
  if (
      "cad venv" in err_low
      or "rhino3dm failed to read" in err_low
      or "ifcopenshell" in err_low
  ):
    return "venv_parse_error"
  if "not found" in err_low:
    return "input_file_not_found"
  if (
      err_low.startswith("unsupported ")
      or err_low.startswith("provide ")
      or "batch requires " in err_low
      or "requires an existing" in err_low
      or "is not provided by caebimidadapter" in err_low
  ):
    return "invalid_arguments"
  rc_val = payload.get("returncode")
  if isinstance(rc_val, int) and rc_val != 0:
    return "solver_nonzero_exit"
  if payload.get("command") and err_low:
    return "subprocess_error"
  return "cae_tool_error"


def _attach_cae_error_code(payload: dict[str, Any]) -> None:
  """Ensures `status == 'error'` CAE payloads always set a bounded `error_code`."""
  if str(payload.get("status") or "").strip().lower() != "error":
    return
  if not str(payload.get("error_code") or "").strip():
    payload["error_code"] = _infer_cae_error_code(payload)


_IFC_COMMENT_OR_STRING_RE = re.compile(r"'(?:''|[^'])*'|/\*.*?\*/", re.DOTALL)
_IFC_QUOTED_STRING_RE = re.compile(r"'(?:''|[^'])*'")
_IFC_DATA_SECTION_RE = re.compile(
    r"\bDATA\s*;(.*?)\bENDSEC\s*;", re.IGNORECASE | re.DOTALL
)
_IFC_FILE_SCHEMA_RE = re.compile(
    r"FILE_SCHEMA\s*\(\s*\(\s*'((?:''|[^'])+)'", re.IGNORECASE
)
_IFC_FILE_NAME_RE = re.compile(
    r"FILE_NAME\s*\(\s*'((?:''|[^'])*)'", re.IGNORECASE
)
_IFC_SPATIAL_DECL_RE = re.compile(
    r"#\d+\s*=\s*(IFCPROJECT|IFCBUILDING|IFCBUILDINGSTOREY)\s*\(",
    re.IGNORECASE,
)
_IFC_ENTITY_TYPE_RE = re.compile(r"#\d+\s*=\s*(IFC[A-Z0-9_]+)\s*\(", re.I)

_IFC_SPATIAL_ENTITY_TYPES: frozenset[str] = frozenset({
    "IFCPROJECT",
    "IFCSITE",
    "IFCBUILDING",
    "IFCBUILDINGSTOREY",
    "IFCSPACE",
    "IFCFACILITY",
    "IFCFACILITYPART",
    "IFCBRIDGE",
    "IFCBRIDGEPART",
    "IFCROAD",
    "IFCROADPART",
    "IFCRAILWAY",
    "IFCRAILWAYPART",
    "IFCMARINEFACILITY",
    "IFCALIGNMENT",
})
_IFC_ELEMENT_ENTITY_TYPES: frozenset[str] = frozenset({
    "IFCWALL",
    "IFCWALLSTANDARDCASE",
    "IFCWALLELEMENTEDCASE",
    "IFCSLAB",
    "IFCSLABSTANDARDCASE",
    "IFCROOF",
    "IFCCOLUMN",
    "IFCCOLUMNSTANDARDCASE",
    "IFCBEAM",
    "IFCBEAMSTANDARDCASE",
    "IFCDOOR",
    "IFCDOORSTANDARDCASE",
    "IFCWINDOW",
    "IFCWINDOWSTANDARDCASE",
    "IFCSTAIR",
    "IFCSTAIRFLIGHT",
    "IFCRAMP",
    "IFCRAMPFLIGHT",
    "IFCRAILING",
    "IFCCURTAINWALL",
    "IFCPLATE",
    "IFCMEMBER",
    "IFCFOOTING",
    "IFCPILE",
    "IFCCOVERING",
    "IFCFURNISHINGELEMENT",
    "IFCFURNITURE",
    "IFCBUILDINGELEMENTPROXY",
    "IFCDUCTSEGMENT",
    "IFCDUCTFITTING",
    "IFCDUCTSILENCER",
    "IFCPIPESEGMENT",
    "IFCPIPEFITTING",
    "IFCVALVE",
    "IFCPUMP",
    "IFCFAN",
    "IFCCHILLER",
    "IFCBOILER",
    "IFCCOIL",
    "IFCAIRTERMINAL",
    "IFCAIRTERMINALBOX",
    "IFCAIRTOAIRHEATRECOVERY",
    "IFCUNITARYEQUIPMENT",
    "IFCHEATEXCHANGER",
    "IFCCOOLINGTOWER",
    "IFCEVAPORATIVECOOLER",
    "IFCHUMIDIFIER",
    "IFCCABLECARRIERSEGMENT",
    "IFCCABLECARRIERFITTING",
    "IFCCABLESEGMENT",
    "IFCCABLEFITTING",
    "IFCELECTRICDISTRIBUTIONBOARD",
    "IFCTRANSFORMER",
    "IFCJUNCTIONBOX",
    "IFCLIGHTFIXTURE",
    "IFCOUTLET",
    "IFCSWITCHINGDEVICE",
    "IFCPROTECTIVEDEVICE",
    "IFCELECTRICGENERATOR",
    "IFCELECTRICMOTOR",
    "IFCSENSOR",
    "IFCACTUATOR",
    "IFCALARM",
    "IFCFIRESUPPRESSIONTERMINAL",
    "IFCSANITARYTERMINAL",
    "IFCDISTRIBUTIONCONTROLELEMENT",
    "IFCDISTRIBUTIONFLOWELEMENT",
    "IFCFLOWTERMINAL",
    "IFCFLOWSEGMENT",
    "IFCFLOWFITTING",
    "IFCFLOWCONTROLLER",
    "IFCFLOWMOVINGDEVICE",
    "IFCFLOWSTORAGEDEVICE",
    "IFCFLOWTREATMENTDEVICE",
    "IFCDISCRETEACCESSORY",
    "IFCMECHANICALFASTENER",
    "IFCREINFORCINGBAR",
    "IFCREINFORCINGMESH",
    "IFCPAVEMENT",
    "IFCCOURSE",
    "IFCTRACKELEMENT",
    "IFCGEOGRAPHICELEMENT",
    "IFCCIVILELEMENT",
})
_IFC_TRACKED_ENTITY_TYPES: frozenset[str] = (
    _IFC_SPATIAL_ENTITY_TYPES | _IFC_ELEMENT_ENTITY_TYPES
)
_NAVISWORKS_HEADER_RE = re.compile(
    r"#LcUStream-(?P<version>\S+)(?:\s+[^\r\n]*)?"
)
_NAVISWORKS_SCHEMA_RE = re.compile(r"\bnavisworks:(\d+)\b", re.IGNORECASE)
_NAVISWORKS_CHUNK_RE = re.compile(r"\blichunk-(\d+)\b", re.IGNORECASE)
_NAVISWORKS_COMP_RE = re.compile(r"\b(lizlib|zlib|lzo|lz4)\b", re.IGNORECASE)


def _strip_step_comments(raw: str) -> str:
  """Removes ISO-10303-21 block comments while preserving string literals."""
  return _IFC_COMMENT_OR_STRING_RE.sub(
      lambda m: m.group(0) if m.group(0).startswith("'") else " ", raw
  )


def _mask_step_strings(raw: str) -> str:
  """Replaces STEP single-quoted literals with same-length spaces for scanning."""
  return _IFC_QUOTED_STRING_RE.sub(lambda m: " " * len(m.group(0)), raw)


def _split_step_args(args_str: str) -> list[str]:
  """Splits top-level STEP entity arguments while respecting quotes & parens."""
  args: list[str] = []
  buf: list[str] = []
  in_quote = False
  depth = 0
  idx = 0
  length = len(args_str)
  while idx < length:
    ch = args_str[idx]
    if in_quote:
      buf.append(ch)
      if ch == "'":
        if idx + 1 < length and args_str[idx + 1] == "'":
          buf.append("'")
          idx += 2
          continue
        in_quote = False
    else:
      if ch == "'":
        in_quote = True
        buf.append(ch)
      elif ch == "(":
        depth += 1
        buf.append(ch)
      elif ch == ")":
        depth = max(0, depth - 1)
        buf.append(ch)
      elif ch == "," and depth == 0:
        args.append("".join(buf).strip())
        buf = []
      else:
        buf.append(ch)
    idx += 1
  if buf or args:
    args.append("".join(buf).strip())
  return args


def _extract_balanced_step_args(text: str, open_paren_end: int) -> str:
  """Extracts STEP argument substring from after `(` to its matching `)`."""
  in_quote = False
  depth = 1
  idx = open_paren_end
  length = len(text)
  while idx < length:
    ch = text[idx]
    if in_quote:
      if ch == "'":
        if idx + 1 < length and text[idx + 1] == "'":
          idx += 2
          continue
        in_quote = False
    else:
      if ch == "'":
        in_quote = True
      elif ch == "(":
        depth += 1
      elif ch == ")":
        depth -= 1
        if depth == 0:
          return text[open_paren_end:idx]
    idx += 1
  return text[open_paren_end:]


def _unquote_step_string(token: str) -> str:
  """Unquotes an ISO-10303-21 single-quoted string token (unescaping `''`)."""
  s = token.strip()
  if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
    return s[1:-1].replace("''", "'")
  return ""


def _parse_navisworks_header(header: bytes) -> dict[str, Any]:
  """Parses Navisworks `#LcUStream-` binary stream container metadata."""
  text = header.decode("ascii", errors="replace")
  first_line = text.splitlines()[0].strip() if text else ""
  ver_m = _NAVISWORKS_HEADER_RE.search(first_line)
  chunk_m = _NAVISWORKS_CHUNK_RE.search(text)
  schema_m = _NAVISWORKS_SCHEMA_RE.search(text)
  comp_m = _NAVISWORKS_COMP_RE.search(text)
  return {
      "stream_version": ver_m.group("version") if ver_m else "",
      "chunk_format": f"lichunk-{chunk_m.group(1)}" if chunk_m else "",
      "navisworks_schema": (
          f"navisworks:{schema_m.group(1)}" if schema_m else ""
      ),
      "compression": comp_m.group(1).lower() if comp_m else "",
      "header_line": first_line[:160],
  }


def _parse_ifc_text_metadata(ifc_path: pathlib.Path) -> dict[str, Any]:
  """Deterministically inspects an ISO-16739 IFC STEP file header & entities."""
  raw = _strip_step_comments(
      ifc_path.read_text(encoding="utf-8", errors="replace")
  )
  masked = _mask_step_strings(raw)
  schema_m = _IFC_FILE_SCHEMA_RE.search(raw)
  name_m = _IFC_FILE_NAME_RE.search(raw)
  data_m = _IFC_DATA_SECTION_RE.search(masked)
  if data_m:
    raw_data = raw[data_m.start(1) : data_m.end(1)]
    masked_data = masked[data_m.start(1) : data_m.end(1)]
  else:
    raw_data = raw
    masked_data = masked

  counts: dict[str, int] = {}
  total_data_entities = 0
  element_count = 0
  for match in _IFC_ENTITY_TYPE_RE.finditer(masked_data):
    total_data_entities += 1
    etype = match.group(1).upper()
    if etype in _IFC_TRACKED_ENTITY_TYPES:
      counts[etype] = counts.get(etype, 0) + 1
    if etype in _IFC_ELEMENT_ENTITY_TYPES:
      element_count += 1

  projects: list[str] = []
  buildings: list[str] = []
  storeys: list[dict[str, Any]] = []
  for row_m in _IFC_SPATIAL_DECL_RE.finditer(masked_data):
    etype = row_m.group(1).upper()
    raw_args = _extract_balanced_step_args(raw_data, row_m.end())
    args = _split_step_args(raw_args)
    name_val = _unquote_step_string(args[2]) if len(args) > 2 else ""
    if etype == "IFCPROJECT":
      projects.append(name_val)
    elif etype == "IFCBUILDING":
      buildings.append(name_val)
    elif etype == "IFCBUILDINGSTOREY":
      elev_val: float | None = None
      if len(args) > 9 and args[9] not in ("", "$", "*"):
        try:
          elev_val = float(args[9])
        except ValueError:
          elev_val = None
      storeys.append({"name": name_val, "elevation": elev_val})

  return {
      "parser": "iso10303_ifc_step_text",
      "ifc_schema": schema_m.group(1).replace("''", "'") if schema_m else "",
      "file_name_header": name_m.group(1).replace("''", "'") if name_m else "",
      "project_name": projects[0] if projects else "",
      "building_name": buildings[0] if buildings else "",
      "projects": projects,
      "buildings": buildings,
      "storeys": storeys,
      "storey_count": counts.get("IFCBUILDINGSTOREY", 0),
      "space_count": counts.get("IFCSPACE", 0),
      "element_count": element_count,
      "entity_counts": counts,
      "total_tracked_entities": sum(counts.values()),
      "total_data_entities": total_data_entities,
  }


def _parse_bim360_url(url: str) -> dict[str, Any]:
  """Extracts hub/project/folder metadata from a BIM 360 / ACC / docs.local URL."""
  cleaned = (url or "").strip()
  if not cleaned:
    return {}
  parsed = urllib.parse.urlparse(cleaned)
  path_parts = [p for p in parsed.path.split("/") if p]
  info: dict[str, Any] = {
      "url": cleaned,
      "host": parsed.netloc,
  }
  if not corp_overlay.is_external_mode():
    info["google_gdc_portal"] = "docs.local"
  for idx, seg in enumerate(path_parts):
    low = seg.lower()
    if low == "projects" and idx + 1 < len(path_parts):
      info["project_id"] = path_parts[idx + 1]
    elif low == "hubs" and idx + 1 < len(path_parts):
      info["hub_id"] = path_parts[idx + 1]
    elif low == "folders" and idx + 1 < len(path_parts):
      info["folder_urn"] = urllib.parse.unquote(path_parts[idx + 1])
  qs = urllib.parse.parse_qs(parsed.query)
  if "folderUrn" in qs and qs["folderUrn"]:
    info["folder_urn"] = qs["folderUrn"][0]
  return info


def _resolve_sessions_root(scratch_root_override: str = "") -> str:
  """Resolves scratch workspace outside CitC (isolated under TEST_TMPDIR)."""
  if scratch_root_override:
    os.makedirs(scratch_root_override, exist_ok=True)
    return os.path.abspath(scratch_root_override)
  test_tmpdir = os.environ.get("TEST_TMPDIR", "").strip()
  if test_tmpdir:
    root = os.path.abspath(os.path.join(test_tmpdir, "gemcad_cae_bim_id"))
    os.makedirs(root, exist_ok=True)
    return root
  root = os.path.abspath(
      os.path.join(tempfile.gettempdir(), "gemcad_cae_bim_id_sessions")
  )
  os.makedirs(root, exist_ok=True)
  return root


class _LocalSubprocessError(Exception):
  """A local solver subprocess launch, execution, or decoding failure."""

  def __init__(self, payload: dict[str, Any]) -> None:
    super().__init__(str(payload.get("error") or ""))
    self.payload = payload


class CaeBimIdStatefulSession:
  """Per-conversation stateful session for Enterprise CAE, BIM & ID tools."""

  def __init__(
      self,
      *,
      scratch_dir: str,
      config_path: str = "",
  ) -> None:
    self._scratch_dir = scratch_dir
    os.makedirs(self._scratch_dir, exist_ok=True)
    self._config_path = config_path
    self._windows_jobs: dict[str, dict[str, Any]] = {}

  def _load_cfg(self) -> windows_bootstrap.GemCadConfig:
    return windows_bootstrap.load_gemcad_config(
        self._config_path, allow_benchmark_autodetect=False
    )

  def _job_manifest_path(self, job_id: str) -> pathlib.Path:
    raw = (job_id or "").strip()
    safe = _SAFE_ID_RE.sub("_", raw) or "job"
    if len(safe) > 120:
      digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
      safe = f"{safe[:80]}_{digest}"
    return pathlib.Path(self._scratch_dir) / f"win_job_{safe}.json"

  def _save_job_record(self, job_id: str, record: Mapping[str, Any]) -> None:
    rec = dict(record)
    self._windows_jobs[job_id] = rec
    try:
      self._job_manifest_path(job_id).write_text(
          json.dumps(rec, indent=2), encoding="utf-8"
      )
    except OSError:
      pass

  def _load_job_record(self, job_id: str) -> dict[str, Any] | None:
    """Loads persisted Windows async CAE job metadata by `job_id`, or `None`."""
    if job_id in self._windows_jobs:
      return dict(self._windows_jobs[job_id])
    manifest = self._job_manifest_path(job_id)
    if manifest.is_file():
      try:
        parsed = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
          self._windows_jobs[job_id] = parsed
          return dict(parsed)
      except (OSError, ValueError):
        return None
    return None

  def _resolve_execution_target(
      self,
      run_on: str,
      input_path: str,
      solver_key: str,
  ) -> tuple[str, windows_bootstrap.GemCadConfig]:
    """Resolves whether to run on `'windows'` or `'local'` and returns cfg."""
    cfg = self._load_cfg()
    norm_run_on = (run_on or "auto").strip().lower()
    if norm_run_on == "windows":
      return "windows", cfg
    if norm_run_on == "local":
      return "local", cfg
    if _is_windows_path(input_path):
      return "windows", cfg
    if not _find_local_binary(solver_key) and (
        bool(getattr(cfg, "is_local_windows", False))
        or bool(cfg.windows_host)
        or _has_active_windows_uplink()
    ):
      return "windows", cfg
    return "local", cfg

  def _windows_bridge_unavailable_response(
      self,
      *,
      solver_key: str,
      cfg: windows_bootstrap.GemCadConfig,
      rem: Mapping[str, Any],
      analysis_type: str = "",
      input_path: str = "",
  ) -> dict[str, Any]:
    """Builds a structured strict-real-solve response for bridge/timeout errors."""
    reason = str(rem.get("reason") or "windows_bridge_unavailable")
    reason_low = reason.lower()
    host_label = str(rem.get("windows_host") or cfg.windows_host or "")
    is_timeout = (
        bool(rem.get("timed_out"))
        or reason == "uplink_http_504"
        or reason_low.endswith("_timed_out")
        or "timed out" in reason_low
        or "timeout" in reason_low
    )
    if is_timeout:
      resp: dict[str, Any] = {
          "status": "error",
          "error_code": "windows_command_timeout",
          "timed_out": True,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "execution_host": "windows",
          "windows_host": host_label,
          "reason": reason,
          "retryable_with_async": True,
          "error": (
              f"Remote Windows command for `{solver_key}` timed out on paired"
              f" host `{host_label or 'windows'}` ({reason}); the Windows host"
              " is reachable via Uplink, and strict real-solve mode refuses"
              " synthetic results."
          ),
          "remediation": (
              "Do not retry the exact same command repeatedly at the same"
              " timeout. Check whether a previous synchronous CAE command is"
              " still occupying the Windows Uplink/PowerShell channel, pass a"
              " larger `timeout_s`, or launch with `async_mode=True` and poll"
              " via `action='status'`."
          ),
      }
      if rem.get("timeout_s") is not None:
        resp["timeout_s"] = rem["timeout_s"]
      if rem.get("stdout"):
        resp["stdout_tail"] = str(rem["stdout"])[-2000:]
      if rem.get("stderr"):
        resp["stderr_tail"] = str(rem["stderr"])[-1000:]
      if analysis_type:
        resp["analysis_type"] = analysis_type
      if input_path:
        resp["input_path"] = input_path
      return resp

    status = (
        "needs_ssh_reconnect"
        if reason == "ssh_control_socket_missing"
        else "unavailable"
    )
    if status == "needs_ssh_reconnect":
      remediation = (
          "Run `gemcad-connect` in Windows PowerShell or Command Prompt (or"
          " call `gemcad_setup()`) to connect your Windows host, then retry"
          f" `{solver_key}` with `run_on='windows'`."
      )
    else:
      remediation = PROVISIONING_LINKS.get(solver_key, "")
    resp: dict[str, Any] = {
        "status": status,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "solver": solver_key,
        "execution_host": "windows",
        "windows_host": host_label,
        "reason": reason,
        "error": (
            f"Paired Windows host is not reachable for `{solver_key}`"
            f" ({reason}); strict real-solve mode refuses synthetic results."
        ),
        "remediation": remediation,
    }
    if analysis_type:
      resp["analysis_type"] = analysis_type
    if input_path:
      resp["input_path"] = input_path
    if solver_key.startswith("ansys_"):
      resp["license_server"] = "1055@license-server.local/license-server.local/license-server.local"
    elif solver_key == "rhino" and not remediation:
      resp["remediation"] = PROVISIONING_LINKS.get("rhino_grasshopper", "")
    return resp

  @classmethod
  def _extract_gemcad_result_json(cls, text: str) -> Any:
    """Extracts the last `GEMCAD_RESULT_JSON:<json>` payload from stdout."""
    for line in reversed((text or "").splitlines()):
      if line.startswith("GEMCAD_RESULT_JSON:"):
        raw_val = line[len("GEMCAD_RESULT_JSON:") :].strip()
        try:
          return json.loads(raw_val)
        except ValueError:
          return raw_val
    return None

  def _extract_matlab_structured_result(
      self, payload: Mapping[str, Any]
  ) -> Any:
    """Extracts `GEMCAD_RESULT_JSON` across stdout and MATLAB log tails."""
    return self._extract_gemcad_result_json(
        "\n".join(
            part
            for part in (
                str(payload.get("stdout_tail") or ""),
                str(payload.get("log_tail") or ""),
                str(payload.get("output_log_tail") or ""),
            )
            if part
        )
    )

  def _run_local_subprocess(
      self,
      cmd: Sequence[str],
      cwd: str,
      timeout_s: float,
      **error_fields: Any,
  ) -> tuple[subprocess.CompletedProcess[str], float]:
    """Runs a local solver subprocess and returns `(proc, wall_time_s)`.

    Args:
      cmd: Command argv sequence passed to `subprocess.run`.
      cwd: Working directory for the subprocess.
      timeout_s: Timeout in seconds (clamped to >= 1.0).
      **error_fields: Solver/tool fields merged into failure payloads.

    Returns:
      Tuple `(completed_process, wall_time_s)`.

    Raises:
      _LocalSubprocessError: Launching, running, or decoding output failed.
    """
    t0 = time.monotonic()
    raw_timeout_s = float(timeout_s)
    eff_timeout_s = (
        max(1.0, raw_timeout_s) if math.isfinite(raw_timeout_s) else 300.0
    )
    try:
      proc = subprocess.run(
          cmd,
          cwd=cwd,
          stdin=subprocess.DEVNULL,
          check=False,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=eff_timeout_s,
      )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
      raise _LocalSubprocessError(
          _local_cae_subprocess_error_payload(
              exc,
              cmd=cmd,
              cwd=cwd,
              timeout_s=eff_timeout_s,
              error_fields=error_fields,
          )
      ) from exc
    return proc, round(time.monotonic() - t0, 3)

  def _dispatch_cae_action(
      self,
      action: str,
      job_id: str,
      solver_key: str,
      timeout_s: float,
      *,
      applied_force_n: Any = None,
      yield_strength_mpa: float | None = None,
      attach_matlab_structured_result: bool = False,
  ) -> dict[str, Any] | None:
    """Handles `'status'`/`'cancel'` or rejects invalid `action`.

    Args:
      action: Requested action (`'run'`, `'status'`, or `'cancel'`).
      job_id: Async job identifier for polling or cancellation.
      solver_key: Canonical solver identifier.
      timeout_s: Remote polling timeout in seconds.
      applied_force_n: Optional applied load vector for `fea_trust`.
      yield_strength_mpa: Optional material yield strength (`None` skips
        safety-factor checks in `fea_trust`).
      attach_matlab_structured_result: Whether to populate `structured_result`
        from status/cancel output tails when absent.

    Returns:
      Status/cancel/error response dict, or `None` when `action` is `'run'`.
    """
    norm_action = (action or "run").strip().lower()
    if norm_action in ("status", "cancel"):
      out_poll = self._poll_or_cancel_windows_cae_job(
          action=norm_action,
          job_id=job_id,
          solver_key=solver_key,
          timeout_s=timeout_s,
          applied_force_n=applied_force_n,
          yield_strength_mpa=yield_strength_mpa,
      )
      if (
          attach_matlab_structured_result
          and "structured_result" not in out_poll
      ):
        out_poll["structured_result"] = self._extract_matlab_structured_result(
            out_poll
        )
      return out_poll
    if norm_action != "run":
      return {
          "status": "error",
          "error": (
              f"Unsupported action {action!r}; expected 'run', 'status', or"
              " 'cancel'."
          ),
      }
    return None

  def _parse_cae_solver_log(
      self, solver_key: str, log_text: str
  ) -> dict[str, Any]:
    """Dispatches solver log text to the matching real-metric parser."""
    if solver_key == "ansys_mechanical":
      return _parse_mapdl_output(log_text)
    if solver_key == "ansys_fluent":
      return _parse_fluent_transcript(log_text)
    if solver_key == "ansys_workbench":
      return _parse_workbench_log(log_text)
    if solver_key == "simulia_abaqus":
      return _parse_abaqus_status_file(log_text)
    if solver_key == "matlab":
      structured = self._extract_gemcad_result_json(log_text)
      return {"structured_result": structured} if structured is not None else {}
    if solver_key in ("comsol", "rhino", "keyshot", "revit", "navisworks"):
      return {}
    return _parse_floefd_log(log_text)

  def _poll_or_cancel_windows_cae_job(
      self,
      *,
      action: str,
      job_id: str,
      solver_key: str,
      timeout_s: float = 30.0,
      applied_force_n: Any = None,
      yield_strength_mpa: float | None = None,
  ) -> dict[str, Any]:
    """Polls status or cancels a previously launched async Windows CAE job."""
    clean_id = (job_id or "").strip()
    if not clean_id:
      return {
          "status": "error",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "error": f"Provide `job_id` when `action={action!r}`.",
      }
    rec = self._load_job_record(clean_id)
    if rec is None:
      return {
          "status": "error",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "job_id": clean_id,
          "error": f"Unknown async CAE job_id: {clean_id!r}",
      }
    cfg = self._load_cfg()
    rec_solver_key = str(rec.get("solver") or solver_key)
    pid = int(rec.get("pid") or 0)
    win_run_dir = str(rec.get("run_dir") or "")
    win_out_log = str(rec.get("output_log") or "")
    win_stdout_log = str(rec.get("stdout_log") or "")
    win_stderr_log = str(rec.get("stderr_log") or "")

    if action == "cancel":
      started_epoch_s = float(rec.get("started_epoch_s") or 0.0)
      raw_cleanup = rec.get("cleanup_paths") or []
      cleanup_paths = (
          [str(p) for p in raw_cleanup if str(p or "").strip()]
          if isinstance(raw_cleanup, (list, tuple))
          else []
      )
      cancel_py = script_loader.render_python_script(
          "cae_cancel_job.py",
          config={
              "pid": pid,
              "run_dir": win_run_dir,
              "started_epoch_s": started_epoch_s,
              "cleanup_paths": cleanup_paths,
              "marker": _WIN_JSON_MARKER,
          },
          subdir="remote_scripts",
          anchor_file=__file__,
          preamble_sources=(
              script_loader.load_script_source(
                  "win32_process_enum.py",
                  subdir="remote_scripts",
                  anchor_file=__file__,
              ),
          ),
      )
      rem = _run_cae_windows_python(
          cfg, cancel_py, timeout_s=min(30.0, max(5.0, float(timeout_s)))
      )
      if rem is None:
        if started_epoch_s > 0:
          c_age_s = max(0, int(time.time() - started_epoch_s))
          cancel_dt_expr = f"(Get-Date) - (New-TimeSpan -Seconds {c_age_s})"
        else:
          cancel_dt_expr = "Get-Date"
        cleanup_ps_expr = (
            "@(" + ", ".join(_ps_single_quote(p) for p in cleanup_paths) + ")"
        )
        ps_cancel = script_loader.render_powershell_template(
            "cae_cancel_job.ps1",
            {
                "__PID__": str(pid),
                "__RUN_DIR__": _ps_single_quote(win_run_dir),
                "__HAS_START__": "$true" if started_epoch_s > 0 else "$false",
                "__JOB_DT_EXPR__": cancel_dt_expr,
                "__CLEANUP_PATHS_EXPR__": cleanup_ps_expr,
                "__WIN_JSON_MARKER__": _ps_single_quote(_WIN_JSON_MARKER),
            },
            subdir="remote_scripts",
            anchor_file=__file__,
        )
        rem = _run_remote_windows_powershell(
            cfg, ps_cancel, timeout_s=min(30.0, max(5.0, float(timeout_s)))
        )
      if not rem.get("available") or rem.get("timed_out"):
        return self._windows_bridge_unavailable_response(
            solver_key=rec_solver_key, cfg=cfg, rem=rem
        )
      parsed_ps = _extract_marked_json(str(rem.get("stdout") or "")) or {}
      raw_cleaned = parsed_ps.get("cleaned_paths") or []
      cleaned_paths = (
          [str(raw_cleaned)]
          if isinstance(raw_cleaned, str)
          else [str(p) for p in raw_cleaned]
      )
      cancel_resp: dict[str, Any] = {
          "status": "cancelled",
          "ok": True,
          "user_requested_cancel": True,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": rec_solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "job_id": clean_id,
          "pid": pid,
          "stopped": bool(parsed_ps.get("stopped", False)),
          "process_tree_killed": bool(
              parsed_ps.get("process_tree_killed", False)
          ),
          "run_dir": win_run_dir,
      }
      if cleaned_paths:
        cancel_resp["cleaned_paths"] = cleaned_paths
      return cancel_resp

    started_epoch_s = float(rec.get("started_epoch_s") or 0.0)
    win_started_epoch_s = float(rec.get("windows_started_epoch_s") or 0.0)
    elapsed_s = (
        max(0.0, time.time() - started_epoch_s) if started_epoch_s > 0 else 0.0
    )
    expected_out_path = str(rec.get("expected_output_path") or "")
    rec_output_dir = str(rec.get("output_dir") or "")
    rec_export_fmt = str(rec.get("export_format") or "")
    rec_output_base_name = str(rec.get("output_base_name") or "")
    rec_input_path = str(rec.get("input_path") or "")
    poll_py = script_loader.render_python_script(
        "cae_poll_job.py",
        config={
            "pid": pid,
            "run_dir": win_run_dir,
            "out_log": win_out_log,
            "stdout_log": win_stdout_log,
            "stderr_log": win_stderr_log,
            "solver_key": rec_solver_key,
            "expected_output_path": expected_out_path,
            "output_dir": rec_output_dir,
            "export_format": rec_export_fmt,
            "output_base_name": rec_output_base_name,
            "input_path": rec_input_path,
            "started_epoch_s": started_epoch_s,
            "windows_started_epoch_s": win_started_epoch_s,
            "elapsed_s": elapsed_s,
            "marker": _WIN_JSON_MARKER,
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        preamble_sources=(
            script_loader.load_script_source(
                "win32_process_enum.py",
                subdir="remote_scripts",
                anchor_file=__file__,
            ),
        ),
    )
    rem = _run_cae_windows_python(
        cfg, poll_py, timeout_s=min(30.0, max(5.0, float(timeout_s)))
    )
    if rem is None:
      if started_epoch_s > 0:
        age_s = max(2, int(time.time() - started_epoch_s) + 2)
        min_dt_expr = f"(Get-Date) - (New-TimeSpan -Seconds {age_s})"
        job_dt_expr = (
            "(Get-Date) - (New-TimeSpan -Seconds"
            f" {max(0, int(time.time() - started_epoch_s))})"
        )
      else:
        min_dt_expr = "Get-Date -Date '1970-01-01'"
        job_dt_expr = "Get-Date"
      ps_status = script_loader.render_powershell_template(
          "cae_poll_job.ps1",
          {
              "__PID__": str(pid),
              "__RUN_DIR__": _ps_single_quote(win_run_dir),
              "__OUT_LOG__": _ps_single_quote(win_out_log),
              "__STDOUT_LOG__": _ps_single_quote(win_stdout_log),
              "__STDERR_LOG__": _ps_single_quote(win_stderr_log),
              "__SOLVER_KEY__": _ps_single_quote(rec_solver_key),
              "__EXPECTED_OUTPUT_PATH__": _ps_single_quote(expected_out_path),
              "__OUTPUT_DIR__": _ps_single_quote(rec_output_dir),
              "__EXPORT_FORMAT__": _ps_single_quote(rec_export_fmt),
              "__OUTPUT_BASE_NAME__": _ps_single_quote(rec_output_base_name),
              "__INPUT_PATH__": _ps_single_quote(rec_input_path),
              "__HAS_START__": "$true" if started_epoch_s > 0 else "$false",
              "__JOB_DT_EXPR__": job_dt_expr,
              "__MIN_DT_EXPR__": min_dt_expr,
              "__WIN_JSON_MARKER__": _ps_single_quote(_WIN_JSON_MARKER),
          },
          subdir="remote_scripts",
          anchor_file=__file__,
      )
      rem = _run_remote_windows_powershell(
          cfg, ps_status, timeout_s=min(30.0, max(5.0, float(timeout_s)))
      )
    if not rem.get("available") or rem.get("timed_out"):
      return self._windows_bridge_unavailable_response(
          solver_key=rec_solver_key, cfg=cfg, rem=rem
      )
    parsed_ps = _extract_marked_json(str(rem.get("stdout") or ""))
    if parsed_ps is None:
      clean_err = _extract_ps_clixml_errors(str(rem.get("stderr") or ""))
      err_resp: dict[str, Any] = {
          "status": "error",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": rec_solver_key,
          "execution_host": "windows",
          "job_id": clean_id,
          "error": (
              "Failed to parse Windows job status response"
              + (f": {clean_err}" if clean_err else ".")
          ),
          "stdout_tail": str(rem.get("stdout") or "")[-1000:],
          "stderr_tail": (clean_err or str(rem.get("stderr") or ""))[-1000:],
      }
      _attach_cae_error_code(err_resp)
      return err_resp
    is_running = bool(parsed_ps.get("running", False))
    raw_rc = parsed_ps.get("returncode")
    exit_code: int | None = None
    if raw_rc is not None and not isinstance(raw_rc, bool):
      try:
        exit_code = int(raw_rc)
      except (TypeError, ValueError):
        exit_code = None
    log_text = str(parsed_ps.get("log_text") or "")
    stdout_tail = str(parsed_ps.get("stdout_tail") or "")
    stderr_tail = str(parsed_ps.get("stderr_tail") or "")
    combined_streams = "\n".join(
        part for part in (log_text, stdout_tail, stderr_tail) if part
    )
    bim_export_result: dict[str, Any] = {}
    if rec_solver_key == "simcenter_floefd":
      info_json_data: dict[str, Any] | None = None
      info_json_text = str(parsed_ps.get("info_json_text") or "").strip()
      if info_json_text:
        try:
          loaded_ij = json.loads(info_json_text)
          if isinstance(loaded_ij, dict):
            info_json_data = loaded_ij
        except ValueError:
          info_json_data = None
      parsed_metrics = _parse_floefd_log(
          combined_streams, info_json_data=info_json_data
      )
    elif rec_solver_key in ("revit", "navisworks"):
      raw_info = parsed_ps.get("info_json_text")
      if isinstance(raw_info, Mapping) and "value" in raw_info:
        raw_info = raw_info.get("value")
      info_json_text = str(raw_info or "").strip()
      if info_json_text:
        try:
          loaded_bim = json.loads(info_json_text)
          if isinstance(loaded_bim, dict):
            bim_export_result = loaded_bim
        except ValueError:
          bim_export_result = {}
      parsed_metrics = {}
    else:
      metric_source = log_text or (stdout_tail + "\n" + stderr_tail)
      parsed_metrics = self._parse_cae_solver_log(rec_solver_key, metric_source)
    raw_arts = parsed_ps.get("artifacts") or []
    artifacts = (
        [str(raw_arts)]
        if isinstance(raw_arts, str)
        else [str(a) for a in raw_arts]
    )

    verified_out_path = str(parsed_ps.get("verified_output_path") or "").strip()
    raw_vsize = parsed_ps.get("verified_output_size_bytes")
    try:
      verified_out_size = int(raw_vsize) if raw_vsize is not None else 0
    except (TypeError, ValueError):
      verified_out_size = 0

    bim_out_path = str(
        bim_export_result.get("output_path") or verified_out_path
    ).strip()
    raw_bim_sz = bim_export_result.get("size_bytes")
    if raw_bim_sz is not None:
      try:
        bim_out_size = int(raw_bim_sz)
      except (TypeError, ValueError):
        bim_out_size = 0
    else:
      bim_out_size = verified_out_size
    if bim_out_size <= 0 and verified_out_size > 0:
      bim_out_size = verified_out_size

    failure_meta: dict[str, Any] = {}
    bim_verification_err = ""
    if is_running:
      final_status = "running"
    else:
      failed = False
      if rec_solver_key == "simulia_abaqus" and parsed_metrics.get("aborted"):
        failed = True
      elif (
          rec_solver_key == "ansys_mechanical"
          and int(parsed_metrics.get("error_count", 0)) > 0
          and not parsed_metrics.get("normal_exit")
      ):
        failed = True
      elif rec_solver_key == "simcenter_floefd" and parsed_metrics.get(
          "oom_killed"
      ):
        failed = True
      elif rec_solver_key == "revit":
        revit_ok = (
            bool(bim_export_result.get("ok"))
            and bool(bim_out_path)
            and bim_out_size > 0
        )
        if not revit_ok:
          failed = True
          bim_verification_err = str(
              bim_export_result.get("error")
              or (
                  "Revit export finished without a verified"
                  " `gemcad_bim_export_result.json` and non-empty output file."
              )
          )
      elif rec_solver_key == "navisworks":
        navis_ok = (
            bool(bim_export_result.get("ok"))
            and bool(bim_out_path)
            and bim_out_size > 0
        ) or (bool(verified_out_path) and verified_out_size > 0)
        if not navis_ok:
          failed = True
          bim_verification_err = str(
              bim_export_result.get("error")
              or (
                  "Navisworks FileToolsTaskRunner finished without producing a"
                  " verified non-empty output file."
              )
          )
      failure_meta = _classify_cae_solver_failure(
          rec_solver_key,
          stdout_tail,
          stderr_tail,
          log_text,
          returncode=exit_code,
      )
      if failure_meta or (exit_code is not None and exit_code != 0):
        failed = True
      final_status = "error" if failed else "ok"

    poll_out: dict[str, Any] = {
        "status": final_status,
        "running": is_running,
        "completed": not is_running,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "solver": rec_solver_key,
        "execution_host": "windows",
        "windows_host": rem.get("windows_host", ""),
        "job_id": clean_id,
        "pid": pid,
        "solver_exe": rec.get("solver_exe", ""),
        "run_dir": win_run_dir,
        "output_log": win_out_log,
        "artifacts": artifacts,
        "parsed_metrics": parsed_metrics,
        "log_tail": log_text[-3000:],
        "stdout_tail": stdout_tail[-2000:],
        "stderr_tail": stderr_tail[-1000:],
    }
    if bim_export_result:
      poll_out["bim_export_result"] = bim_export_result
    if rec_solver_key in ("revit", "navisworks"):
      if bim_out_path:
        poll_out["output_path"] = bim_out_path
      if bim_out_size > 0 or bim_export_result.get("size_bytes") is not None:
        poll_out["size_bytes"] = bim_out_size
      if final_status == "error" and (
          bim_export_result.get("error") or bim_verification_err
      ):
        poll_out["error"] = str(
            bim_export_result.get("error") or bim_verification_err
        )
    if exit_code is not None:
      poll_out["returncode"] = exit_code
    if parsed_ps.get("info_json_path"):
      poll_out["info_json_path"] = str(parsed_ps.get("info_json_path"))
    if is_running:
      liveness_out, next_sample = self._compute_cae_running_liveness(
          parsed_ps=parsed_ps,
          prev_sample=(
              rec.get("last_liveness_sample")
              if isinstance(rec.get("last_liveness_sample"), Mapping)
              else None
          ),
          now_epoch_s=time.time(),
      )
      updated_rec = dict(rec)
      updated_rec["last_liveness_sample"] = next_sample
      self._save_job_record(clean_id, updated_rec)
      poll_out["liveness"] = liveness_out
      poll_out["process_working"] = bool(liveness_out.get("process_working"))
    if not is_running:
      eff_app_force = (
          applied_force_n
          if applied_force_n is not None
          else rec.get("applied_force_n")
      )
      eff_yield_mpa = (
          yield_strength_mpa
          if yield_strength_mpa is not None
          else rec.get("yield_strength_mpa")
      )
      self._attach_cae_fea_trust(
          poll_out,
          rec_solver_key,
          log_text=log_text or combined_streams,
          dat_text=str(parsed_ps.get("dat_text") or ""),
          parsed_metrics=parsed_metrics,
          applied_force_n=eff_app_force,
          yield_strength_mpa=eff_yield_mpa,
      )
    if failure_meta:
      poll_out.update(failure_meta)
    _attach_cae_error_code(poll_out)
    return poll_out

  @classmethod
  def _compute_cae_running_liveness(
      cls,
      *,
      parsed_ps: Mapping[str, Any],
      prev_sample: Mapping[str, Any] | None,
      now_epoch_s: float,
      idle_suspected_threshold_s: float = 120.0,
  ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Computes cross-poll CAE solver CPU/I/O/log liveness without auto-killing."""
    raw_act = parsed_ps.get("process_activity")
    act = raw_act if isinstance(raw_act, Mapping) else {}
    avail = bool(act.get("available"))
    cur_cpu = float(act.get("cpu_time_s") or 0.0)
    cur_io = int(act.get("io_total_bytes") or 0)
    proc_cnt = int(act.get("proc_tree_count") or 0)
    cur_log_b = int(parsed_ps.get("log_total_bytes") or 0)
    cur_log_mt = float(parsed_ps.get("log_mtime_epoch") or 0.0)

    cpu_delta_s = 0.0
    io_delta_bytes = 0
    log_delta_bytes = 0
    log_grew = False
    poll_interval_s = 0.0
    last_active_epoch_s = now_epoch_s
    baseline_cpu = cur_cpu
    baseline_io = cur_io
    baseline_cnt = proc_cnt

    if isinstance(prev_sample, Mapping) and prev_sample:
      prev_ts = float(prev_sample.get("sampled_epoch_s") or now_epoch_s)
      poll_interval_s = max(0.0, now_epoch_s - prev_ts)
      prev_last_act = float(prev_sample.get("last_active_epoch_s") or prev_ts)
      prev_log_b = int(prev_sample.get("log_total_bytes") or 0)
      prev_log_mt = float(prev_sample.get("log_mtime_epoch") or 0.0)
      log_delta_bytes = max(0, cur_log_b - prev_log_b)
      log_grew = log_delta_bytes > 0 or cur_log_mt > (prev_log_mt + 0.01)
      made_progress = log_grew
      if avail and bool(prev_sample.get("available")):
        prev_cpu = float(prev_sample.get("cpu_time_s") or 0.0)
        prev_io = int(prev_sample.get("io_total_bytes") or 0)
        base_cpu = float(prev_sample.get("baseline_cpu_s", prev_cpu))
        base_io = int(prev_sample.get("baseline_io_bytes", prev_io))
        base_cnt = int(
            prev_sample.get(
                "baseline_proc_tree_count",
                prev_sample.get("proc_tree_count") or 0,
            )
        )
        cpu_delta_s = max(0.0, cur_cpu - prev_cpu)
        io_delta_bytes = max(0, cur_io - prev_io)
        if (
            abs(cur_cpu - base_cpu) > 0.01
            or cur_io != base_io
            or proc_cnt != base_cnt
        ):
          made_progress = True
        if made_progress:
          baseline_cpu = cur_cpu
          baseline_io = cur_io
          baseline_cnt = proc_cnt
        else:
          baseline_cpu = base_cpu
          baseline_io = base_io
          baseline_cnt = base_cnt
      else:
        # Either Win32 counters were unavailable or this is the first poll
        # after available transitioned False -> True; establish a fresh
        # baseline instead of flagging idle_suspected immediately.
        made_progress = True
      last_active_epoch_s = now_epoch_s if made_progress else prev_last_act

    idle_streak_s = (
        max(0.0, now_epoch_s - last_active_epoch_s) if avail else 0.0
    )
    if avail and idle_streak_s >= idle_suspected_threshold_s:
      state = "idle_suspected"
    elif avail or log_grew:
      state = "computing"
    else:
      state = "unknown"

    process_working = bool(
        state == "computing"
        and (
            cpu_delta_s > 0.01
            or io_delta_bytes > 0
            or log_grew
            or prev_sample is None
            or idle_streak_s < 15.0
        )
    )
    liveness_out: dict[str, Any] = {
        "state": state,
        "metrics_available": avail,
        "process_working": process_working,
        "poll_interval_s": round(poll_interval_s, 2),
        "cpu_time_s": round(cur_cpu, 3),
        "cpu_delta_s": round(cpu_delta_s, 3),
        "io_total_bytes": cur_io,
        "io_delta_bytes": io_delta_bytes,
        "proc_tree_count": proc_cnt,
        "log_total_bytes": cur_log_b,
        "log_delta_bytes": log_delta_bytes,
        "log_grew": log_grew,
        "idle_streak_s": round(idle_streak_s, 2),
    }
    if state == "idle_suspected":
      liveness_out["advisory"] = (
          "CAE solver tree showed zero CPU, I/O, and log growth for"
          f" {idle_streak_s:.0f}s (process left untouched). Inspect solver"
          " logs or pass `cancel_job_id` if waiting on a license or prompt."
      )
    next_sample = {
        "sampled_epoch_s": round(now_epoch_s, 3),
        "last_active_epoch_s": round(last_active_epoch_s, 3),
        "available": avail,
        "cpu_time_s": round(cur_cpu, 4),
        "io_total_bytes": cur_io,
        "proc_tree_count": proc_cnt,
        "baseline_cpu_s": round(baseline_cpu, 4),
        "baseline_io_bytes": baseline_io,
        "baseline_proc_tree_count": baseline_cnt,
        "log_total_bytes": cur_log_b,
        "log_mtime_epoch": round(cur_log_mt, 3),
    }
    return liveness_out, next_sample

  @classmethod
  def _attach_cae_fea_trust(
      cls,
      out_dict: dict[str, Any],
      solver_key: str,
      *,
      log_text: str,
      dat_text: str = "",
      parsed_metrics: Mapping[str, Any] | None = None,
      applied_force_n: Any = None,
      yield_strength_mpa: float | None = None,
  ) -> None:
    """Attaches symmetric `fea_trust` audit to MAPDL/Abaqus completion dicts."""
    if solver_key == "ansys_mechanical":
      out_dict["fea_trust"] = fea_trust.audit_ansys_mapdl_log(
          log_text,
          parsed_metrics=parsed_metrics,
          applied_force_n=applied_force_n,
          yield_strength_mpa=yield_strength_mpa,
      )
    elif solver_key == "simulia_abaqus":
      out_dict["fea_trust"] = fea_trust.audit_abaqus_log(
          log_text,
          dat_text=dat_text,
          parsed_metrics=parsed_metrics,
          applied_force_n=applied_force_n,
          yield_strength_mpa=yield_strength_mpa,
      )

  def _run_windows_cae_job(
      self,
      *,
      cfg: windows_bootstrap.GemCadConfig,
      solver_key: str,
      job_id: str,
      input_path: str,
      inline_deck_filename: str = "",
      inline_deck_text: str = "",
      output_log_filename: str = "",
      build_args_ps: str = "",
      args_spec: Mapping[str, Any] | None = None,
      use_cmd_wrapper_for_bat: bool = False,
      async_mode: bool = False,
      timeout_s: float = 600.0,
      analysis_type: str = "",
      job_name: str = "",
      applied_force_n: Any = None,
      yield_strength_mpa: float | None = None,
  ) -> dict[str, Any]:
    """Dispatches a real CAE solver job on Windows (sync or async detached)."""
    safe_job_id = (
        _SAFE_ID_RE.sub("_", job_id.strip()) or f"cae_{int(time.time() * 1000)}"
    )

    # If a local Linux file was passed with run_on="windows", stage its text
    # into the Windows run directory (bounded to avoid huge binary blobs in PS).
    staged_filename = ""
    staged_text = ""
    win_input_path = ""
    if input_path.strip():
      if _is_windows_path(input_path):
        win_input_path = input_path.strip()
      else:
        expanded = os.path.expanduser(input_path)
        if not os.path.isfile(expanded):
          return {
              "status": "error",
              "strict_real_solve": STRICT_REAL_SOLVE,
              "solver": solver_key,
              "error": f"Input file not found: {input_path}",
          }
        if os.path.getsize(expanded) > 2 * 1024 * 1024:
          return {
              "status": "error",
              "strict_real_solve": STRICT_REAL_SOLVE,
              "solver": solver_key,
              "error": (
                  f"Local file {input_path!r} exceeds 2 MiB inline staging"
                  " limit; copy it to the Windows host and pass its Windows"
                  " path (e.g. `C:\\Temp\\...`)."
              ),
          }
        staged_filename = os.path.basename(expanded)
        staged_text = pathlib.Path(expanded).read_text(
            encoding="utf-8-sig", errors="replace"
        )

    win_sync_wait_s = _resolve_win_cae_sync_wait_s()
    auto_promote_sync = (
        (not async_mode)
        and win_sync_wait_s > 0.0
        and float(timeout_s) > (win_sync_wait_s + 5.0)
    )
    if async_mode:
      dispatch_timeout_s = min(45.0, max(10.0, float(timeout_s)))
    elif auto_promote_sync:
      dispatch_timeout_s = min(
          max(25.0, win_sync_wait_s + 20.0), max(25.0, float(timeout_s))
      )
    else:
      dispatch_timeout_s = max(20.0, float(timeout_s) + 15.0)

    _truthy = ("1", "true", "yes", "on")
    skip_lic_preflight = (
        str(os.environ.get(license_preflight.GLOBAL_SKIP_ENV_VAR, ""))
        .strip()
        .lower()
        in _truthy
    )
    force_lic_preflight = (
        str(os.environ.get("GEMCAD_FORCE_CAE_LICENSE_PREFLIGHT", ""))
        .strip()
        .lower()
        in _truthy
        or str(os.environ.get(license_preflight.GLOBAL_FORCE_ENV_VAR, ""))
        .strip()
        .lower()
        in _truthy
    )
    run_license_preflight = (not skip_lic_preflight) and (
        not os.environ.get("TEST_TMPDIR") or force_lic_preflight
    )

    # Prefer direct Uplink v2 Python execution (`cae_run_job.py`) when active,
    # avoiding PowerShell `-EncodedCommand` length/AMSI/CLM failure modes.
    rem: dict[str, Any] | None = None
    used_transport = "powershell"
    dispatched_script_bytes = 0
    t0 = time.monotonic()
    if args_spec is not None:
      disc_spec = _WIN_SOLVER_DISCOVERY_SPECS.get(solver_key)
      disc_cfg: dict[str, Any] = {}
      if disc_spec is not None:
        env_glob, env_rels, path_pats, cmd_names = disc_spec
        disc_cfg = {
            "env_glob": env_glob,
            "env_rels": list(env_rels),
            "path_pats": list(path_pats),
            "cmd_names": list(cmd_names),
        }
      lic_cfg: dict[str, Any] = {}
      if run_license_preflight:
        lic_env_vars = _WIN_CAE_LICENSE_ENV_VARS.get(solver_key)
        if lic_env_vars:
          allow_defaults = (
              solver_key not in _CAE_FAIL_OPEN_WHEN_UNCONFIGURED_SOLVERS
          )
          default_eps_cfg: list[list[Any]] = []
          if allow_defaults:
            default_eps_cfg = [
                [h, int(p)]
                for h, p in _default_corp_license_endpoints_for_solver(
                    solver_key
                )
            ]
          lic_cfg = {
              "suite": solver_key,
              "env_vars": list(lic_env_vars),
              "default_port": _CAE_LICENSE_DEFAULT_PORTS.get(
                  solver_key, license_preflight.DEFAULT_FLEXLM_PORT
              ),
              "default_endpoints": default_eps_cfg,
              "allow_default_endpoints_when_unconfigured": allow_defaults,
              "timeout_s": 1.5,
          }
      py_cfg: dict[str, Any] = {
          "marker": _WIN_JSON_MARKER,
          "solver_key": solver_key,
          "job_id": safe_job_id,
          "discovery": disc_cfg,
          "license_preflight": lic_cfg,
          "win_input_path": win_input_path,
          "staged_filename": staged_filename,
          "staged_text": staged_text,
          "inline_deck_filename": inline_deck_filename,
          "inline_deck_text": inline_deck_text,
          "output_log_filename": output_log_filename or "solver_output.log",
          "args_spec": dict(args_spec),
          "use_cmd_wrapper_for_bat": bool(use_cmd_wrapper_for_bat),
          "async_mode": bool(async_mode),
          "auto_promote_sync": bool(auto_promote_sync),
          "win_sync_wait_s": float(win_sync_wait_s),
          "timeout_s": float(timeout_s),
      }
      preamble_src = (
          license_preflight.get_license_preflight_preamble_source()
          if lic_cfg
          else ""
      )
      py_code = script_loader.render_python_script(
          "cae_run_job.py",
          config=py_cfg,
          subdir="remote_scripts",
          anchor_file=__file__,
          preamble_sources=(preamble_src,) if preamble_src else (),
      )
      py_rem = _run_cae_windows_python(
          cfg, py_code, timeout_s=dispatch_timeout_s
      )
      if py_rem is not None:
        rem = py_rem
        used_transport = str(py_rem.get("transport") or "uplink_python")
        dispatched_script_bytes = len(py_code.encode("utf-8"))

    if rem is None:
      discovery_ps = _build_windows_solver_discovery_ps(solver_key)
      win_lic_ps = ""
      if run_license_preflight:
        win_lic_ps = _build_windows_license_preflight_ps(solver_key)
      ps_parts: list[str] = [
          "$ErrorActionPreference = 'Stop';",
          discovery_ps,
          "if (-not $exe) {",
          "  $r = @{found=$false; error='solver_not_found'};",
          (
              f"  Write-Output ({_ps_single_quote(_WIN_JSON_MARKER)} + "
              "($r | ConvertTo-Json -Compress));"
          ),
          "  exit 0",
          "};",
      ]
      if win_lic_ps:
        ps_parts.append(win_lic_ps)
      ps_parts.extend([
          "$baseTmp = if ($env:TEMP) { $env:TEMP } else { 'C:\\Temp' };",
          (
              "$runDir = Join-Path (Join-Path $baseTmp 'gemcad_cae_jobs') "
              f"{_ps_single_quote(safe_job_id)};"
          ),
          "New-Item -ItemType Directory -Path $runDir -Force | Out-Null;",
          f"$inputPath = {_ps_single_quote(win_input_path)};",
      ])

      def _stage_file_if_needed(
          path_var: str, filename: str, text_payload: str
      ) -> dict[str, Any] | None:
        if not filename:
          return None
        target_expr = f"Join-Path $runDir {_ps_single_quote(filename)}"
        ps_parts.append(f"{path_var} = {target_expr};")
        # Keep each PowerShell -EncodedCommand well below Windows CreateProcessW
        # ~32K cmdline limit ([WinError 206]) when staging up to 2 MiB decks.
        if len(text_payload) <= 5000:
          ps_parts.append(
              _build_ps_write_text_file(path_var, text_payload, append=False)
          )
          return None
        chunk_size = 4500
        for idx in range(0, len(text_payload), chunk_size):
          chunk = text_payload[idx : idx + chunk_size]
          chunk_ps = "\n".join([
              "$ErrorActionPreference = 'Stop';",
              "$baseTmp = if ($env:TEMP) { $env:TEMP } else { 'C:\\Temp' };",
              (
                  "$runDir = Join-Path (Join-Path $baseTmp 'gemcad_cae_jobs') "
                  f"{_ps_single_quote(safe_job_id)};"
              ),
              "New-Item -ItemType Directory -Path $runDir -Force | Out-Null;",
              f"$targetPath = {target_expr};",
              _build_ps_write_text_file("$targetPath", chunk, append=(idx > 0)),
          ])
          chunk_rem = _run_remote_windows_powershell(
              cfg, chunk_ps, timeout_s=min(45.0, max(10.0, float(timeout_s)))
          )
          if not chunk_rem.get("available") or chunk_rem.get("timed_out"):
            return self._windows_bridge_unavailable_response(
                solver_key=solver_key,
                cfg=cfg,
                rem=chunk_rem,
                analysis_type=analysis_type,
                input_path=input_path,
            )
          if int(chunk_rem.get("returncode", 0) or 0) != 0:
            return {
                "status": "error",
                "strict_real_solve": STRICT_REAL_SOLVE,
                "solver": solver_key,
                "execution_host": "windows",
                "windows_host": chunk_rem.get("windows_host", ""),
                "returncode": chunk_rem.get("returncode", -1),
                "error": (
                    (
                        "Failed to stage Windows CAE input chunk for"
                        f" {filename}: {chunk_rem.get('stderr') or ''}"
                    ).strip()
                ),
            }
        return None

      if win_input_path:
        ps_parts.extend([
            "if (-not (Test-Path -LiteralPath $inputPath)) {",
            (
                "  $r = @{found=$true; input_missing=$true; solver_exe=$exe;"
                " input_path=$inputPath};"
            ),
            (
                f"  Write-Output ({_ps_single_quote(_WIN_JSON_MARKER)} + "
                "($r | ConvertTo-Json -Compress));"
            ),
            "  exit 0",
            "};",
        ])
      elif staged_filename:
        stage_err = _stage_file_if_needed(
            "$inputPath", staged_filename, staged_text
        )
        if stage_err is not None:
          return stage_err

      if inline_deck_filename and inline_deck_text:
        stage_err = _stage_file_if_needed(
            "$deckPath", inline_deck_filename, inline_deck_text
        )
        if stage_err is not None:
          return stage_err
      else:
        ps_parts.append("$deckPath = $inputPath;")

      out_log_name = output_log_filename or "solver_output.log"
      ps_parts.extend([
          f"$outPath = Join-Path $runDir {_ps_single_quote(out_log_name)};",
          "$stdoutLog = Join-Path $runDir 'gemcad_stdout.log';",
          "$stderrLog = Join-Path $runDir 'gemcad_stderr.log';",
          "$workDir = $runDir;",
          build_args_ps,
      ])

      arg_guard_ps = (
          "foreach ($tok in $argList) {"
          "  $ts = [string]$tok;"
          "  if ($ts -match '[&|<>^%!\\r\\n]') {"
          "    throw 'Unsafe cmd.exe metacharacter in solver argument.';"
          "  }"
          "  if ($ts -match '\"' -and $ts -notmatch"
          ' \'^/runscript=_-RunPythonScript "[^"&|<>^%!\\r\\n]+" _Exit$\') {'
          "    throw 'Unsafe double quote in solver argument.';"
          "  }"
          "  if ($ts -match '\\s' -and $ts -match '\\\\$') {"
          "    throw 'Unsafe trailing backslash in quoted solver argument.';"
          "  }"
          "};"
      )
      if use_cmd_wrapper_for_bat:
        launch_prep = (
            "$launchExe = $exe;"
            "$launchArgs = $argList;"
            "if ($exe -match '\\.(bat|cmd)$') {"
            + arg_guard_ps
            + "  $launchExe = 'cmd.exe';"
            "  $quotedArgs = @($argList | ForEach-Object {"
            "    if ($_ -match '\\s') { '\"' + $_ + '\"' } else { $_ }"
            "  }) -join ' ';"
            "  $launchArgs = @('/c', ('\"' + $exe + '\" ' + $quotedArgs))"
            "};"
        )
      else:
        launch_prep = "$launchExe = $exe; $launchArgs = $argList;"
      ps_parts.append(launch_prep)

      info_json_ps = ""
      info_json_fields = ""
      if not async_mode:
        if solver_key == "simcenter_floefd":
          info_json_ps = (
              "$infoJsonPath = ''; $infoJsonText = '';"
              "if ($ec -eq 0) {"
              "  $ij = @(Get-ChildItem -LiteralPath $workDir -Filter"
              " '*.info.json' -Recurse -File -ErrorAction SilentlyContinue |"
              " Where-Object { $_.LastWriteTime -ge $solveStart } |"
              " Sort-Object LastWriteTime -Descending | Select-Object"
              " -First 1);"
              "  if ($ij) {"
              "    $infoJsonPath = $ij[0].FullName;"
              "    $infoJsonText = Get-Content -LiteralPath $infoJsonPath -Raw"
              " -ErrorAction SilentlyContinue"
              "  }"
              "};"
          )
          info_json_fields = (
              "  info_json_path=$infoJsonPath;  info_json_text=$infoJsonText;"
          )
        elif solver_key == "simulia_abaqus":
          info_json_ps = (
              "$datText = '';"
              "$datPath = ($outPath -replace '\\.[^.\\\\/]+$', '') + '.dat';"
              "if ($datPath -and (Test-Path -LiteralPath $datPath)) {"
              "  $datText = (Get-Content -LiteralPath $datPath -Tail 400"
              ' -ErrorAction SilentlyContinue) -join "`n"'
              "};"
          )
          info_json_fields = "  dat_text=$datText;"

      ps_tail_logs = (
          (
              "$logText = '';"
              "if (Test-Path -LiteralPath $outPath) {"
              "  $logText = (Get-Content -LiteralPath $outPath -Tail 250"
              ' -ErrorAction SilentlyContinue) -join "`n"'
              "};"
          ),
          (
              "$stdoutTail = '';"
              "if (Test-Path -LiteralPath $stdoutLog) {"
              "  $stdoutTail = (Get-Content -LiteralPath $stdoutLog -Tail 150"
              ' -ErrorAction SilentlyContinue) -join "`n"'
              "};"
          ),
          (
              "$stderrTail = '';"
              "if (Test-Path -LiteralPath $stderrLog) {"
              "  $stderrTail = (Get-Content -LiteralPath $stderrLog -Tail 80"
              ' -ErrorAction SilentlyContinue) -join "`n"'
              "};"
          ),
      )

      if async_mode or auto_promote_sync:
        # Spawn detached under Win32_Process.Create (WmiPrvSE.exe) via a local
        # wrapper .cmd so long-running solvers never inherit powershell.exe's
        # stdout/stderr pipe handles (which otherwise pin SSH/Uplink calls open
        # until the 55s HTTP 504 gateway timeout). Fall back to Start-Process if
        # WMI/CIM is disabled on the workstation.
        ps_parts.extend([
            "$solveStart = (Get-Date) - (New-TimeSpan -Seconds 2);",
            "$launchCmdFile = Join-Path $workDir 'gemcad_launch.cmd';",
            "$exitCodeFile = Join-Path $workDir 'gemcad_exitcode.txt';",
            arg_guard_ps,
            (
                "$cmdQuotedArgs = @($argList | ForEach-Object {"
                "  if ($_ -match '[\\s\"]') {"
                "    '\"' + ($_ -replace '\"', '\"\"') + '\"'"
                "  } else { $_ }"
                "}) -join ' ';"
            ),
            (
                "$cmdInvoke = if ($exe -match '\\.(bat|cmd)$') {"
                "  'call \"' + $exe + '\" ' + $cmdQuotedArgs"
                "} else {"
                "  '\"' + $exe + '\" ' + $cmdQuotedArgs"
                "};"
            ),
            (
                '$cmdBody = "@echo off`r`ncd /d `"$workDir`"`r`n"'
                ' + $cmdInvoke + " > `"$stdoutLog`" 2> `"$stderrLog`"`r`n"'
                ' + "echo %ERRORLEVEL%> `"$exitCodeFile`"`r`n";'
            ),
            (
                "Set-Content -LiteralPath $launchCmdFile -Value $cmdBody"
                " -Encoding ASCII;"
            ),
            "$launchPid = 0; $detachMethod = ''; $spObj = $null;",
            "$wmiCmd = 'cmd.exe /d /c \"' + $launchCmdFile + '\"';",
            (
                "try {"
                "  $cimRes = Invoke-CimMethod -ClassName Win32_Process"
                " -MethodName Create -Arguments @{"
                "    CommandLine=$wmiCmd; CurrentDirectory=$workDir"
                "  } -ErrorAction Stop;"
                "  if ($cimRes.ReturnValue -eq 0 -and $cimRes.ProcessId) {"
                "    $launchPid = [int]$cimRes.ProcessId;"
                "    $detachMethod = 'cim_win32_process';"
                "  }"
                "} catch {};"
            ),
            (
                "if (-not $launchPid) {"
                "  try {"
                "    $wmiRes = ([wmiclass]'Win32_Process').Create($wmiCmd,"
                " $workDir, $null);"
                "    if ($wmiRes.ReturnValue -eq 0 -and $wmiRes.ProcessId) {"
                "      $launchPid = [int]$wmiRes.ProcessId;"
                "      $detachMethod = 'wmi_win32_process';"
                "    }"
                "  } catch {}"
                "};"
            ),
            (
                "if (-not $launchPid) {"
                "  $spObj = Start-Process -FilePath $launchExe -ArgumentList"
                " $launchArgs -WorkingDirectory $workDir -WindowStyle Hidden"
                " -PassThru -RedirectStandardOutput $stdoutLog"
                " -RedirectStandardError $stderrLog;"
                "  $launchPid = [int]$spObj.Id;"
                "  $detachMethod = 'start_process';"
                "};"
            ),
        ])
        if async_mode:
          ps_parts.extend([
              (
                  "$r = @{"
                  "  found=$true;"
                  "  async_started=$true;"
                  "  pid=$launchPid;"
                  "  detach_method=$detachMethod;"
                  "  solver_exe=$exe;"
                  "  run_dir=$workDir;"
                  "  output_log=$outPath;"
                  "  stdout_log=$stdoutLog;"
                  "  stderr_log=$stderrLog;"
                  "  command=@($launchExe) + @($launchArgs)"
                  "};"
              ),
              (
                  f"Write-Output ({_ps_single_quote(_WIN_JSON_MARKER)} + "
                  "($r | ConvertTo-Json -Compress -Depth 4))"
              ),
          ])
        else:
          wait_s = max(1, int(round(win_sync_wait_s)))
          ps_parts.extend([
              f"$syncDl = (Get-Date) + (New-TimeSpan -Seconds {wait_s});",
              "$exited = $false;",
              "while ((Get-Date) -lt $syncDl) {",
              (
                  "  if (Test-Path -LiteralPath $exitCodeFile) { $exited ="
                  " $true; break };"
              ),
              "  if ($launchPid -gt 0) {",
              (
                  "    $lp = Get-Process -Id $launchPid -ErrorAction"
                  " SilentlyContinue;"
              ),
              "    if (-not $lp) { $exited = $true; break }",
              "  };",
              "  Start-Sleep -Milliseconds 400",
              "};",
              *ps_tail_logs,
              "if (-not $exited) {",
              (
                  "  $r = @{"
                  "    found=$true;"
                  "    async_started=$true;"
                  "    auto_promoted_async=$true;"
                  "    pid=$launchPid;"
                  "    detach_method=$detachMethod;"
                  "    solver_exe=$exe;"
                  "    run_dir=$workDir;"
                  "    output_log=$outPath;"
                  "    stdout_log=$stdoutLog;"
                  "    stderr_log=$stderrLog;"
                  "    log_text=$logText;"
                  "    stdout_tail=$stdoutTail;"
                  "    stderr_tail=$stderrTail;"
                  "    command=@($launchExe) + @($launchArgs)"
                  "  };"
              ),
              "} else {",
              "  Start-Sleep -Milliseconds 150;",
              "  $ec = 0;",
              "  if (Test-Path -LiteralPath $exitCodeFile) {",
              (
                  "    $ecTxt = (Get-Content -LiteralPath $exitCodeFile -Raw"
                  " -ErrorAction SilentlyContinue);"
              ),
              (
                  "    $ecTrim = if ($ecTxt) { $ecTxt -replace '^\\s+|\\s+$',"
                  " '' } else { '' };    if ($ecTrim -match '^-?\\d+$') { $ec ="
                  " [int]$ecTrim }"
              ),
              "  } elseif ($spObj -and $spObj.HasExited) {",
              "    $ec = [int]$spObj.ExitCode",
              "  };",
              info_json_ps,
              (
                  "  $arts = @(Get-ChildItem -LiteralPath $workDir -File"
                  " -ErrorAction SilentlyContinue | Select-Object"
                  " -ExpandProperty FullName);"
              ),
              (
                  "  $r = @{"
                  "    found=$true;"
                  "    returncode=$ec;"
                  "    pid=$launchPid;"
                  "    solver_exe=$exe;"
                  "    run_dir=$workDir;"
                  "    output_log=$outPath;"
                  "    stdout_log=$stdoutLog;"
                  "    stderr_log=$stderrLog;"
                  "    log_text=$logText;"
                  "    stdout_tail=$stdoutTail;"
                  "    stderr_tail=$stderrTail;"
                  "    artifacts=$arts;"
                  + info_json_fields
                  + "    command=@($launchExe) + @($launchArgs)};"
              ),
              "};",
              (
                  f"Write-Output ({_ps_single_quote(_WIN_JSON_MARKER)} + "
                  "($r | ConvertTo-Json -Compress -Depth 4))"
              ),
          ])
      else:
        ps_parts.extend([
            "$solveStart = (Get-Date) - (New-TimeSpan -Seconds 2);",
            (
                "$p = Start-Process -FilePath $launchExe -ArgumentList"
                " $launchArgs -WorkingDirectory $workDir -NoNewWindow -Wait"
                " -PassThru -RedirectStandardOutput $stdoutLog"
                " -RedirectStandardError $stderrLog;"
            ),
            "$ec = $p.ExitCode;",
            *ps_tail_logs,
            info_json_ps,
            (
                "$arts = @(Get-ChildItem -LiteralPath $workDir -File"
                " -ErrorAction SilentlyContinue | Select-Object -ExpandProperty"
                " FullName);"
            ),
            (
                "$r = @{"
                "  found=$true;"
                "  returncode=$ec;"
                "  pid=$p.Id;"
                "  solver_exe=$exe;"
                "  run_dir=$workDir;"
                "  output_log=$outPath;"
                "  stdout_log=$stdoutLog;"
                "  stderr_log=$stderrLog;"
                "  log_text=$logText;"
                "  stdout_tail=$stdoutTail;"
                "  stderr_tail=$stderrTail;"
                "  artifacts=$arts;"
                + info_json_fields
                + "  command=@($launchExe) + @($launchArgs)};"
            ),
            (
                f"Write-Output ({_ps_single_quote(_WIN_JSON_MARKER)} + "
                "($r | ConvertTo-Json -Compress -Depth 4))"
            ),
        ])

      ps_body = "\n".join(ps_parts)
      dispatched_script_bytes = len(ps_body.encode("utf-8"))
      rem = _run_remote_windows_powershell(
          cfg, ps_body, timeout_s=dispatch_timeout_s
      )
    wall_s = round(time.monotonic() - t0, 3)

    if not rem.get("available") or rem.get("timed_out"):
      return self._windows_bridge_unavailable_response(
          solver_key=solver_key,
          cfg=cfg,
          rem=rem,
          analysis_type=analysis_type,
          input_path=input_path,
      )

    parsed_ps = _extract_marked_json(str(rem.get("stdout") or ""))
    if parsed_ps is None:
      clean_err = _extract_ps_clixml_errors(str(rem.get("stderr") or ""))
      err_resp: dict[str, Any] = {
          "status": "error",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "transport": used_transport,
          "script_bytes": dispatched_script_bytes,
          "wall_time_s": wall_s,
          "returncode": rem.get("returncode", -1),
          "error": (
              clean_err
              or "Windows CAE dispatch failed to return structured output."
          ),
          "stdout_tail": str(rem.get("stdout") or "")[-2000:],
          "stderr_tail": (clean_err or str(rem.get("stderr") or ""))[-1000:],
          "remediation": (
              "Windows CAE dispatch returned no structured marker over"
              f" `{used_transport}` (script_bytes={dispatched_script_bytes})."
              " If using an older Uplink client or PowerShell fallback,"
              " upgrade/reconnect via `gemcad-connect` so Uplink v2 Python"
              " dispatch (`supports_run_python`) handles large scripts without"
              " PowerShell `-EncodedCommand` limits, or write the deck to a"
              r" Windows file (e.g. `C:\Temp\...`) and pass `input_path`."
          ),
      }
      _attach_cae_error_code(err_resp)
      if err_resp.get("error_code") != "powershell_error":
        err_resp["error_code"] = "dispatch_parse_error"
      return err_resp

    if not parsed_ps.get("found", False):
      unavail: dict[str, Any] = {
          "status": "unavailable",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "error": (
              f"Real `{solver_key}` executable was not found on Windows host"
              f" `{rem.get('windows_host') or 'localhost'}` (strict real-solve"
              " mode refuses synthetic results)."
          ),
          "remediation": PROVISIONING_LINKS.get(
              "rhino_grasshopper" if solver_key == "rhino" else solver_key, ""
          ),
      }
      if analysis_type:
        unavail["analysis_type"] = analysis_type
      if input_path:
        unavail["input_path"] = input_path
      if solver_key.startswith("ansys_"):
        unavail["license_server"] = (
            "1055@license-server.local/license-server.local/license-server.local"
        )
      return unavail

    if parsed_ps.get("license_unreachable", False):
      raw_eps = parsed_ps.get("license_endpoints_checked") or []
      checked_eps = (
          [str(raw_eps)]
          if isinstance(raw_eps, str)
          else [str(ep) for ep in raw_eps]
      )
      lic_out: dict[str, Any] = {
          "status": "capability_unavailable",
          "ok": False,
          "reachable": False,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "suite": solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "solver_exe": str(parsed_ps.get("solver_exe") or ""),
          "error_code": "license_unreachable",
          "checked_endpoints": checked_eps,
          "license_endpoints_checked": checked_eps,
          "wall_time_s": wall_s,
          "error": (
              f"License server(s) for `{solver_key}` were unreachable via TCP"
              " within 1.5s on Windows host"
              f" `{rem.get('windows_host') or 'localhost'}`; skipped solver"
              " launch to avoid a 40s license checkout hang."
          ),
          "remediation": PROVISIONING_LINKS.get(
              "rhino_grasshopper" if solver_key == "rhino" else solver_key, ""
          ),
      }
      if analysis_type:
        lic_out["analysis_type"] = analysis_type
      if (
          solver_key.startswith("ansys_")
          and not corp_overlay.is_external_mode()
      ):
        lic_out["license_server"] = (
            "1055@license-server.local/license-server.local/license-server.local"
        )
      return lic_out

    if parsed_ps.get("input_missing", False):
      return {
          "status": "error",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "solver_exe": str(parsed_ps.get("solver_exe") or ""),
          "error": (
              "Input file not found on Windows host:"
              f" {parsed_ps.get('input_path') or input_path}"
          ),
      }

    if parsed_ps.get("floefd_xmlconfig_missing", False):
      return {
          "status": "error",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "solver_exe": str(parsed_ps.get("solver_exe") or ""),
          "error": _floefd_xmlconfig_remediation(
              str(parsed_ps.get("input_path") or input_path)
          ),
      }

    if parsed_ps.get("timed_out", False):
      log_text = str(parsed_ps.get("log_text") or "")
      stdout_tail = str(parsed_ps.get("stdout_tail") or "")
      stderr_tail = str(parsed_ps.get("stderr_tail") or "")
      raw_arts = parsed_ps.get("artifacts") or []
      artifacts = (
          [str(raw_arts)]
          if isinstance(raw_arts, str)
          else [str(a) for a in raw_arts]
      )
      to_resp: dict[str, Any] = {
          "status": "error",
          "ok": False,
          "error_code": "windows_command_timeout",
          "timed_out": True,
          "retryable_with_async": True,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "solver_exe": str(parsed_ps.get("solver_exe") or ""),
          "returncode": int(parsed_ps.get("returncode", -1)),
          "timeout_s": float(parsed_ps.get("timeout_s") or timeout_s),
          "wall_time_s": wall_s,
          "command": parsed_ps.get("command") or [],
          "run_dir": str(parsed_ps.get("run_dir") or ""),
          "output_log": str(parsed_ps.get("output_log") or ""),
          "artifacts": artifacts,
          "log_tail": log_text[-3000:],
          "stdout_tail": stdout_tail[-2000:],
          "stderr_tail": stderr_tail[-1000:],
          "error": str(
              parsed_ps.get("error")
              or (
                  f"Windows CAE solver `{solver_key}` timed out after"
                  f" {timeout_s:.1f}s."
              )
          ),
          "remediation": (
              "Re-run with `async_mode=True` (or a larger `timeout_s`) so the"
              " solver detaches and can be polled with `action='status'`."
          ),
      }
      if analysis_type:
        to_resp["analysis_type"] = analysis_type
      if job_name:
        to_resp["job_name"] = job_name
      _attach_cae_error_code(to_resp)
      return to_resp

    if async_mode or bool(parsed_ps.get("async_started")):
      pid = int(parsed_ps.get("pid") or 0)
      win_run_dir = str(parsed_ps.get("run_dir") or "")
      win_out_log = str(parsed_ps.get("output_log") or "")
      win_stdout_log = str(parsed_ps.get("stdout_log") or "")
      win_stderr_log = str(parsed_ps.get("stderr_log") or "")
      solver_exe = str(parsed_ps.get("solver_exe") or "")
      was_auto_promoted = bool(parsed_ps.get("auto_promoted_async"))
      job_rec = {
          "job_id": safe_job_id,
          "solver": solver_key,
          "pid": pid,
          "solver_exe": solver_exe,
          "run_dir": win_run_dir,
          "output_log": win_out_log,
          "stdout_log": win_stdout_log,
          "stderr_log": win_stderr_log,
          "started_epoch_s": round(time.time(), 2),
          "windows_host": rem.get("windows_host", ""),
          "applied_force_n": applied_force_n,
          "yield_strength_mpa": yield_strength_mpa,
      }
      self._save_job_record(safe_job_id, job_rec)
      out_async: dict[str, Any] = {
          "status": "running",
          "ok": True,
          "async_mode": True,
          "auto_promoted_async": was_auto_promoted,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "execution_host": "windows",
          "windows_host": rem.get("windows_host", ""),
          "job_id": safe_job_id,
          "pid": pid,
          "solver_exe": solver_exe,
          "run_dir": win_run_dir,
          "output_log": win_out_log,
          "stdout_log": win_stdout_log,
          "stderr_log": win_stderr_log,
          "wall_time_s": wall_s,
          "recommended_poll_after_s": 5,
          "command": parsed_ps.get("command") or [],
          "poll_hint": (
              f"Poll progress with action='status', job_id={safe_job_id!r},"
              " run_on='windows' (or cancel with action='cancel')."
          ),
      }
      if was_auto_promoted:
        out_async["stdout_tail"] = str(parsed_ps.get("stdout_tail") or "")[
            -2000:
        ]
        out_async["stderr_tail"] = str(parsed_ps.get("stderr_tail") or "")[
            -1000:
        ]
        if parsed_ps.get("log_text"):
          out_async["log_tail"] = str(parsed_ps.get("log_text") or "")[-2000:]
      if analysis_type:
        out_async["analysis_type"] = analysis_type
      if job_name:
        out_async["job_name"] = job_name
      return out_async

    rc = int(parsed_ps.get("returncode", -1))
    log_text = str(parsed_ps.get("log_text") or "")
    stdout_tail = str(parsed_ps.get("stdout_tail") or "")
    stderr_tail = str(parsed_ps.get("stderr_tail") or "")
    metric_source = log_text or (stdout_tail + "\n" + stderr_tail)
    info_json_data: dict[str, Any] | None = None
    info_json_text = str(parsed_ps.get("info_json_text") or "").strip()
    if solver_key == "simcenter_floefd" and rc == 0 and info_json_text:
      try:
        loaded_ij = json.loads(info_json_text)
        if isinstance(loaded_ij, dict):
          info_json_data = loaded_ij
      except ValueError:
        info_json_data = None
    if solver_key == "simcenter_floefd":
      combined_streams = "\n".join(
          part for part in (log_text, stdout_tail, stderr_tail) if part
      )
      parsed_metrics = _parse_floefd_log(
          combined_streams, info_json_data=info_json_data
      )
    else:
      parsed_metrics = self._parse_cae_solver_log(solver_key, metric_source)
    raw_arts = parsed_ps.get("artifacts") or []
    artifacts = (
        [str(raw_arts)]
        if isinstance(raw_arts, str)
        else [str(a) for a in raw_arts]
    )
    failed_oom = bool(parsed_metrics.get("oom_killed"))
    out_sync: dict[str, Any] = {
        "status": "ok" if (rc == 0 and not failed_oom) else "error",
        "strict_real_solve": STRICT_REAL_SOLVE,
        "solver": solver_key,
        "execution_host": "windows",
        "windows_host": rem.get("windows_host", ""),
        "solver_exe": str(parsed_ps.get("solver_exe") or ""),
        "returncode": rc,
        "wall_time_s": wall_s,
        "command": parsed_ps.get("command") or [],
        "run_dir": str(parsed_ps.get("run_dir") or ""),
        "output_log": str(parsed_ps.get("output_log") or ""),
        "artifacts": artifacts,
        "parsed_metrics": parsed_metrics,
        "log_tail": log_text[-3000:],
        "stdout_tail": stdout_tail[-2000:],
        "stderr_tail": stderr_tail[-1000:],
    }
    if parsed_ps.get("info_json_path"):
      out_sync["info_json_path"] = str(parsed_ps.get("info_json_path"))
    if analysis_type:
      out_sync["analysis_type"] = analysis_type
    if job_name:
      out_sync["job_name"] = job_name
    self._attach_cae_fea_trust(
        out_sync,
        solver_key,
        log_text=metric_source,
        dat_text=str(parsed_ps.get("dat_text") or ""),
        parsed_metrics=parsed_metrics,
        applied_force_n=applied_force_n,
        yield_strength_mpa=yield_strength_mpa,
    )
    if rc != 0 or failed_oom:
      out_sync.update(
          _classify_cae_solver_failure(
              solver_key,
              stdout_tail,
              stderr_tail,
              log_text,
              returncode=rc,
          )
      )
    _attach_cae_error_code(out_sync)
    return out_sync

  def cae_solvers_entitlement_audit(
      self,
      probe_windows_host: bool = True,
      probe_license_servers: bool = True,
      timeout_s: float = 0.6,
  ) -> dict[str, Any]:
    """Audits local Linux and remote Windows workstation CAE/BIM/ID solvers.

    Probes for Ansys Mechanical/Fluent (`ansys*`/`fluent`), Simcenter FloEFD,
    SIMULIA Abaqus (`abaqus`), COMSOL (`comsol`), MATLAB (`matlab`), Revit,
    Rhino, and KeyShot binaries, Python bindings (`ansys.mapdl.core`,
    `ansys.fluent.core`, `ifcopenshell`, `rhino3dm`), and FlexLM license server
    reachability.

    Args:
      probe_windows_host: If True and a paired Windows SSH ControlMaster is
        active, probes Windows installation paths as well.
      probe_license_servers: If True, runs fast TCP reachability probes against
        configured FlexLM license server endpoints.
      timeout_s: Per-probe network timeout in seconds.

    Returns:
      Structured entitlement and readiness audit dictionary.
    """
    local_solvers: dict[str, dict[str, Any]] = {}
    ready_solvers: list[str] = []
    for key in _LOCAL_SOLVER_CANDIDATES:
      bin_path = _find_local_binary(key)
      installed = bool(bin_path)
      local_solvers[key] = {
          "installed": installed,
          "binary_path": bin_path,
          "provisioning": PROVISIONING_LINKS.get(key, ""),
      }
      if installed:
        ready_solvers.append(key)

    py_modules = (
        "ansys.mapdl.core",
        "ansys.fluent.core",
        "ifcopenshell",
        "rhino3dm",
        "matlab.engine",
    )
    python_bindings = {m: _probe_python_module(m) for m in py_modules}

    cfg = self._load_cfg()
    is_local_win = bool(getattr(cfg, "is_local_windows", False))
    has_uplink = _has_active_windows_uplink() if probe_windows_host else False
    windows_probe: dict[str, Any] = {
        "configured": bool(cfg.windows_host or is_local_win or has_uplink),
        "windows_host": cfg.windows_host,
        "is_local_windows": is_local_win,
        "probed": False,
        "installed": {},
    }
    req_timeout = max(0.2, float(timeout_s))
    win_probe_timeout_s = (
        max(4.0, min(15.0, req_timeout))
        if req_timeout < 4.0
        else min(30.0, req_timeout)
    )
    do_win_probe = bool(
        probe_windows_host and (cfg.windows_host or is_local_win or has_uplink)
    )
    ps_script = ""
    if do_win_probe:
      ps_script = script_loader.load_script_source(
          "cae_entitlement_audit.ps1",
          subdir="remote_scripts",
          anchor_file=__file__,
      )

    all_endpoints: list[tuple[str, int]] = []
    if probe_license_servers:
      for entry in CORP_LICENSE_SERVERS:
        for host, port in entry["hosts"]:
          all_endpoints.append((host, int(port)))

    reachability: dict[tuple[str, int], bool] = {}
    rem: dict[str, Any] = {}
    if do_win_probe or all_endpoints:
      max_workers = min(
          17, max(1, len(all_endpoints) + (1 if do_win_probe else 0))
      )
      with futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        win_fut = None
        if do_win_probe:
          audit_py = script_loader.render_python_script(
              "cae_entitlement_audit.py",
              subdir="remote_scripts",
              anchor_file=__file__,
          )

          def _probe_win_solvers() -> dict[str, Any]:
            py_rem = _run_cae_windows_python(
                cfg, audit_py, timeout_s=win_probe_timeout_s
            )
            if py_rem is not None:
              return py_rem
            return _run_remote_windows_powershell(
                cfg, ps_script, timeout_s=win_probe_timeout_s
            )

          win_fut = executor.submit(_probe_win_solvers)
        fut_map = {
            executor.submit(
                _probe_tcp_reachable, host, port, timeout_s=req_timeout
            ): (host, port)
            for host, port in all_endpoints
        }
        if win_fut is not None:
          try:
            rem = dict(win_fut.result())
          except Exception as exc:  # pylint: disable=broad-exception-caught
            rem = {"available": False, "reason": str(exc)}
        for fut, ep in fut_map.items():
          try:
            reachability[ep] = bool(fut.result())
          except Exception:  # pylint: disable=broad-exception-caught
            reachability[ep] = False

    if do_win_probe:
      windows_probe["probed"] = bool(rem.get("available"))
      if rem.get("available") and rem.get("returncode") == 0:
        try:
          parsed_win = json.loads(str(rem.get("stdout") or "{}").strip())
          if isinstance(parsed_win, Mapping):
            windows_probe["installed"] = dict(parsed_win)
            for k, v in parsed_win.items():
              if v and k not in ready_solvers:
                ready_solvers.append(f"{k}@windows")
        except ValueError:
          windows_probe["raw_stdout"] = str(rem.get("stdout") or "")[:500]
      else:
        windows_probe["reason"] = rem.get("reason") or rem.get("stderr", "")

    win_installed_map = (
        windows_probe.get("installed")
        if isinstance(windows_probe.get("installed"), Mapping)
        else {}
    )
    windows_solvers: dict[str, dict[str, Any]] = {}
    win_keys = (*_LOCAL_SOLVER_CANDIDATES.keys(), "ansys_workbench")
    for key in win_keys:
      win_bin = str(win_installed_map.get(key) or "").strip()
      windows_solvers[key] = {
          "installed": bool(win_bin),
          "binary_path": win_bin,
          "host": cfg.windows_host or ("localhost" if is_local_win else ""),
          "provisioning": PROVISIONING_LINKS.get(key, ""),
      }

    win_reason = str(windows_probe.get("reason") or "").strip()
    win_reachable = bool(windows_probe.get("probed") and not win_reason)
    paired_windows_host: dict[str, Any] = {
        "configured": bool(cfg.windows_host or is_local_win),
        "windows_host": cfg.windows_host,
        "is_local_windows": is_local_win,
        "probed": bool(windows_probe.get("probed")),
        "reachable": win_reachable,
        "installed_solver_count": sum(
            1 for entry in windows_solvers.values() if entry["installed"]
        ),
        "reason": win_reason,
    }
    if paired_windows_host["configured"] and not win_reachable:
      paired_windows_host["remediation"] = (
          f"Paired Windows host {cfg.windows_host or 'localhost'!r} was not"
          " reachable for live CAE probing. Run `gemcad-connect` in Windows"
          " PowerShell or `gemcad_setup()` to re-establish the SSH bridge, then"
          " re-run `cae_solvers_entitlement_audit`."
      )

    license_results: list[dict[str, Any]] = []
    if probe_license_servers:
      for entry in CORP_LICENSE_SERVERS:
        host_statuses: list[dict[str, Any]] = []
        any_up = False
        for host, port in entry["hosts"]:
          ok = reachability.get((host, int(port)), False)
          any_up = any_up or ok
          host_statuses.append(
              {"host": host, "port": port, "reachable": ok}
          )
        license_results.append({
            "id": entry["id"],
            "service": entry["service"],
            "tools": entry["tools"],
            "env_var": entry["env_var"],
            "env_value_set": bool(os.environ.get(entry["env_var"], "").strip()),
            "reachable": any_up,
            "endpoints": host_statuses,
        })

    license_status_by_solver: dict[str, dict[str, Any]] = {}
    if probe_license_servers:
      for lic_entry in license_results:
        for tool_name in lic_entry.get("tools", ()):
          cur = license_status_by_solver.setdefault(
              tool_name,
              {
                  "reachable": False,
                  "status": "unreachable",
                  "servers": [],
                  "provisioning": PROVISIONING_LINKS.get(tool_name, ""),
              },
          )
          cur["servers"].append({
              "id": lic_entry["id"],
              "service": lic_entry["service"],
              "reachable": lic_entry["reachable"],
          })
          if lic_entry["reachable"]:
            cur["reachable"] = True
            cur["status"] = "reachable"

    return {
        "status": "ok",
        "strict_real_solve": STRICT_REAL_SOLVE,
        "local_solvers": local_solvers,
        "linux_solvers": local_solvers,
        "windows_solvers": windows_solvers,
        "paired_windows_host": paired_windows_host,
        "python_bindings": python_bindings,
        "windows_host_probe": windows_probe,
        "license_servers": license_results,
        "license_status_by_solver": license_status_by_solver,
        "ready_solvers": sorted(ready_solvers),
        "provisioning_links": dict(PROVISIONING_LINKS),
        "co_registered_companions": dict(CO_REGISTERED_COMPANIONS),
    }

  def ansys_mechanical_or_fluent_run(
      self,
      solver: str = "mechanical",
      input_path: str = "",
      script_or_journal: str = "",
      analysis_type: str = "static_structural",
      nproc: int = 4,
      run_on: str = "auto",
      timeout_s: float = 600.0,
      async_mode: bool = False,
      action: str = "run",
      job_id: str = "",
      applied_force_n: Sequence[float] | None = None,
      yield_strength_mpa: float | None = None,
  ) -> dict[str, Any]:
    r"""Runs headless Ansys Mechanical (MAPDL), Fluent, or Workbench (`RunWB2`).

    Executes real Ansys MAPDL, Fluent, or Workbench binaries locally on Linux or
    directly on a paired Windows host (`run_on='windows'`, or auto-selected when
    given a Windows path like `C:\Temp\...` without booting NXOpen). Supports
    both bounded synchronous solves and detached background batch solves
    (`async_mode=True` + `action='status'` / `'cancel'` with `job_id`). Pass
    `applied_force_n` + `yield_strength_mpa` on structural runs for automatic
    `fea_trust` reaction-balance and safety-factor gating.

    Args:
      solver: `'mechanical'` (MAPDL), `'fluent'` (CFD), or `'workbench'`
        (`RunWB2.exe -B -R` journal).
      input_path: Path to input `.step`, `.stp`, `.cdb`, `.inp`, `.cas`,
        `.cas.h5`, or `.wbjn` file (Linux or Windows path).
      script_or_journal: APDL batch commands (for `'mechanical'`), Fluent TUI
        journal commands (for `'fluent'`), or Workbench Python journal (for
        `'workbench'`).
      analysis_type: Descriptive analysis tag (`'static_structural'`, `'modal'`,
        `'thermal'`, `'cfd_steady'`, `'cfd_transient'`).
      nproc: Number of CPU cores / MPI ranks (`>= 1`).
      run_on: `'auto'` (default; auto-routes Windows paths and missing local
        binaries to paired Windows), `'local'`, or `'windows'`.
      timeout_s: Subprocess execution timeout in seconds.
      async_mode: If True on Windows, launches the solver detached and returns
        immediately with `job_id`, `pid`, and log paths for `action='status'`.
      action: `'run'` (default), `'status'` (poll an async `job_id`), or
        `'cancel'` (stop an async `job_id`).
      job_id: Optional job identifier (auto-generated on `async_mode=True`,
        required for `action='status'` or `'cancel'`).
      applied_force_n: Optional applied load 3-vector `[fx, fy, fz]` in N for
        `fea_trust` reaction-equilibrium verification.
      yield_strength_mpa: Optional material yield strength in MPa for
        `fea_trust` safety-factor checks.

    Returns:
      Structured solver result dictionary with parsed output metrics and logs.
    """
    norm_solver = (solver or "mechanical").strip().lower()
    if norm_solver in ("mapdl", "ansys_mechanical"):
      norm_solver = "mechanical"
    elif norm_solver in ("ansys_fluent", "cfd"):
      norm_solver = "fluent"
    elif norm_solver in ("workbench", "wb", "runwb2", "ansys_workbench"):
      norm_solver = "workbench"
    if norm_solver not in ("mechanical", "fluent", "workbench"):
      return {
          "status": "error",
          "error": (
              f"Unsupported Ansys solver {solver!r}; expected 'mechanical',"
              " 'fluent', or 'workbench'."
          ),
      }

    solver_key = {
        "mechanical": "ansys_mechanical",
        "fluent": "ansys_fluent",
        "workbench": "ansys_workbench",
    }[norm_solver]

    action_res = self._dispatch_cae_action(
        action,
        job_id,
        solver_key,
        timeout_s,
        applied_force_n=applied_force_n,
        yield_strength_mpa=yield_strength_mpa,
    )
    if action_res is not None:
      return action_res

    script_or_journal = (script_or_journal or "").lstrip("\ufeff")
    if not input_path and not script_or_journal.strip():
      return {
          "status": "error",
          "error": "Provide `input_path` and/or `script_or_journal`.",
      }

    exec_target, cfg = self._resolve_execution_target(
        run_on, input_path, solver_key
    )
    cores = max(1, int(nproc))

    if exec_target == "windows":
      eff_job_id = (
          job_id.strip() or f"ansys_{norm_solver}_{int(time.time() * 1000)}"
      )
      inline_name = ""
      inline_text = ""
      if norm_solver == "mechanical":
        out_name = "gemcad_mapdl.out"
        if script_or_journal.strip():
          inline_name = "gemcad_mapdl.inp"
          inline_text = script_or_journal
          if input_path and os.path.splitext(input_path)[1].lower() == ".cdb":
            inline_text = f"/PREP7\nCDREAD,DB,'{input_path}'\n" + inline_text
        build_args_ps = (
            f"$argList = @('-b', '-np', '{cores}', '-i', $deckPath, '-o',"
            " $outPath);"
        )
        args_spec: dict[str, Any] = {
            "mode": "template",
            "args": [
                "-b",
                "-np",
                str(cores),
                "-i",
                "$deckPath",
                "-o",
                "$outPath",
            ],
        }
      elif norm_solver == "fluent":
        out_name = "gemcad_fluent.trn"
        inline_name = "gemcad_fluent.jou"
        fl_lines: list[str] = []
        if input_path:
          fl_lines.append(f'/file/read-case "{input_path}"')
        if script_or_journal.strip():
          fl_lines.append(script_or_journal.strip())
        if not any("exit" in ln.lower() for ln in fl_lines):
          fl_lines.append("/exit yes")
        inline_text = "\n".join(fl_lines) + "\n"
        build_args_ps = (
            f"$argList = @('3ddp', '-g', '-t{cores}', '-i', $deckPath);"
        )
        args_spec = {
            "mode": "template",
            "args": ["3ddp", "-g", f"-t{cores}", "-i", "$deckPath"],
        }
      else:
        out_name = "gemcad_workbench.log"
        if script_or_journal.strip():
          inline_name = "gemcad_workbench.wbjn"
          inline_text = script_or_journal
        build_args_ps = "$argList = @('-B', '-R', $deckPath);"
        args_spec = {
            "mode": "template",
            "args": ["-B", "-R", "$deckPath"],
        }

      return self._run_windows_cae_job(
          cfg=cfg,
          solver_key=solver_key,
          job_id=eff_job_id,
          input_path=input_path,
          inline_deck_filename=inline_name,
          inline_deck_text=inline_text,
          output_log_filename=out_name,
          build_args_ps=build_args_ps,
          args_spec=args_spec,
          use_cmd_wrapper_for_bat=False,
          async_mode=bool(async_mode),
          timeout_s=timeout_s,
          analysis_type=analysis_type,
          applied_force_n=applied_force_n,
          yield_strength_mpa=yield_strength_mpa,
      )

    if input_path and not os.path.exists(os.path.expanduser(input_path)):
      return {
          "status": "error",
          "error": f"Input file not found: {input_path}",
      }

    bin_path = _find_local_binary(solver_key)
    if not bin_path:
      return {
          "status": "unavailable",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "analysis_type": analysis_type,
          "error": (
              f"Real `{solver_key}` binary is not installed locally on this"
              " host (strict real-solve mode refuses synthetic results)."
          ),
          "remediation": PROVISIONING_LINKS[solver_key],
          "license_server": "1055@license-server.local/license-server.local/license-server.local",
      }

    # Fast <2s TCP license reachability pre-check before launching local Ansys
    # so disconnected corporate VPNs/tunnels don't hang 40s in license checkout.
    lic_err = _check_local_cae_license_reachable(
        solver_key, bin_path=bin_path, analysis_type=analysis_type
    )
    if lic_err is not None:
      return lic_err

    run_dir = os.path.join(
        self._scratch_dir, f"ansys_{norm_solver}_{int(time.time() * 1000)}"
    )
    os.makedirs(run_dir, exist_ok=True)

    if norm_solver == "mechanical":
      deck_path = os.path.join(run_dir, "gemcad_mapdl.inp")
      out_path = os.path.join(run_dir, "gemcad_mapdl.out")
      if script_or_journal.strip():
        deck_content = script_or_journal
        if input_path and os.path.splitext(input_path)[1].lower() == ".cdb":
          deck_content = (
              f"/PREP7\nCDREAD,DB,'{os.path.abspath(input_path)}'\n"
              + deck_content
          )
        pathlib.Path(deck_path).write_text(
            deck_content.lstrip("\ufeff"), encoding="utf-8"
        )
      else:
        deck_path = os.path.abspath(os.path.expanduser(input_path))
      cmd = [
          bin_path,
          "-b",
          "-np",
          str(cores),
          "-i",
          deck_path,
          "-o",
          out_path,
      ]
    else:
      journal_path = os.path.join(run_dir, "gemcad_fluent.jou")
      out_path = os.path.join(run_dir, "gemcad_fluent.trn")
      lines: list[str] = []
      if input_path:
        lines.append(
            f'/file/read-case "{os.path.abspath(os.path.expanduser(input_path))}"'
        )
      if script_or_journal.strip():
        lines.append(script_or_journal.strip())
      if not any("exit" in ln.lower() for ln in lines):
        lines.append("/exit yes")
      pathlib.Path(journal_path).write_text(
          ("\n".join(lines) + "\n").lstrip("\ufeff"), encoding="utf-8"
      )
      cmd = [bin_path, "3ddp", "-g", f"-t{cores}", "-i", journal_path]

    try:
      proc, wall_s = self._run_local_subprocess(
          cmd, run_dir, timeout_s, solver=solver_key
      )
    except _LocalSubprocessError as err:
      return err.payload

    log_text = proc.stdout
    if os.path.isfile(out_path):
      try:
        log_text = pathlib.Path(out_path).read_text(
            encoding="utf-8", errors="replace"
        )
      except OSError:
        pass
    else:
      pathlib.Path(out_path).write_text(log_text, encoding="utf-8")

    parsed = (
        _parse_mapdl_output(log_text)
        if norm_solver == "mechanical"
        else _parse_fluent_transcript(log_text)
    )
    out_ansys: dict[str, Any] = {
        "status": "ok" if proc.returncode == 0 else "error",
        "strict_real_solve": STRICT_REAL_SOLVE,
        "solver": solver_key,
        "analysis_type": analysis_type,
        "returncode": proc.returncode,
        "wall_time_s": wall_s,
        "command": cmd,
        "run_dir": run_dir,
        "output_log": out_path,
        "parsed_metrics": parsed,
        "log_tail": log_text[-3000:],
        "stdout_tail": (proc.stdout or "")[-2000:],
        "stderr_tail": (proc.stderr or "")[-1000:],
    }
    self._attach_cae_fea_trust(
        out_ansys,
        solver_key,
        log_text=log_text,
        parsed_metrics=parsed,
        applied_force_n=applied_force_n,
        yield_strength_mpa=yield_strength_mpa,
    )
    if proc.returncode != 0:
      out_ansys.update(
          _classify_cae_solver_failure(
              solver_key,
              proc.stdout or "",
              proc.stderr or "",
              log_text,
              returncode=proc.returncode,
          )
      )
    return out_ansys

  def abaqus_or_floefd_run(
      self,
      solver: str = "abaqus",
      input_path: str = "",
      job_name: str = "gemcad_job",
      cpus: int = 4,
      extra_args: str = "",
      run_on: str = "auto",
      timeout_s: float = 600.0,
      async_mode: bool = False,
      action: str = "run",
      job_id: str = "",
      applied_force_n: Sequence[float] | None = None,
      yield_strength_mpa: float | None = None,
  ) -> dict[str, Any]:
    r"""Runs real SIMULIA Abaqus (`abaqus job=...`) or Simcenter FloEFD.

    Abaqus directly accepts `.inp` decks compatible with GemCAD's CalculiX/Gmsh
    pipeline and parses the real `.sta` completion log; FloEFD executes batch
    CFD solves (`submit_floefd` / `efdsolver`) and parses thermal/pressure logs.
    Supports both local Linux execution and paired Windows dispatch
    (`run_on='windows'`, or auto-selected on Windows paths like
    `C:\Temp\...\GEN_L4_01_base.inp`), plus detached `async_mode=True` with
    `action='status'` / `'cancel'`. Pass `applied_force_n` +
    `yield_strength_mpa` on structural runs for automatic `fea_trust`
    reaction-balance and safety-factor gating.

    Args:
      solver: `'abaqus'` or `'floefd'`.
      input_path: Path to `.inp` deck (for Abaqus) or `.fld`/project file (for
        FloEFD), on Linux or Windows (`C:\...`).
      job_name: Alphanumeric Abaqus/FloEFD job identifier.
      cpus: Number of solver CPU cores (`>= 1`).
      extra_args: Optional extra CLI flags split via `shlex.split`.
      run_on: `'auto'` (default; auto-routes Windows paths and missing local
        binaries to paired Windows), `'local'`, or `'windows'`.
      timeout_s: Execution timeout in seconds.
      async_mode: If True on Windows, launches the solver detached and returns
        immediately with `job_id`, `pid`, and `.sta`/log paths for polling.
      action: `'run'` (default), `'status'` (poll an async `job_id`), or
        `'cancel'` (stop an async `job_id`).
      job_id: Optional job identifier (auto-generated on `async_mode=True`,
        required for `action='status'` or `'cancel'`).
      applied_force_n: Optional applied load 3-vector `[fx, fy, fz]` in N for
        `fea_trust` reaction-equilibrium verification.
      yield_strength_mpa: Optional material yield strength in MPa for
        `fea_trust` safety-factor checks.

    Returns:
      Structured real-solver execution result dictionary.
    """
    norm_solver = (solver or "abaqus").strip().lower()
    if norm_solver in ("simulia_abaqus", "abq"):
      norm_solver = "abaqus"
    elif norm_solver in ("simcenter_floefd", "flotherm"):
      norm_solver = "floefd"
    if norm_solver not in ("abaqus", "floefd"):
      return {
          "status": "error",
          "error": (
              f"Unsupported solver {solver!r}; expected 'abaqus' or 'floefd'."
          ),
      }

    solver_key = (
        "simulia_abaqus" if norm_solver == "abaqus" else "simcenter_floefd"
    )
    action_res = self._dispatch_cae_action(
        action,
        job_id,
        solver_key,
        timeout_s,
        applied_force_n=applied_force_n,
        yield_strength_mpa=yield_strength_mpa,
    )
    if action_res is not None:
      return action_res

    if not input_path.strip():
      return {
          "status": "error",
          "error": f"Required input file not found: {input_path!r}",
      }

    exec_target, cfg = self._resolve_execution_target(
        run_on, input_path, solver_key
    )
    safe_job = _SAFE_ID_RE.sub("_", (job_name or "gemcad_job").strip()) or "job"
    cores = max(1, int(cpus))
    extra_tokens = shlex.split(extra_args) if extra_args.strip() else []

    if exec_target == "windows":
      eff_job_id = (
          job_id.strip()
          or f"{norm_solver}_{safe_job}_{int(time.time() * 1000)}"
      )
      if re.search(r'[&|<>^%!"\r\n]', str(input_path or "")):
        return {
            "status": "error",
            "error_code": "invalid_input",
            "strict_real_solve": STRICT_REAL_SOLVE,
            "solver": solver_key,
            "error": (
                "input_path contains unsupported cmd.exe metacharacters: "
                f"{input_path!r}"
            ),
        }
      bad_extra_all = [
          tok for tok in extra_tokens if re.search(r'[&|<>^%!"\r\n]', tok)
      ]
      if bad_extra_all:
        return {
            "status": "error",
            "error_code": "invalid_input",
            "strict_real_solve": STRICT_REAL_SOLVE,
            "solver": solver_key,
            "error": (
                "extra_args contains unsupported cmd.exe metacharacters: "
                f"{bad_extra_all[0]!r}"
            ),
        }
      if norm_solver == "abaqus":
        extra_ps_items = ", ".join(
            _ps_single_quote(tok) for tok in extra_tokens
        )
        out_name = f"{safe_job}.sta"
        base_args = (
            f"@({_ps_single_quote(f'job={safe_job}')}, "
            "('input=' + $inputPath), "
            f"{_ps_single_quote(f'cpus={cores}')}, 'interactive'"
        )
        build_args_ps = (
            f"$argList = {base_args}"
            + (f", {extra_ps_items}" if extra_ps_items else "")
            + ");"
        )
        args_spec = {
            "mode": "abaqus",
            "job_name": safe_job,
            "cpus": cores,
            "extra_tokens": list(extra_tokens),
        }
      else:
        is_continue = any(
            tok.lower() in ("--continue", "/continue") for tok in extra_tokens
        )
        remaining_tokens = [
            tok
            for tok in extra_tokens
            if tok.lower() not in ("--continue", "/continue")
        ]
        extra_ps_items = ", ".join(
            _ps_single_quote(tok) for tok in remaining_tokens
        )
        mode_ps = "'/s', '/continue'" if is_continue else "'/m', '/s'"
        out_name = "gemcad_floefd.log"
        build_args_ps = script_loader.render_powershell_template(
            "cae_floefd_args.ps1",
            {
                "__WIN_JSON_MARKER__": _ps_single_quote(_WIN_JSON_MARKER),
                "__MODE_ARGS__": mode_ps,
                "__CORES__": str(cores),
                "__EXTRA_ARGS__": (
                    f", {extra_ps_items}" if extra_ps_items else ""
                ),
            },
            subdir="remote_scripts",
            anchor_file=__file__,
        )
        args_spec = {
            "mode": "floefd",
            "is_continue": is_continue,
            "cpus": cores,
            "extra_tokens": list(remaining_tokens),
        }
      return self._run_windows_cae_job(
          cfg=cfg,
          solver_key=solver_key,
          job_id=eff_job_id,
          input_path=input_path,
          output_log_filename=out_name,
          build_args_ps=build_args_ps,
          args_spec=args_spec,
          use_cmd_wrapper_for_bat=(norm_solver == "abaqus"),
          async_mode=bool(async_mode),
          timeout_s=timeout_s,
          job_name=safe_job,
          applied_force_n=applied_force_n,
          yield_strength_mpa=yield_strength_mpa,
      )

    resolution_note = ""
    if norm_solver == "floefd":
      abs_input, resolution_note, input_err = _resolve_floefd_local_input(
          input_path
      )
      if input_err:
        return {
            "status": "error",
            "strict_real_solve": STRICT_REAL_SOLVE,
            "solver": solver_key,
            "input_path": input_path,
            "error": input_err,
        }
    else:
      if not os.path.exists(os.path.expanduser(input_path)):
        return {
            "status": "error",
            "error": f"Required input file not found: {input_path!r}",
        }
      abs_input = os.path.abspath(os.path.expanduser(input_path))

    bin_path = _find_local_binary(solver_key)
    if not bin_path:
      return {
          "status": "unavailable",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": solver_key,
          "input_path": abs_input,
          "error": (
              f"Real `{solver_key}` executable not found on this host (strict"
              " real-solve mode refuses synthetic numbers)."
          ),
          "remediation": PROVISIONING_LINKS[solver_key],
      }

    lic_err = _check_local_cae_license_reachable(solver_key, bin_path=bin_path)
    if lic_err is not None:
      return lic_err

    run_dir = os.path.join(
        self._scratch_dir, f"{norm_solver}_{safe_job}_{int(time.time() * 1000)}"
    )
    os.makedirs(run_dir, exist_ok=True)
    exec_cwd = run_dir

    if norm_solver == "abaqus":
      cmd = [
          bin_path,
          f"job={safe_job}",
          f"input={abs_input}",
          f"cpus={cores}",
          "interactive",
          *extra_tokens,
      ]
    else:
      cmd = _build_floefd_local_command(
          bin_path, abs_input, cores, extra_tokens
      )
      if abs_input.lower().endswith(".xmlconfig"):
        xml_parent = os.path.dirname(abs_input)
        if os.path.isdir(xml_parent):
          exec_cwd = xml_parent

    solve_start_epoch_s = time.time()
    try:
      proc, wall_s = self._run_local_subprocess(
          cmd, exec_cwd, timeout_s, solver=solver_key
      )
    except _LocalSubprocessError as err:
      return err.payload

    artifacts = sorted(
        os.path.join(exec_cwd, fname)
        for fname in os.listdir(exec_cwd)
        if os.path.isfile(os.path.join(exec_cwd, fname))
    )
    parsed: dict[str, Any]
    local_log_text = ""
    info_json_path = ""
    if norm_solver == "abaqus":
      sta_path = os.path.join(exec_cwd, f"{safe_job}.sta")
      dat_path = os.path.join(exec_cwd, f"{safe_job}.dat")
      local_log_text = (
          pathlib.Path(sta_path).read_text(encoding="utf-8", errors="replace")
          if os.path.isfile(sta_path)
          else proc.stdout
      )
      abaqus_dat_text = (
          pathlib.Path(dat_path).read_text(encoding="utf-8", errors="replace")
          if os.path.isfile(dat_path)
          else ""
      )
      parsed = _parse_abaqus_status_file(local_log_text)
    else:
      abaqus_dat_text = ""
      info_json_data = None
      if proc.returncode == 0:
        info_json_path, info_json_data = _find_newest_floefd_info_json(
            [exec_cwd, run_dir], min_mtime_s=solve_start_epoch_s - 1.0
        )
      parsed = _parse_floefd_log(
          (proc.stdout or "") + "\n" + (proc.stderr or ""),
          info_json_data=info_json_data,
      )

    failed_oom = bool(parsed.get("oom_killed"))
    out_abq: dict[str, Any] = {
        "status": (
            "ok" if (proc.returncode == 0 and not failed_oom) else "error"
        ),
        "strict_real_solve": STRICT_REAL_SOLVE,
        "solver": solver_key,
        "job_name": safe_job,
        "returncode": proc.returncode,
        "wall_time_s": wall_s,
        "command": cmd,
        "run_dir": exec_cwd,
        "artifacts": artifacts,
        "parsed_metrics": parsed,
        "log_tail": local_log_text[-3000:],
        "stdout_tail": (proc.stdout or "")[-2000:],
        "stderr_tail": (proc.stderr or "")[-1000:],
    }
    self._attach_cae_fea_trust(
        out_abq,
        solver_key,
        log_text=local_log_text,
        dat_text=abaqus_dat_text,
        parsed_metrics=parsed,
        applied_force_n=applied_force_n,
        yield_strength_mpa=yield_strength_mpa,
    )
    if norm_solver == "floefd":
      out_abq["resolved_xmlconfig"] = abs_input
      if resolution_note:
        out_abq["resolution_note"] = resolution_note
      if info_json_path:
        out_abq["info_json_path"] = info_json_path
    if proc.returncode != 0 or failed_oom:
      out_abq.update(
          _classify_cae_solver_failure(
              solver_key,
              proc.stdout or "",
              proc.stderr or "",
              local_log_text,
              returncode=proc.returncode,
          )
      )
    return out_abq

  def comsol_or_matlab_batch_run(
      self,
      solver: str = "matlab",
      script_code: str = "",
      input_file: str = "",
      output_file: str = "",
      extra_args: str = "",
      run_on: str = "auto",
      timeout_s: float = 600.0,
      async_mode: bool = False,
      action: str = "run",
      job_id: str = "",
  ) -> dict[str, Any]:
    r"""Runs real `comsol batch` or `matlab -batch` multiphysics/controls jobs.

    Supports both local Linux execution and paired Windows dispatch
    (`run_on='windows'`, or automatically via `run_on='auto'` when local
    binaries are absent on Linux and a Windows host/uplink is configured), plus
    detached `async_mode=True` with `action='status'` / `'cancel'`.

    Args:
      solver: `'matlab'` or `'comsol'`.
      script_code: MATLAB `.m` script code to execute in `-batch` mode (when
        `solver='matlab'`). Scripts may print `GEMCAD_RESULT_JSON:<json>` for
        structured result extraction.
      input_file: Input `.mph` model (required for `'comsol'`) or `.m` file (for
        `'matlab'`). May be a Linux path or Windows path (`C:\\...`).
      output_file: Optional output `.mph` file path for COMSOL batch runs.
      extra_args: Optional extra CLI flags split via `shlex.split`.
      run_on: `'auto'` (default; routes Windows paths or missing local binaries
        to paired Windows when configured), `'local'`, or `'windows'`.
      timeout_s: Execution timeout in seconds.
      async_mode: If True on Windows, launches the job detached and returns
        immediately with `job_id`, `pid`, and log paths for polling.
      action: `'run'` (default), `'status'` (poll an async `job_id`), or
        `'cancel'` (stop an async `job_id`).
      job_id: Optional job identifier (auto-generated on `async_mode=True`,
        required for `action='status'` or `'cancel'`).

    Returns:
      Structured batch execution result with stdout, parsed JSON payload, and
      generated artifact paths.
    """
    norm_solver = (solver or "matlab").strip().lower()
    if norm_solver in ("comsol_multiphysics",):
      norm_solver = "comsol"
    elif norm_solver in ("simulink", "matlab_simulink"):
      norm_solver = "matlab"
    if norm_solver not in ("comsol", "matlab"):
      return {
          "status": "error",
          "error": (
              f"Unsupported solver {solver!r}; expected 'comsol' or 'matlab'."
          ),
      }

    action_res = self._dispatch_cae_action(
        action,
        job_id,
        norm_solver,
        timeout_s,
        attach_matlab_structured_result=(norm_solver == "matlab"),
    )
    if action_res is not None:
      return action_res

    if norm_solver == "comsol" and not input_file.strip():
      return {
          "status": "error",
          "error": (
              "COMSOL batch requires an existing `.mph` `input_file`:"
              f" {input_file!r}"
          ),
      }
    if (
        norm_solver == "matlab"
        and not script_code.strip()
        and not input_file.strip()
    ):
      return {
          "status": "error",
          "error": (
              "MATLAB batch requires `script_code` or an existing `.m`"
              " `input_file`."
          ),
      }

    exec_target, cfg = self._resolve_execution_target(
        run_on, input_file, norm_solver
    )
    extra_tokens = shlex.split(extra_args) if extra_args.strip() else []

    if exec_target == "windows":
      eff_job_id = job_id.strip() or f"{norm_solver}_{int(time.time() * 1000)}"
      extra_ps_items = ", ".join(_ps_single_quote(tok) for tok in extra_tokens)
      if norm_solver == "comsol":
        win_out_file = (
            output_file.strip()
            if output_file.strip() and _is_windows_path(output_file)
            else ""
        )
        win_out_expr = (
            _ps_single_quote(win_out_file)
            if win_out_file
            else "Join-Path $runDir 'gemcad_comsol_solved.mph'"
        )
        build_args_ps = (
            f"$outPath = {win_out_expr};"
            "$argList = @('batch', '-inputfile', $inputPath, '-outputfile',"
            " $outPath"
            + (f", {extra_ps_items}" if extra_ps_items else "")
            + ");"
        )
        out_batch = self._run_windows_cae_job(
            cfg=cfg,
            solver_key="comsol",
            job_id=eff_job_id,
            input_path=input_file,
            build_args_ps=build_args_ps,
            args_spec={
                "mode": "comsol",
                "output_file": win_out_file,
                "extra_tokens": list(extra_tokens),
            },
            async_mode=async_mode,
            timeout_s=timeout_s,
            job_name=eff_job_id,
        )
      else:
        win_log_name = "gemcad_matlab.log"
        if script_code.strip():
          deck_name = "gemcad_batch_script.m"
          deck_text = script_code.strip() + "\n"
          deck_input_path = ""
          build_args_ps = (
              "$outLog = Join-Path $runDir 'gemcad_matlab.log';"
              "$argList = @('-sd', $runDir, '-batch', 'gemcad_batch_script',"
              " '-logfile', $outLog"
              + (f", {extra_ps_items}" if extra_ps_items else "")
              + ");"
          )
        else:
          # Invoke arbitrary `.m` filenames via a fixed identifier wrapper.
          deck_name = "gemcad_batch_runner.m"
          deck_text = ""
          deck_input_path = input_file
          build_args_ps = (
              '$escapedIn = ($inputPath -replace "\'", "\'\'");$runnerPath ='
              " Join-Path $runDir 'gemcad_batch_runner.m';$runnerBody ="
              ' "run(\'" + $escapedIn + "\');`r`n";'
              + _build_ps_write_text_var("$runnerPath", "$runnerBody")
              + "$outLog = Join-Path $runDir 'gemcad_matlab.log';$argList ="
              " @('-sd', $runDir, '-batch', 'gemcad_batch_runner', '-logfile',"
              " $outLog"
              + (f", {extra_ps_items}" if extra_ps_items else "")
              + ");"
          )
        out_batch = self._run_windows_cae_job(
            cfg=cfg,
            solver_key="matlab",
            job_id=eff_job_id,
            input_path=deck_input_path,
            inline_deck_filename=deck_name if deck_text else "",
            inline_deck_text=deck_text,
            output_log_filename=win_log_name,
            build_args_ps=build_args_ps,
            args_spec={
                "mode": "matlab",
                "has_inline_script": bool(script_code.strip()),
                "extra_tokens": list(extra_tokens),
            },
            async_mode=async_mode,
            timeout_s=timeout_s,
            job_name=eff_job_id,
        )
        out_batch["structured_result"] = self._extract_matlab_structured_result(
            out_batch
        )
      return out_batch

    if norm_solver == "comsol":
      if not os.path.exists(os.path.expanduser(input_file)):
        return {
            "status": "error",
            "error": (
                f"COMSOL batch requires an existing `.mph` `input_file`:"
                f" {input_file!r}"
            ),
        }
    elif not script_code.strip() and not os.path.exists(
        os.path.expanduser(input_file)
    ):
      return {
          "status": "error",
          "error": (
              "MATLAB batch requires `script_code` or an existing `.m`"
              " `input_file`."
          ),
      }

    bin_path = _find_local_binary(norm_solver) if run_on != "windows" else ""
    if not bin_path:
      return {
          "status": "unavailable",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver": norm_solver,
          "error": (
              f"Real `{norm_solver}` binary not found on this host (strict"
              " real-solve mode refuses synthetic output)."
          ),
          "remediation": PROVISIONING_LINKS[norm_solver],
      }

    lic_err = _check_local_cae_license_reachable(norm_solver, bin_path=bin_path)
    if lic_err is not None:
      return lic_err

    run_dir = os.path.join(
        self._scratch_dir, f"{norm_solver}_batch_{int(time.time() * 1000)}"
    )
    os.makedirs(run_dir, exist_ok=True)

    if norm_solver == "comsol":
      abs_in = os.path.abspath(os.path.expanduser(input_file))
      abs_out = (
          os.path.abspath(os.path.expanduser(output_file))
          if output_file.strip()
          else os.path.join(run_dir, f"solved_{os.path.basename(abs_in)}")
      )
      cmd = [
          bin_path,
          "batch",
          "-inputfile",
          abs_in,
          "-outputfile",
          abs_out,
          *extra_tokens,
      ]
    else:
      if script_code.strip():
        script_path = os.path.join(run_dir, "gemcad_batch_script.m")
        pathlib.Path(script_path).write_text(
            script_code.strip() + "\n", encoding="utf-8"
        )
      else:
        script_path = os.path.abspath(os.path.expanduser(input_file))
      escaped_path = script_path.replace("'", "''")
      cmd = [
          bin_path,
          "-batch",
          f"run('{escaped_path}')",
          *extra_tokens,
      ]

    try:
      proc, wall_s = self._run_local_subprocess(
          cmd, run_dir, timeout_s, solver=norm_solver
      )
    except _LocalSubprocessError as err:
      return err.payload

    structured_result = self._extract_gemcad_result_json(proc.stdout or "")

    artifacts = sorted(
        os.path.join(run_dir, fname)
        for fname in os.listdir(run_dir)
        if os.path.isfile(os.path.join(run_dir, fname))
    )
    out_batch: dict[str, Any] = {
        "status": "ok" if proc.returncode == 0 else "error",
        "strict_real_solve": STRICT_REAL_SOLVE,
        "solver": norm_solver,
        "returncode": proc.returncode,
        "wall_time_s": wall_s,
        "command": cmd,
        "run_dir": run_dir,
        "artifacts": artifacts,
        "structured_result": structured_result,
        "stdout_tail": (proc.stdout or "")[-2500:],
        "stderr_tail": (proc.stderr or "")[-1000:],
    }
    if proc.returncode != 0:
      out_batch.update(
          _classify_cae_solver_failure(
              norm_solver,
              proc.stdout or "",
              proc.stderr or "",
              returncode=proc.returncode,
          )
      )
    return out_batch

  def _inspect_local_ifc_file(self, ifc_path: pathlib.Path) -> dict[str, Any]:
    """Inspects a local `.ifc` file via `ifcopenshell` or ISO-16739 text parser."""
    if (
        "ifcopenshell" in sys.modules
        or importlib.util.find_spec("ifcopenshell") is not None
    ):
      import ifcopenshell  # type: ignore[import-not-found]  # pylint: disable=g-import-not-at-top

      model = ifcopenshell.open(str(ifc_path))
      return {
          "parser": "ifcopenshell",
          "ifc_schema": getattr(model, "schema", ""),
          "projects": [
              getattr(x, "Name", "") for x in model.by_type("IfcProject")
          ],
          "buildings": [
              getattr(x, "Name", "") for x in model.by_type("IfcBuilding")
          ],
          "storey_count": len(model.by_type("IfcBuildingStorey")),
          "space_count": len(model.by_type("IfcSpace")),
          "element_count": len(model.by_type("IfcElement")),
      }
    if _probe_python_module("ifcopenshell"):
      venv_ifc = _run_cad_venv_python_json(
          _IFC_VENV_INSPECT_PY, [str(ifc_path.resolve())]
      )
      if (
          isinstance(venv_ifc, dict)
          and venv_ifc.get("parser") == "ifcopenshell"
      ):
        return venv_ifc
    return _parse_ifc_text_metadata(ifc_path)

  def _handle_bim_job_status_or_cancel(
      self,
      *,
      action: str,
      job_id: str,
      timeout_s: float,
  ) -> dict[str, Any]:
    """Polls or cancels an async BIM export job (Windows Revit/Navisworks or APS)."""
    clean_id = (job_id or "").strip()
    if not clean_id:
      return {
          "status": "error",
          "action": action,
          "error": f"Provide `job_id` when `action={action!r}`.",
      }
    if clean_id.startswith("aps:"):
      model_urn = clean_id[len("aps:") :].strip()
      if not model_urn or not re.fullmatch(r"[A-Za-z0-9_-]+", model_urn):
        return {
            "status": "error",
            "action": action,
            "backend": "aps",
            "job_id": clean_id,
            "error": (
                f"Invalid APS job URN {model_urn!r}; expected unpadded"
                " base64url characters (`^[A-Za-z0-9_-]+$`)."
            ),
        }
      if action == "cancel":
        return {
            "status": "ok",
            "action": "cancel",
            "backend": "aps",
            "job_id": clean_id,
            "cancelled": False,
            "note": (
                "Autodesk APS Model Derivative cloud translations cannot be"
                " cancelled once queued; transient OSS inputs expire"
                " automatically after 24 hours."
            ),
        }
      rec = self._load_job_record(clean_id) or {}
      fmt = str(rec.get("export_format") or "ifc")
      dest_str = str(rec.get("output_path") or "")
      dest = (
          pathlib.Path(dest_str)
          if dest_str
          else pathlib.Path(self._scratch_dir) / "aps_exports" / f"model.{fmt}"
      )
      poll_res = bim_aps_client.poll_aps_translation(
          model_urn=model_urn,
          export_format=fmt,
          dest_path=dest,
          timeout_s=timeout_s,
      )
      if (
          poll_res.get("status") == "ok"
          and fmt == "ifc"
          and dest.is_file()
          and dest.stat().st_size > 0
      ):
        poll_res["exported_ifc_inspection"] = self._inspect_local_ifc_file(dest)
      return poll_res

    return self._poll_or_cancel_windows_cae_job(
        action=action,
        job_id=clean_id,
        solver_key="revit",
        timeout_s=timeout_s,
    )

  def _run_bim_export(
      self,
      *,
      result: dict[str, Any],
      file_info: dict[str, Any],
      file_path: str,
      is_win_input: bool,
      local_path: pathlib.Path | None,
      ext: str,
      export_format: str,
      output_path: str,
      ifc_version: str,
      backend: str,
      async_mode: bool,
      job_id: str,
      timeout_s: float,
  ) -> dict[str, Any]:
    """Executes real BIM export via Windows Revit/Navisworks or opt-in APS."""
    norm_fmt = (export_format or "ifc").strip().lower()
    norm_backend = (backend or "auto").strip().lower()
    if norm_backend not in ("auto", "revit", "navisworks", "aps"):
      result["status"] = "error"
      result["error"] = (
          f"Unsupported BIM export backend {backend!r}; expected 'auto',"
          " 'revit', 'navisworks', or 'aps'."
      )
      result["file_info"] = file_info
      return result

    if norm_backend == "aps":
      if local_path is None or not local_path.is_file():
        result["status"] = "error"
        result["error"] = (
            "APS Model Derivative translation requires a readable local input"
            f" file, not remote path {file_path!r}."
        )
        result["file_info"] = file_info
        return result
      aps_res = bim_aps_client.start_aps_translation(
          file_path=local_path,
          export_format=norm_fmt,
          output_path=output_path,
          scratch_dir=self._scratch_dir,
          async_mode=async_mode,
          timeout_s=timeout_s,
      )
      if aps_res.get("status") == "running" and aps_res.get("job_id"):
        self._save_job_record(
            str(aps_res["job_id"]),
            {
                "solver": "aps",
                "export_format": norm_fmt,
                "output_path": str(aps_res.get("output_path") or ""),
                "urn": str(aps_res.get("urn") or ""),
                "started_epoch_s": time.time(),
            },
        )
      if (
          aps_res.get("status") == "ok"
          and norm_fmt == "ifc"
          and aps_res.get("output_path")
      ):
        out_p = pathlib.Path(str(aps_res["output_path"]))
        if out_p.is_file() and out_p.stat().st_size > 0:
          aps_res["exported_ifc_inspection"] = self._inspect_local_ifc_file(
              out_p
          )
      result.update(aps_res)
      result["file_info"] = file_info
      return result

    cfg = self._load_cfg()
    is_local_win = bool(getattr(cfg, "is_local_windows", False))
    has_win_target = (
        is_local_win or bool(cfg.windows_host) or _has_active_windows_uplink()
    )
    if not has_win_target:
      result["status"] = "unavailable"
      result["error"] = (
          "Revit/Navisworks batch export requires a paired Windows workstation"
          " with Autodesk Revit or Navisworks installed (run"
          " `gemcad_setup(adapter='autodesk', workstation='<host>')`), or pass"
          " `backend='aps'` for explicit opt-in Autodesk Platform Services"
          " cloud translation (non-confidential files only)."
      )
      result["file_info"] = file_info
      return result

    safe_job_id = (
        _SAFE_ID_RE.sub("_", (job_id or "").strip())[:40]
        or f"bim_{int(time.time() * 1000)}"
    )
    bim_cfg: dict[str, Any] = {
        "marker": _WIN_JSON_MARKER,
        "input_path": (
            file_path.strip() if (is_win_input or is_local_win) else ""
        ),
        "export_format": norm_fmt,
        "ifc_version": (ifc_version or "IFC4").strip(),
        "output_path": (output_path or "").strip(),
        "backend": norm_backend,
        "async_mode": bool(async_mode),
        "timeout_s": float(timeout_s),
        "job_id": safe_job_id,
    }
    if not is_win_input and not is_local_win and local_path is not None:
      fsize = local_path.stat().st_size
      if fsize > _MAX_BIM_INLINE_STAGE_BYTES:
        result["status"] = "error"
        result["error"] = (
            f"Local file {file_path!r} ({fsize} bytes) exceeds"
            f" {_MAX_BIM_INLINE_STAGE_BYTES // (1024 * 1024)} MiB inline"
            " Windows staging limit. Copy the model to your paired Windows"
            r" host (e.g. `C:\rvt\model.rvt`) and pass that Windows path, or"
            " pass `backend='aps'` for non-confidential cloud translation."
        )
        result["file_info"] = file_info
        return result
      bim_cfg["input_filename"] = local_path.name
      bim_cfg["input_b64"] = base64.b64encode(local_path.read_bytes()).decode(
          "ascii"
      )

    rendered_py = script_loader.render_python_script(
        "bim_windows_export.py",
        config=bim_cfg,
        subdir="remote_scripts",
        anchor_file=__file__,
        preamble_sources=(
            script_loader.load_script_source(
                "win32_process_enum.py",
                subdir="remote_scripts",
                anchor_file=__file__,
            ),
            license_preflight.get_license_preflight_preamble_source(),
        ),
    )
    if (
        norm_backend == "navisworks"
        or ext in (".nwd", ".nwc")
        or norm_fmt == "nwd"
    ):
      solver_label = "navisworks"
    else:
      solver_label = "revit"
    rem = _run_windows_bim_python(
        cfg,
        rendered_py,
        timeout_s=(
            min(60.0, float(timeout_s)) + 30.0
            if async_mode
            else float(timeout_s) + 30.0
        ),
    )
    if not rem.get("available") or rem.get("timed_out"):
      bridge_err = self._windows_bridge_unavailable_response(
          solver_key=solver_label,
          cfg=cfg,
          rem=rem,
          input_path=file_path,
      )
      result.update(bridge_err)
      result["file_info"] = file_info
      return result

    raw_stdout = str(rem.get("stdout") or "")
    raw_stderr = str(rem.get("stderr") or "").strip()
    rem_rc = int(rem.get("returncode", 0) or 0)
    parsed_bim = _extract_marked_json(raw_stdout)
    if parsed_bim is None:
      # Backward-compatible handling if a probe returned a bare executable path.
      plain = raw_stdout.strip()
      if rem_rc != 0 or (not plain and raw_stderr):
        detail = raw_stderr[-500:] or plain[:300] or f"exit code {rem_rc}"
        result["status"] = "error"
        result["returncode"] = rem_rc
        result["error"] = (
            f"Windows {solver_label} export helper failed (rc={rem_rc}):"
            f" {detail}"
        )
        result["file_info"] = file_info
        return result
      if ext in (".nwd", ".nwc") or solver_label == "navisworks":
        file_info["windows_navisworks_exe"] = plain
        file_info["requested_export_format"] = norm_fmt
        if not plain:
          result["status"] = "unavailable"
          result["error"] = (
              "Autodesk Navisworks Roamer.exe not found on paired Windows host"
              f" `{cfg.windows_host}`."
          )
        elif "freedom" in plain.lower():
          file_info["navisworks_edition"] = "freedom_viewer_only"
          result["status"] = "unavailable"
          result["error"] = (
              "Only Navisworks Freedom (read-only viewer) was found on"
              f" `{cfg.windows_host}`; batch export requires Navisworks Manage"
              " or Simulate."
          )
        else:
          result["status"] = "error"
          result["error"] = (
              "Unexpected non-JSON output from Windows Navisworks export:"
              f" {plain[:300]}"
          )
      else:
        file_info["windows_revit_exe"] = plain
        file_info["requested_export_format"] = norm_fmt
        if not plain:
          result["status"] = "unavailable"
          result["error"] = (
              "Autodesk Revit.exe not found on paired Windows host"
              f" `{cfg.windows_host}`."
          )
        else:
          result["status"] = "error"
          result["error"] = (
              "Failed to parse Windows Revit export JSON response:"
              f" {plain[:300]}"
          )
      result["file_info"] = file_info
      return result

    # Merge structured Windows export result into both top-level and file_info.
    for key in (
        "windows_revit_exe",
        "windows_navisworks_exe",
        "navisworks_edition",
        "revit_year",
        "requested_export_format",
        "runner_used",
        "ready_script_path",
    ):
      if key in parsed_bim and parsed_bim[key] not in ("", None):
        file_info[key] = parsed_bim[key]

    result.update(parsed_bim)
    result["execution_host"] = "windows"
    result["windows_host"] = rem.get("windows_host", cfg.windows_host or "")
    result["strict_real_solve"] = STRICT_REAL_SOLVE
    result["file_info"] = file_info

    if parsed_bim.get("status") == "running" and parsed_bim.get("job_id"):
      raw_cleanup = parsed_bim.get("cleanup_paths") or []
      cleanup_paths = (
          [str(p) for p in raw_cleanup if str(p or "").strip()]
          if isinstance(raw_cleanup, (list, tuple))
          else []
      )
      self._save_job_record(
          str(parsed_bim["job_id"]),
          {
              "solver": str(parsed_bim.get("backend") or solver_label),
              "pid": int(parsed_bim.get("pid") or 0),
              "solver_exe": str(parsed_bim.get("solver_exe") or ""),
              "run_dir": str(parsed_bim.get("run_dir") or ""),
              "output_dir": str(parsed_bim.get("output_dir") or ""),
              "expected_output_path": str(
                  parsed_bim.get("expected_output_path") or ""
              ),
              "output_base_name": str(parsed_bim.get("output_base_name") or ""),
              "input_path": str(
                  parsed_bim.get("resolved_input_path") or file_path.strip()
              ),
              "export_format": norm_fmt,
              "cleanup_paths": cleanup_paths,
              "output_log": str(parsed_bim.get("output_log") or ""),
              "stdout_log": str(parsed_bim.get("stdout_log") or ""),
              "stderr_log": str(parsed_bim.get("stderr_log") or ""),
              "started_epoch_s": time.time(),
              "windows_started_epoch_s": float(
                  parsed_bim.get("windows_started_epoch_s") or 0.0
              ),
          },
      )
    elif (
        parsed_bim.get("status") == "ok"
        and is_local_win
        and norm_fmt == "ifc"
        and parsed_bim.get("output_path")
    ):
      out_p = pathlib.Path(str(parsed_bim["output_path"]))
      if out_p.is_file() and out_p.stat().st_size > 0:
        result["exported_ifc_inspection"] = self._inspect_local_ifc_file(out_p)
    return result

  def revit_or_bim360_inspect(
      self,
      file_path: str = "",
      bim360_project_url: str = "",
      action: str = "inspect",
      export_format: str = "ifc",
      output_path: str = "",
      ifc_version: str = "IFC4",
      backend: str = "auto",
      async_mode: bool = False,
      job_id: str = "",
      timeout_s: float = 300.0,
  ) -> dict[str, Any]:
    r"""Inspects `.ifc`/`.rvt`/`.nwd` BIM files and runs real BIM exports.

    Uses real `ifcopenshell` (when installed) or deterministic ISO-16739 STEP
    IFC parsing for `.ifc` files, validates `.rvt`/`.nwd` headers, executes
    real batch exports on local/paired Windows hosts (Autodesk Revit via
    `pyrevit`, `BatchRvt`, or native Revit journal + compiled C# add-in;
    Autodesk Navisworks Manage/Simulate via `FileToolsTaskRunner.exe`) or via
    explicit opt-in Autodesk Platform Services (`backend='aps'`) Model
    Derivative translation, and extracts BIM 360 / ACC URL metadata.

    Args:
      file_path: Optional local or Windows (`C:\\...`) path to an `.ifc`,
        `.rvt`, `.rfa`, `.nwd`, or `.nwc` BIM model.
      bim360_project_url: Optional Autodesk BIM 360 / ACC project URL.
      action: `'inspect'` (default), `'export_journal'` / `'export'` (run real
        BIM conversion), `'status'` (poll async `job_id`), or `'cancel'`.
      export_format: Target export format for export actions (`'ifc'`, `'dwg'`,
        `'dxf'`, `'nwc'`, or `'nwd'`).
      output_path: Optional destination file or directory path for exported
        artifacts.
      ifc_version: Target IFC schema version for Revit IFC export (`'IFC4'`,
        `'IFC4RV'`, `'IFC4DTV'`, `'IFC2x3'`, `'IFC2x3CV2'`, `'IFC2x3BFM'`,
        `'IFC2x2'`, or `'Default'`).
      backend: Export engine selector (`'auto'` uses local/paired Windows
        Revit/Navisworks and never auto-uploads to cloud; `'revit'`,
        `'navisworks'`, or explicit opt-in `'aps'` for APS Model Derivative).
      async_mode: If True on export actions, returns immediately with a `job_id`
        for polling via `action='status'`.
      job_id: Async job identifier (optional on export; required on `'status'`
        and `'cancel'`).
      timeout_s: Timeout in seconds for export or status operations.

    Returns:
      Structured BIM metadata, export execution status, and verified artifact
      details.
    """
    norm_action = (action or "inspect").strip().lower()
    if norm_action in ("status", "cancel"):
      return self._handle_bim_job_status_or_cancel(
          action=norm_action,
          job_id=job_id,
          timeout_s=timeout_s,
      )
    if norm_action not in ("inspect", "export_journal", "export"):
      return {
          "status": "error",
          "error": (
              f"Unsupported action {action!r}; expected 'inspect',"
              " 'export_journal', 'export', 'status', or 'cancel'."
          ),
      }
    if not file_path.strip() and not bim360_project_url.strip():
      return {
          "status": "error",
          "error": "Provide `file_path` (.ifc/.rvt/.nwd) or `bim360_project_url`.",
      }
    for _lbl, _val in (("file_path", file_path), ("output_path", output_path)):
      if any(ch in (_val or "") for ch in ("\r", "\n", "\x00")):
        return {
            "status": "error",
            "error": f"Invalid control/newline character in `{_lbl}`: {_val!r}",
        }

    result: dict[str, Any] = {
        "status": "ok",
        "action": norm_action,
    }
    if not corp_overlay.is_external_mode():
      result["google_gdc_bim360_portal"] = "docs.local"
      result["provisioning"] = PROVISIONING_LINKS["revit_bim360"]
      result["co_registered_companion"] = CO_REGISTERED_COMPANIONS[
          "autodesk_acc"
      ]
    if bim360_project_url.strip():
      result["bim360_metadata"] = _parse_bim360_url(bim360_project_url)

    if not file_path.strip():
      if norm_action in ("export", "export_journal"):
        result["status"] = "error"
        result["error"] = (
            "Provide `file_path` (.rvt/.rfa/.nwd/.nwc) when"
            f" `action={norm_action!r}`."
        )
      return result

    is_win_input = _is_windows_path(file_path)
    local_path: pathlib.Path | None = None
    if is_win_input and os.name != "nt":
      ext = pathlib.PureWindowsPath(file_path.strip()).suffix.lower()
      file_info: dict[str, Any] = {
          "path": file_path.strip(),
          "name": pathlib.PureWindowsPath(file_path.strip()).name,
          "extension": ext,
          "remote_windows_path": True,
      }
    else:
      p = pathlib.Path(os.path.expanduser(file_path))
      if not p.is_file():
        return {
            "status": "error",
            "error": f"BIM file not found: {file_path}",
        }
      local_path = p
      ext = p.suffix.lower()
      file_info = {
          "path": str(p.resolve()),
          "name": p.name,
          "extension": ext,
          "size_bytes": p.stat().st_size,
      }
      if ext == ".ifc":
        file_info["ifc_inspection"] = self._inspect_local_ifc_file(p)
      elif ext in (".rvt", ".rfa", ".nwd", ".nwc"):
        with p.open("rb") as bin_f:
          header = bin_f.read(512)
        is_ole_cfb = header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        is_navis_stream = header.startswith(b"#LcUStream-")
        if is_ole_cfb:
          file_info["binary_container"] = "ole_compound_file"
        elif is_navis_stream:
          file_info["binary_container"] = "navisworks_lcustream"
          file_info["navisworks_header"] = _parse_navisworks_header(header)
        else:
          file_info["binary_container"] = "binary_navisworks_or_other"
      else:
        file_info["note"] = (
            f"Unrecognized BIM extension {ext!r}; expected .ifc, .rvt, .rfa,"
            " .nwd, or .nwc."
        )

    if norm_action in ("export_journal", "export"):
      return self._run_bim_export(
          result=result,
          file_info=file_info,
          file_path=file_path,
          is_win_input=is_win_input,
          local_path=local_path,
          ext=ext,
          export_format=export_format,
          output_path=output_path,
          ifc_version=ifc_version,
          backend=backend,
          async_mode=async_mode,
          job_id=job_id,
          timeout_s=timeout_s,
      )

    result["file_info"] = file_info
    return result

  def rhino_or_keyshot_execute(
      self,
      tool: str = "rhino",
      input_path: str = "",
      script_code: str = "",
      output_path: str = "",
      render_width: int = 1280,
      render_height: int = 720,
      timeout_s: float = 300.0,
      run_on: str = "auto",
      async_mode: bool = False,
      action: str = "run",
      job_id: str = "",
  ) -> dict[str, Any]:
    r"""Inspects `.3dm` NURBS via `rhino3dm`/Rhino or runs headless KeyShot CMF.

    Supports both local Linux execution and paired Windows dispatch
    (`run_on='windows'`, or automatically via `run_on='auto'` when local
    binaries are absent on Linux and a Windows host/uplink is configured), plus
    detached `async_mode=True` with `action='status'` / `'cancel'`.

    Args:
      tool: `'rhino'` (OpenNURBS `.3dm` inspection or Rhino `/nosplash
        /runscript`) or `'keyshot'` (headless KeyShot Python CMF render).
      input_path: Path to `.3dm` (for Rhino) or `.step`/`.stp`/`.bip`/`.3dm`
        (for KeyShot), on Linux or Windows (`C:\\...`).
      script_code: Optional RhinoScript/Python script or KeyShot Python script.
      output_path: Optional output render PNG/EXR or exported file path.
      render_width: KeyShot render width in pixels.
      render_height: KeyShot render height in pixels.
      timeout_s: Execution timeout in seconds.
      run_on: `'auto'` (default; routes Windows paths or missing local binaries
        to paired Windows when configured), `'local'`, or `'windows'`.
      async_mode: If True on Windows, launches the job detached and returns
        immediately with `job_id`, `pid`, and log paths for polling.
      action: `'run'` (default), `'status'` (poll an async `job_id`), or
        `'cancel'` (stop an async `job_id`).
      job_id: Optional job identifier (auto-generated on `async_mode=True`,
        required for `action='status'` or `'cancel'`).

    Returns:
      Structured inspection or render execution dictionary.
    """
    norm_tool = (tool or "rhino").strip().lower()
    if norm_tool in ("rhino3d", "grasshopper", "rhino3dm"):
      norm_tool = "rhino"
    if norm_tool not in ("rhino", "keyshot"):
      return {
          "status": "error",
          "error": (
              f"Unsupported industrial design tool {tool!r}; expected 'rhino'"
              " or 'keyshot'."
          ),
      }

    action_res = self._dispatch_cae_action(action, job_id, norm_tool, timeout_s)
    if action_res is not None:
      return action_res

    norm_run_on = (run_on or "auto").strip().lower()
    is_win_input = _is_windows_path(input_path)
    if (
        input_path
        and not is_win_input
        and not os.path.exists(os.path.expanduser(input_path))
    ):
      return {
          "status": "error",
          "error": f"Input file not found: {input_path}",
      }

    if norm_tool == "rhino":
      if is_win_input:
        abs_in = input_path.strip()
      elif input_path:
        abs_in = os.path.abspath(os.path.expanduser(input_path))
      else:
        abs_in = ""
      if (
          norm_run_on != "windows"
          and not is_win_input
          and abs_in
          and not script_code.strip()
          and _probe_python_module("rhino3dm")
      ):
        if (
            "rhino3dm" in sys.modules
            or importlib.util.find_spec("rhino3dm") is not None
        ):
          import rhino3dm  # type: ignore[import-not-found]  # pylint: disable=g-import-not-at-top

          model = rhino3dm.File3dm.Read(abs_in)
          if model is None:
            return {
                "status": "error",
                "error": f"rhino3dm failed to read `.3dm` file: {abs_in}",
            }
          layers = [getattr(ly, "Name", "") for ly in model.Layers]
          obj_types: dict[str, int] = {}
          for obj in model.Objects:
            gtype = type(getattr(obj, "Geometry", obj)).__name__
            obj_types[gtype] = obj_types.get(gtype, 0) + 1
          return {
              "status": "ok",
              "tool": "rhino3dm",
              "input_path": abs_in,
              "layer_count": len(layers),
              "layers": layers[:50],
              "object_count": len(model.Objects),
              "geometry_type_counts": obj_types,
              "unit_system": str(
                  getattr(
                      model.Settings.ModelUnitSystem,
                      "name",
                      model.Settings.ModelUnitSystem,
                  )
              ),
          }
        venv_res = _run_cad_venv_python_json(
            _RHINO_3DM_VENV_INSPECT_PY, [abs_in]
        )
        if venv_res is not None:
          return venv_res

      exec_target, cfg = self._resolve_execution_target(
          run_on, input_path, "rhino"
      )
      if exec_target == "windows":
        eff_job_id = job_id.strip() or f"rhino_{int(time.time() * 1000)}"
        if script_code.strip():
          rhino_py = script_code
        else:
          read_line = (
              f"m = Rhino.FileIO.File3dm.Read(r'{abs_in}')\n"
              if abs_in
              else "m = None\n"
          )
          rhino_py = (
              "import json, Rhino\n"
              + read_line
              + "info = {'layers': len(m.Layers) if m else 0,"
              " 'objects': len(m.Objects) if m else 0}\n"
              "print('GEMCAD_RESULT_JSON:' + json.dumps(info))\n"
          )
        build_args_ps = (
            "$rsCmd = '_-RunPythonScript \"' + $deckPath + '\" _Exit';"
            "$argList = @('/nosplash', ('/runscript=' + $rsCmd));"
            "if ($inputPath) { $argList += $inputPath };"
        )
        return self._run_windows_cae_job(
            cfg=cfg,
            solver_key="rhino",
            job_id=eff_job_id,
            input_path=input_path,
            inline_deck_filename="gemcad_rhino_script.py",
            inline_deck_text=rhino_py,
            build_args_ps=build_args_ps,
            args_spec={"mode": "rhino"},
            async_mode=async_mode,
            timeout_s=timeout_s,
            job_name=eff_job_id,
        )

      rhino_bin = (
          _find_local_binary("rhino") if norm_run_on != "windows" else ""
      )
      if rhino_bin and script_code.strip():
        lic_err = _check_local_cae_license_reachable(
            "rhino", bin_path=rhino_bin
        )
        if lic_err is not None:
          return lic_err
        run_dir = os.path.join(
            self._scratch_dir, f"rhino_{int(time.time() * 1000)}"
        )
        os.makedirs(run_dir, exist_ok=True)
        script_file = os.path.join(run_dir, "gemcad_rhino_script.py")
        pathlib.Path(script_file).write_text(script_code, encoding="utf-8")
        cmd = [
            rhino_bin,
            "/nosplash",
            f'/runscript="_-RunPythonScript ""{script_file}"" _Exit"',
        ]
        if abs_in:
          cmd.append(abs_in)
        try:
          proc, _ = self._run_local_subprocess(
              cmd, run_dir, timeout_s, tool="rhino", run_dir=run_dir
          )
        except _LocalSubprocessError as err:
          return err.payload
        return {
            "status": "ok" if proc.returncode == 0 else "error",
            "strict_real_solve": STRICT_REAL_SOLVE,
            "tool": "rhino",
            "returncode": proc.returncode,
            "command": cmd,
            "run_dir": run_dir,
            "stdout_tail": (proc.stdout or "")[-2000:],
            "stderr_tail": (proc.stderr or "")[-1000:],
        }

      header_info: dict[str, Any] = {}
      if abs_in:
        raw_hdr = pathlib.Path(abs_in).read_bytes()[:64]
        header_info = {
            "path": abs_in,
            "size_bytes": os.path.getsize(abs_in),
            "is_opennurbs_3dm": b"3D Geometry File Format" in raw_hdr,
            "header_ascii": raw_hdr.decode("ascii", errors="ignore").strip(),
        }
      return {
          "status": "unavailable",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "tool": "rhino",
          "file_header": header_info,
          "error": (
              "Neither `rhino3dm` Python package nor headless `Rhino` binary is"
              " installed locally."
          ),
          "remediation": PROVISIONING_LINKS["rhino_grasshopper"],
      }

    # tool == "keyshot"
    exec_target, cfg = self._resolve_execution_target(
        run_on, input_path, "keyshot"
    )
    if exec_target == "windows":
      eff_job_id = job_id.strip() or f"keyshot_{int(time.time() * 1000)}"
      if script_code.strip():
        ks_code = script_code
        ks_build_args_ps = "$argList = @('-script', $deckPath);"
        ks_args_spec: dict[str, Any] = {"mode": "keyshot", "set_ks_env": False}
      else:
        win_out_file = (
            output_path.strip()
            if output_path.strip() and _is_windows_path(output_path)
            else ""
        )
        win_out_expr = (
            _ps_single_quote(win_out_file)
            if win_out_file
            else "Join-Path $runDir 'gemcad_keyshot_render.png'"
        )
        # Resolve `$inputPath` and `$outImg` at runtime on Windows.
        ks_code = (
            "import os, lux\nin_p = os.environ.get('GEMCAD_KS_INPUT',"
            " '').strip()\nout_p = os.environ.get('GEMCAD_KS_OUTPUT',"
            " 'gemcad_keyshot_render.png').strip()\nif in_p:\n "
            " lux.openFile(in_p)\nlux.renderImage(out_p,"
            f" width={int(render_width)}, height={int(render_height)})\n"
        )
        ks_build_args_ps = (
            "$env:GEMCAD_KS_INPUT = $inputPath;"
            f"$env:GEMCAD_KS_OUTPUT = ({win_out_expr});"
            "$argList = @('-script', $deckPath);"
        )
        ks_args_spec = {
            "mode": "keyshot",
            "set_ks_env": True,
            "output_file": win_out_file,
        }
      return self._run_windows_cae_job(
          cfg=cfg,
          solver_key="keyshot",
          job_id=eff_job_id,
          input_path=input_path,
          inline_deck_filename="gemcad_keyshot_cmf.py",
          inline_deck_text=ks_code,
          build_args_ps=ks_build_args_ps,
          args_spec=ks_args_spec,
          async_mode=async_mode,
          timeout_s=timeout_s,
          job_name=eff_job_id,
      )

    ks_bin = _find_local_binary("keyshot") if norm_run_on != "windows" else ""
    if not ks_bin:
      return {
          "status": "unavailable",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "tool": "keyshot",
          "error": (
              "Real KeyShot headless binary is not installed locally (strict"
              " real-solve mode refuses synthetic renders)."
          ),
          "remediation": PROVISIONING_LINKS["keyshot"],
      }

    lic_err = _check_local_cae_license_reachable("keyshot", bin_path=ks_bin)
    if lic_err is not None:
      return lic_err

    run_dir = os.path.join(
        self._scratch_dir, f"keyshot_{int(time.time() * 1000)}"
    )
    os.makedirs(run_dir, exist_ok=True)
    out_img = (
        os.path.abspath(os.path.expanduser(output_path))
        if output_path.strip()
        else os.path.join(run_dir, "gemcad_keyshot_render.png")
    )
    ks_script_path = os.path.join(run_dir, "gemcad_keyshot_cmf.py")
    if script_code.strip():
      ks_code = script_code
    else:
      abs_in = (
          os.path.abspath(os.path.expanduser(input_path)) if input_path else ""
      )
      ks_code = (
          "import lux\n"
          + (f"lux.openFile({abs_in!r})\n" if abs_in else "")
          + f"lux.renderImage({out_img!r}, width={int(render_width)},"
          f" height={int(render_height)})\n"
      )
    pathlib.Path(ks_script_path).write_text(ks_code, encoding="utf-8")
    cmd = [ks_bin, "-script", ks_script_path]
    try:
      proc, wall_s = self._run_local_subprocess(
          cmd, run_dir, timeout_s, tool="keyshot"
      )
    except _LocalSubprocessError as err:
      return err.payload
    return {
        "status": "ok" if proc.returncode == 0 else "error",
        "strict_real_solve": STRICT_REAL_SOLVE,
        "tool": "keyshot",
        "returncode": proc.returncode,
        "wall_time_s": wall_s,
        "command": cmd,
        "output_path": out_img,
        "output_exists": os.path.isfile(out_img),
        "stdout_tail": (proc.stdout or "")[-2000:],
        "stderr_tail": (proc.stderr or "")[-1000:],
    }

  def close(self) -> None:
    """No-op cleanup for stateless subprocess/file inspection session."""


class CaeBimIdAdapter(
    adapter_protocol.ManagedSessionAdapterBase[CaeBimIdStatefulSession]
):
  """GemCAD `EngineeringAdapter` for Enterprise CAE, Datacenter BIM, and ID."""

  _TOOL_METHOD_NAMES = CAE_BIM_ID_TOOL_NAMES
  _REAP_REMOVE_SESSION = True
  _SESSION_CONTROL_INCLUDE_ADAPTER = True

  def __init__(
      self,
      *,
      config_path: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    self._config_path = config_path
    self._scratch_root = _resolve_sessions_root(scratch_root_override)
    self._init_managed_sessions(idle_release_s=idle_release_s)

  @property
  def name(self) -> str:
    """Short lowercase adapter identifier (`'cae_bim_id'`)."""
    return ADAPTER_NAME

  @property
  def display_name(self) -> str:
    """Human-readable adapter title."""
    return ADAPTER_DISPLAY_NAME

  @property
  def description(self) -> str:
    """One-line summary of the Enterprise CAE, BIM & Industrial Design adapter."""
    return (
        "Strict real-solver passthrough for Ansys Mechanical/Fluent, Simcenter"
        " FloEFD, SIMULIA Abaqus, COMSOL, MATLAB/Simulink, Datacenter BIM"
        " (Revit/Navisworks/IFC/BIM 360), and Industrial Design (Rhino/KeyShot)."
    )

  def _make_session(self, conversation_id: str) -> CaeBimIdStatefulSession:
    ws_dir = self._conversation_subdir(
        self._scratch_root, conversation_id, max_len=48, create=False
    )
    return CaeBimIdStatefulSession(
        scratch_dir=ws_dir, config_path=self._config_path
    )
  def _monotonic_clock_s(self) -> float:
    return gemcad_uplink.unbiased_working_clock_s()

  def _coerce_arguments(
      self, method: Callable[..., Any], raw_args: Mapping[str, Any]
  ) -> dict[str, Any]:
    return registry.coerce_tool_arguments(
        method, raw_args, respect_var_keyword=True
    )

  def _finish_preflight(
      self,
      tool_name: str,
      issues: Sequence[Mapping[str, Any]],
      check_only: bool,
      fail_label: str,
      ok_label: str = "",
  ) -> dict[str, Any] | None:
    """Formats preflight failure/`check_only` OK dict, or returns `None`.

    Args:
      tool_name: Requested MCP tool name.
      issues: Preflight validation issues detected for the arguments.
      check_only: Whether to return early with a preflight-OK dict.
      fail_label: Target label used in `format_preflight_failure`.
      ok_label: Target label used in `format_preflight_ok`; defaults to
        `fail_label` when empty.

    Returns:
      Tagged preflight failure or `check_only` OK dictionary, or `None` when
      `issues` is empty and `check_only` is falsy.
    """
    if issues:
      res = script_preflight.format_preflight_failure(
          issues, tool_name=tool_name, target_label=fail_label
      )
    elif check_only:
      res = script_preflight.format_preflight_ok(
          tool_name=tool_name, target_label=ok_label or fail_label
      )
    else:
      return None
    res["gemcad_adapter"] = self.name
    return res

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes `tool_name` for `conversation_id` and returns a JSON dict."""
    if tool_name not in self._tool_names:
      return {
          "status": "error",
          "error_code": "invalid_arguments",
          "error": f"Tool {tool_name!r} is not provided by CaeBimIdAdapter.",
      }
    act_low = str(arguments.get("action") or "run").strip().lower()
    check_only = bool(arguments.get("check_only", False))
    skip_pre = bool(arguments.get("skip_preflight_lint", False))
    if act_low in ("", "run"):
      if tool_name == "ansys_mechanical_or_fluent_run":
        raw_s = str(arguments.get("solver") or "mechanical").strip().lower()
        script_txt = registry.extract_code_argument(
            arguments, "script_or_journal"
        )
        issues: Sequence[Mapping[str, Any]] = ()
        if not skip_pre and script_txt.strip():
          if raw_s in ("", "mechanical", "mapdl", "ansys_mechanical"):
            issues = script_preflight.check_apdl_preflight(script_txt)
          elif raw_s in ("workbench", "wb", "runwb2", "ansys_workbench"):
            issues = script_preflight.check_python_script_preflight(
                script_txt,
                filename="<ansys_workbench>",
                check_unimported_stdlib=True,
                preimported_stdlib=(),
                check_unbound_local=True,
                check_py311_fstring_backslash=True,
            )
          elif raw_s in ("fluent", "ansys_fluent", "cfd"):
            issues = script_preflight.check_fluent_journal_preflight(script_txt)
        pre_res = self._finish_preflight(
            tool_name, issues, check_only, f"Ansys {raw_s or 'mechanical'}"
        )
        if pre_res is not None:
          return pre_res
      elif tool_name == "comsol_or_matlab_batch_run":
        raw_s = str(arguments.get("solver") or "matlab").strip().lower()
        script_txt = registry.extract_code_argument(arguments, "script_code")
        issues = ()
        if (
            not skip_pre
            and raw_s in ("", "matlab", "simulink", "matlab_simulink")
            and script_txt.strip()
        ):
          issues = script_preflight.check_matlab_preflight(script_txt)
        pre_res = self._finish_preflight(
            tool_name, issues, check_only, "MATLAB", raw_s or "matlab"
        )
        if pre_res is not None:
          return pre_res
      elif tool_name == "abaqus_or_floefd_run":
        raw_s = str(arguments.get("solver") or "abaqus").strip().lower()
        inp_p = ""
        for p_key in (
            "input_path",
            *registry.DEFAULT_CODE_PARAM_ALIASES.get("input_path", ()),
        ):
          cand_p = str(arguments.get(p_key) or "").strip()
          if cand_p:
            inp_p = cand_p
            break
        issues = ()
        if (
            not skip_pre
            and raw_s in ("", "abaqus", "simulia_abaqus", "abq")
            and inp_p
            and not _is_windows_path(inp_p)
            and inp_p.lower().endswith(".inp")
        ):
          exp_p = os.path.expanduser(inp_p)
          if (
              os.path.isfile(exp_p)
              and os.path.getsize(exp_p) <= 8 * 1024 * 1024
          ):
            try:
              inp_txt = pathlib.Path(exp_p).read_text(
                  encoding="utf-8", errors="replace"
              )
            except OSError:
              inp_txt = ""
            if inp_txt:
              issues = script_preflight.check_inp_deck_preflight(
                  inp_txt, solver_label="Abaqus"
              )
        pre_res = self._finish_preflight(
            tool_name, issues, check_only, "Abaqus .inp", raw_s or "abaqus"
        )
        if pre_res is not None:
          return pre_res
    managed = self._touch_session(conversation_id)
    method = getattr(managed.session, tool_name)
    kwargs = self._coerce_arguments(method, arguments)
    result = method(**kwargs)
    if isinstance(result, dict):
      result.setdefault("gemcad_adapter", self.name)
      _attach_cae_error_code(result)
    return result

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Runs entitlement audit and surfaces solver/license provisioning steps."""
    del params
    audit = self.call_tool(
        conversation_id,
        "cae_solvers_entitlement_audit",
        {"probe_windows_host": False, "probe_license_servers": False},
    )
    return {
        "status": "ok",
        "adapter": self.name,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "ready_solvers": audit.get("ready_solvers", []),
        "audit": audit,
    }

  def _session_control_ensure_tunnel(
      self, conversation_id: str
  ) -> dict[str, Any]:
    return windows_bootstrap.run_adapter_ensure_tunnel_action(
        self.name,
        lambda: self.status(
            conversation_id=conversation_id, probe_workers=True
        ),
        config_loader=lambda: windows_bootstrap.load_gemcad_config(
            self._config_path
        ),
    )

  def _session_control_info(self, conversation_id: str) -> dict[str, Any]:
    del conversation_id
    return {
        "status": "ok",
        "adapter": self.name,
        "action": "info",
        "active_sessions": sorted(self._sessions.keys()),
        "tool_count": len(self._tool_schemas),
    }

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns lightweight readiness and session metadata."""
    del conversation_id, probe_workers
    local_ready = sorted(
        key for key in _LOCAL_SOLVER_CANDIDATES if _find_local_binary(key)
    )
    return {
        "status": "ok",
        "adapter": self.name,
        "display_name": self.display_name,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "local_ready_solvers": local_ready,
        "active_sessions": len(self._sessions),
        "tool_count": len(self._tool_schemas),
    }
